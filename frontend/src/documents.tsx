import { FieldTable as Table } from "./FieldTable";
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Alert, Button, Input, Pagination, Select, Tag } from "antd";
import { FilePdfOutlined, SearchOutlined, UploadOutlined } from "@ant-design/icons";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, useResource, type Catalogue, type Overview, type Row } from "./api";
import { bomUrl, documentPath, documentUrl, parseErrors, states, uploadDocument, type DocumentDetail,
  type ImportedVersion, type ParsedRow } from "./document-api";
import { LoadState, Title, usePrincipal } from "./shared";
import { CatalogueLookup } from "./catalogue-lookup";

const PdfViewer = lazy(() => import("./pdf-viewer"));
const active = (item?: ImportedVersion) => item?.status === "queued" || item?.status === "running";
const color = (status: ImportedVersion["status"]) => status === "failed" ? "red" : status === "succeeded" ? "gold" : "blue";
const rowMatches = (row: ParsedRow, needle: string) =>
  [row.position, row.part_number, row.description].join(" ").toLowerCase().includes(needle);
function StateTag({ item }: { item: ImportedVersion }) {
  return <Tag color={color(item.status)}>{states[item.status]}</Tag>;
}
function usePolling(shouldPoll: boolean, reload: () => void, interval = 1200) {
  useEffect(() => {
    if (!shouldPoll) return;
    const timer = window.setTimeout(reload, interval);
    return () => window.clearTimeout(timer);
  }, [shouldPoll, reload, interval]);
}

export function DocumentCenter() {
  const principal = usePrincipal();
  const navigate = useNavigate();
  const [title, setTitle] = useState("");
  const [edition, setEdition] = useState("A");
  const [file, setFile] = useState<File>();
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState("");
  const profile = useResource<{ current: { permissions: string[] } }>("identity", { principal });
  const docs = useResource<{ items: ImportedVersion[]; total: number }>("product/documents", { principal, q: query, offset: (page - 1) * 25 }, true);
  const catalogue = useResource<Overview>("product/overview", { principal, version: "issue-B" });
  usePolling(!docs.refreshing && Boolean(docs.data?.items.some(active)), docs.retry);
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (uploading || !file || !title.trim() || !edition.trim()) return;
    setError(""); setUploading(true);
    try {
      const item = await uploadDocument(principal, title.trim(), edition.trim(), file);
      navigate(documentUrl(item), { state: { duplicate: item.duplicate } });
    } catch (failure) { setError((failure as Error).message); }
    finally { setUploading(false); }
  }
  return <div className="page docs-page">
    <Title name="文档中心" description="管理授权资料的版本、解析任务与原页证据。" />
    <section className="surface docs-card manual-rack"><div className="panel-head"><h2>受控手册</h2></div>
      <LoadState {...catalogue} />
      {catalogue.data?.documents.map(doc => <Link className="list-row" key={doc.document_version_id} to={"/drawings?version=" + doc.issue}>
        <span><FilePdfOutlined /> {doc.document_id}</span><span className="version-chip">{doc.issue} · 授权单页</span>
      </Link>)}
    </section>
    {profile.data?.current.permissions.includes("check:approve") && <CatalogueLookup key={principal} principal={principal} />}
    {profile.data?.current.permissions.includes("check:approve") && <details className="surface docs-card upload-card"><summary><UploadOutlined /> 导入 PDF</summary>
      <div><p>每份最多 20 MiB、100 页。同一标题下用不同版次登记修订资料。</p></div>
      <form onSubmit={submit} className="document-form">
        <label>文档标题<Input value={title} onChange={event => setTitle(event.target.value)} maxLength={100} required /></label>
        <label>版次<Input className="mono" value={edition} onChange={event => setEdition(event.target.value)} maxLength={32} required /></label>
        <label>PDF 文件<input type="file" accept="application/pdf,.pdf" required onChange={event => {
          const chosen = event.target.files?.[0];
          setFile(chosen);
          if (chosen) setTitle(current => current || chosen.name.replace(/\.pdf$/i, ""));
        }} /></label>
        <Button htmlType="submit" type="primary" loading={uploading} disabled={!file}>上传并解析</Button>
      </form>
      {error && <Alert type="error" title={error} showIcon />}
    </details>}
    <section className="surface docs-card">
      <div className="panel-head"><h2>我的导入</h2><Input aria-label="搜索导入文档" allowClear placeholder="搜索标题" prefix={<SearchOutlined />}
        value={query} onChange={event => { setQuery(event.target.value); setPage(1); }} /></div>
      <LoadState {...docs} />
      {docs.data && <><Table<ImportedVersion> size="small" rowKey="version_id" dataSource={docs.data.items} pagination={false} scroll={{ x: 630 }}
        locale={{ emptyText: "暂无导入资料" }} columns={[
          { title: "文档", render: (_, item) => <Link to={documentUrl(item)}><FilePdfOutlined /> {item.title}</Link> },
          { title: "版次", dataIndex: "edition", className: "mono", width: 90 },
          { title: "页数", dataIndex: "page_count", className: "mono", width: 75 },
          { title: "解析状态", width: 124, render: (_, item) => <StateTag item={item} /> },
          { title: "更新", render: (_, item) => new Date(item.updated_at).toLocaleString() },
        ]} />
        {docs.data.total > 25 && <Pagination pageSize={25} current={page} total={docs.data.total} onChange={setPage} />}</>}
    </section>

  </div>;
}

export function DocumentVersionPage() {
  const { documentId, versionId } = useParams();
  return <ImportedDetail key={versionId} document={documentId!} version={versionId!} />;
}

function ImportedDetail({ document, version, onBom = false }: { document: string; version: string; onBom?: boolean }) {
  const principal = usePrincipal();
  const navigate = useNavigate();
  const location = useLocation();
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState<{ version: string; row_id: string }>();
  const [droppedSelection, setDroppedSelection] = useState(false);
  const [filter, setFilter] = useState("");
  const [error, setError] = useState("");
  const [retrying, setRetrying] = useState(false);
  const path = documentPath({ document_id: document, version_id: version });
  const detail = useResource<DocumentDetail>(path, { principal }, true);
  const item = detail.data;
  usePolling(!detail.refreshing && active(item), detail.retry);
  const allRows = item?.result?.rows || [];
  const needle = filter.trim().toLowerCase();
  const visibleRows = allRows.filter(row => rowMatches(row, needle));
  // 高亮框的唯一真相是 visibleRows 里的行：筛选后原选中行不可见时高亮自动撤下，绝不替用户改选别的行。
  // 选中态带上版本戳，换版次或结果归零时派生结果直接为 null，旧的选中行不会被跨版次复活。
  const activeSelected = selection?.version === version && allRows.length > 0
    ? visibleRows.find(row => row.row_id === selection.row_id) ?? null
    : null;
  const previewPanel = useRef<HTMLElement>(null);
  const lastSourceButton = useRef<HTMLElement | null>(null);
  function locateRow(row: ParsedRow, button: HTMLElement) {
    lastSourceButton.current = button;
    if (window.matchMedia("(max-width:840px)").matches) {
      previewPanel.current?.focus({preventScroll:true});
      previewPanel.current?.scrollIntoView({block:"start"});
    }
    setPage(row.pdf_page); setSelection({ version, row_id: row.row_id }); setDroppedSelection(false);
  }
  function changeFilter(value: string) {
    setFilter(value);
    const next = value.trim().toLowerCase();
    // 清空筛选后不允许把已被筛掉的旧选中行"复活"，因此一旦被筛掉就立即丢弃选中。
    if (selection && !allRows.some(row => row.row_id === selection.row_id && rowMatches(row, next))) {
      setSelection(undefined); setDroppedSelection(true);
      return;
    }
    if (!next) setDroppedSelection(false);
  }
  const source = item?.result?.pages.find(sheet => sheet.page === page);
  async function retry() {
    if (!item || retrying) return;
    setRetrying(true); setError("");
    try { await api("product/parse-jobs/" + item.job_id + "/retry", { principal }, undefined, {}); detail.retry(); }
    catch (failure) { setError((failure as Error).message); }
    finally { setRetrying(false); }
  }
  return <div className="page docs-page">
    <Title name={onBom ? "BOM 管理" : "文档详情"} description={item?.title}>
      <Link to="/documents">返回文档中心</Link>
    </Title>
    <LoadState {...detail} />
    {item && <>
      {location.state?.duplicate && <Alert type="info" title="相同文档已登记，打开原版本与解析任务。" showIcon />}
      <section className="surface docs-card version-summary">
        <div><strong>{item.filename}</strong><p className="mono">{item.page_count} 页 · 第 {item.attempts} 次解析</p></div>
        <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="已导入版次" value={version} options={item.versions.map(entry => ({ value: entry.version_id, label: "版次 " + entry.edition }))}
          onChange={value => {
            const next = item.versions.find(entry => entry.version_id === value);
            if (next) navigate(onBom ? bomUrl(next) : documentUrl(next));
          }} />
        <StateTag item={item} />
        {item.status === "failed" && <Button onClick={retry} loading={retrying} disabled={detail.refreshing}>重新解析</Button>}
        {!onBom && <Link to={bomUrl(item)}>在 BOM 管理中打开</Link>}
      </section>
      {(error || item.error_code) && <Alert type="warning" showIcon title={error || parseErrors[item.error_code!] || "解析失败"} />}
      {item.result?.pages.some(sheet => sheet.status === "no_text_layer") && <Alert type="info" showIcon title="部分页面没有可抽取的文字层，候选结果需要人工核对。" />}
      <div className="import-review">
        <section className="surface docs-card">
          <div className="panel-head"><h2>候选 BOM</h2>
            <span>{needle ? "筛选结果：" + visibleRows.length + " / " + allRows.length + " 行" : "共 " + allRows.length + " 行"}</span></div>
          <Input aria-label="筛选候选 BOM" placeholder="按位号、料号或描述筛选" value={filter} onChange={event => changeFilter(event.target.value)} />
          {droppedSelection && <p className="meta" role="status">当前筛选已隐藏原选中行，请点击列表重新定位</p>}
          <Table<ParsedRow> rowKey="row_id" dataSource={visibleRows} size="small" scroll={{ x: 420 }} pagination={{ pageSize: 15, hideOnSinglePage: true }}
            rowClassName={row => row.row_id === activeSelected?.row_id ? "selected-row" : ""}
            locale={{ emptyText: active(item) ? "正在处理原文" : "暂无候选行" }}
            columns={[
              { title: "位号", dataIndex: "position", className: "mono", width: 60 },
              { title: "料号", dataIndex: "part_number", className: "mono", width: 116 },
              { title: "描述", dataIndex: "description" }, { title: "用量", width: 60,
                render: (_, row) => row.quantity ?? "待核对" },
              { title: "依据", width: 85, render: (_, row) => <Button className="mono" type="link" size="small" onClick={event => {
                locateRow(row,event.currentTarget);
              }}>第 {row.pdf_page} 页</Button> },
            ]} />
        </section>
        <section ref={previewPanel} tabIndex={-1} aria-label="PDF 原文" className="surface docs-card origin-sheet">
          <div className="panel-head"><h2>PDF 原文</h2><span className="mono">{page} / {item.page_count}</span></div>
          <div className="pdf-controls">
            {activeSelected && <Button className="source-return" onClick={()=>lastSourceButton.current?.focus()}>回到候选行</Button>}
            <Button disabled={page === 1} onClick={() => { setPage(page - 1); setSelection(undefined); setDroppedSelection(false); }}>上一页</Button>
            <Button disabled={page === item.page_count} onClick={() => { setPage(page + 1); setSelection(undefined); setDroppedSelection(false); }}>下一页</Button>
            {activeSelected && <span className="meta mono">{source?.rotation ? "旋转页仅定位到原页" : "位号 " + activeSelected.position + " · 原文行框"}</span>}
          </div>
          <Suspense fallback={<LoadState loading />}>
            <PdfViewer key={path} url={"/api/" + path + "/pdf?" + new URLSearchParams({ principal })} number={page} source={source} row={activeSelected ?? undefined} />
          </Suspense>
          <details className="evidence-detail"><summary>版本指纹</summary><p className="mono">{item.sha256}</p></details>
        </section>
      </div>
    </>}
  </div>;
}

export function BomManager() {
  const [params] = useSearchParams();
  const document = params.get("document"), version = params.get("version");
  if (document && version) return <ImportedDetail key={version} document={document} version={version} onBom />;
  return <CatalogueBom />;
}

function CatalogueBom() {
  const principal = usePrincipal();
  const [params, update] = useSearchParams();
  const version = params.get("version") || "issue-B";
  const configuration = params.get("configuration") || "630451-0200";
  const assembly = params.get("assembly") || "";
  const filter = params.get("filter") || "";
  const selectAssembly = (value:string) => update({version,configuration,assembly:value},{replace:true});
  const options = useResource<Catalogue>("product/catalogue", { version, principal });
  const includes = options.data?.configurations.includes(configuration);
  const catalogue = useResource<Catalogue>(includes ? "product/catalogue" : null, { version, configuration, principal });
  const data = useResource<{ lines: Row[] }>(catalogue.data?.assemblies.some(a=>a.assembly_number===assembly) ? "product/bom" : null, { version, configuration, assembly, principal });
  const rows = (data.data?.lines || []).filter(row =>
    [row.part_number, row.bom_position, row.description].join(" ").toLowerCase().includes(filter.trim().toLowerCase()));
  return <div className="page docs-page"><Title name="BOM 管理" description="按版次和设备配置浏览受控装配清单。"
    ><Link to="/documents">查看导入候选</Link></Title>
    <section className="surface docs-card">
      <div className="bom-toolbar scoped-bom">
        <label>资料版次
        <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="BOM 资料版次" value={version} options={[{ value: "issue-B" }, { value: "2003" }]} onChange={value => update({version:value,configuration},{replace:true})} /></label>
        <label>设备配置
        <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="BOM 设备配置" value={includes ? configuration : undefined} placeholder="选择配置"
          options={options.data?.configurations.map(value => ({ value }))} onChange={value => update({version,configuration:value},{replace:true})} /></label>
        <label>装配号
        <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="BOM 装配" placeholder="选择装配" showSearch value={assembly || undefined}
          options={catalogue.data?.assemblies.map(item => ({ value: item.assembly_number }))} onChange={selectAssembly} /></label>
        <label>物料筛选<Input allowClear disabled={!assembly} aria-label="搜索物料" placeholder="料号、位号或描述" value={filter} onChange={event => update({version,configuration,assembly,filter:event.target.value},{replace:true})} /></label>
      </div>
      <LoadState {...options} /><LoadState {...catalogue} /><LoadState {...data} />
      {catalogue.data && assembly && !catalogue.data.assemblies.some(a=>a.assembly_number===assembly) && <Alert type="warning" title="当前配置不含所选装配，请重新选择。" />}
      {data.data && <div className="bom-summary"><span role="status">显示 {rows.length} / {data.data.lines.length} 行</span>
        <Link to={"/drawings/"+encodeURIComponent(assembly)+"?"+new URLSearchParams({version,configuration})}>查看装配图 →</Link></div>}
      {assembly ? data.data && <Table<Row> locale={{emptyText:"未找到物料，请清除筛选或切换装配"}} rowKey="occurrence_id" dataSource={rows} size="small" scroll={{ x: 530 }}
        pagination={{ pageSize: 20, hideOnSinglePage: true }} columns={[
          { title: "位号", dataIndex: "bom_position", className: "mono", width: 85, render: value => value?.trim() || "未标注" }, { title: "料号", dataIndex: "part_number", className: "mono" },
          { title: "描述", dataIndex: "description" }, { title: "用量", dataIndex: "quantity", width: 80 },
          { title: "证据", width: 110, render: (_, row) => <Link className="mono" to={"/drawings/" + encodeURIComponent(assembly) + "?" +
            new URLSearchParams({ version, configuration, occurrence: row.occurrence_id, sheet: "bom" })}>BOM {row.pdf_page} 页</Link> },
        ]} /> : catalogue.data && <div className="assembly-picker">
        <h2>按装配浏览 · {catalogue.data.assemblies.length} 套</h2>
        <p>选择装配查看物料，或在上方输入装配号检索。</p>
        <div>{catalogue.data.assemblies.map(item=><button key={item.assembly_number} onClick={()=>selectAssembly(item.assembly_number)}>
          <strong>{item.assembly_number}</strong> <span>{item.rows} 行</span></button>)}</div>
      </div>}
    </section>
  </div>;
}
