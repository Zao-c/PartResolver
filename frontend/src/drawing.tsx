import { useEffect, useRef, useState } from "react";
import { Alert, Button, Empty, Input, Modal, Select, Table, Tag } from "antd";
import { AimOutlined, MinusOutlined, PlusOutlined, SearchOutlined } from "@ant-design/icons";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, citesRow, useResource, type AssemblyLink, type Catalogue, type Draft, type Drawing, type Preview, type Row, type Scope, type Sheet } from "./api";
import { AssemblyHierarchy, BatchDrawingCheck, DrawingCandidates } from "./drawing-review";
import { LoadState, Title, usePrincipal } from "./shared";
import "./lookup.css";

const editions = [{ value: "issue-B", label: "Issue B" }, { value: "2003", label: "2003" }];
const BOM_PAGE_SIZE = 60;
function label(row: Row) { return [row.bom_position || "—", row.part_number].join(" · "); }

type Layer = { box?: Preview["bbox"]; path?: [number, number][] };
function Viewport({ sheet, layer, position, pick }: { sheet: Sheet; layer?: Layer; position?: string; pick: () => void }) {
  const element = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const [size, setSize] = useState({ width: 680, height: 380 });
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [decoded, setDecoded] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setSize({
      width: Math.max(200, entry.contentRect.width - 36), height: entry.contentRect.height - 28,
    }));
    if (element.current) observer.observe(element.current);
    return () => observer.disconnect();
  }, []);
  const updateZoom = (step: number) => setZoom(value => Math.max(0.5, Math.min(3, value + step)));
  const [x, y, right, bottom] = sheet.page_rect;
  const box = layer?.box;
  const canDraw = decoded && layer;
  const fittedWidth = Math.min(size.width, size.height * sheet.width / sheet.height);
  function focusPosition() {
    if (!box) return;
    const scale = 3;
    const cx = (box[0] + box[2]) / 2;
    const cy = (box[1] + box[3]) / 2;
    // Map the verified PDF rectangle into the centered, fitted image.
    setZoom(scale);
    setPan({
      x: (0.5 - (cx-x)/(right-x)) * fittedWidth * scale,
      y: (0.5 - (cy-y)/(bottom-y)) * fittedWidth * sheet.height / sheet.width * scale,
    });
  }
  return <>
    <div className="canvas" ref={element} data-testid="canvas" tabIndex={0} aria-label="图纸画布，方向键平移"
      onKeyDown={event => {
        const offsets: Record<string, [number, number]> = { ArrowLeft: [-25, 0], ArrowRight: [25, 0], ArrowUp: [0, -25], ArrowDown: [0, 25] };
        if (!offsets[event.key] || event.target !== event.currentTarget) return;
        event.preventDefault();
        const [dx, dy] = offsets[event.key];
        setPan(old => ({ x: old.x + dx, y: old.y + dy }));
      }}
      onPointerDown={event => {
        if (event.button !== 0 || (event.target as Element).closest("[data-hotspot]")) return;
        drag.current = { x: event.clientX, y: event.clientY, left: pan.x, top: pan.y };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={event => { if (drag.current) setPan({ x: drag.current.left + event.clientX - drag.current.x,
        y: drag.current.top + event.clientY - drag.current.y }); }}
      onLostPointerCapture={() => { drag.current = null; }}
      onPointerUp={() => { drag.current = null; }}>
      {failed ? <Alert type="error" title="原页无法解码，请切页后重试。" /> :
        <div className="paper" style={{ width: fittedWidth, transform: "translate(" + pan.x + "px," + pan.y + "px) scale(" + zoom + ")" }}>
          <img draggable={false} src={"data:image/png;base64," + sheet.png_base64} alt={"原厂 PDF 第 " + sheet.page + " 页"}
            onLoad={() => setDecoded(true)} onError={() => setFailed(true)} />
          {canDraw && <svg className="overlay" viewBox={[x, y, right - x, bottom - y].join(" ")} preserveAspectRatio="none"
            data-testid="geometry-layer">
            {layer.path?.length ? <polyline points={layer.path.map(point => point.join(",")).join(" ")} /> : null}
            {box && <rect data-hotspot="true" role="button" tabIndex={0} aria-label={"定位位号 " + position}
              x={box[0]} y={box[1]} width={box[2]-box[0]} height={box[3]-box[1]}
              onClick={pick} onKeyDown={event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); pick(); } }} />}
          </svg>}
        </div>}
    </div>
    <div className="canvas-tools">
      <Button aria-label="缩小" icon={<MinusOutlined />} onClick={() => updateZoom(-0.25)} />
      <output aria-label="缩放比例">{Math.round(zoom * 100)}%</output>
      <Button aria-label="放大" icon={<PlusOutlined />} onClick={() => updateZoom(0.25)} />
      <Button icon={<AimOutlined />} onClick={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}>适合窗口</Button>
      {decoded && box && <Button onClick={focusPosition}>聚焦位号</Button>}
    </div>
  </>;
}

function DraftAction({ row, citation, scope, enabled, prefill }: { row: Row; citation?: Row; scope: Scope; enabled: boolean; prefill?: number }) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  // A quantity typed in the assistant ("申请 1 件") arrives as ?draft=1 and only
  // PREFILLS the field. The confirm button below is still the only writer, so the
  // typed path cannot create a request the click path could not.
  const [quantity, setQuantity] = useState(prefill && prefill > 0 ? String(prefill) : "1");
  const [saving, setSaving] = useState(false);
  const submitting = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [error, setError] = useState("");
  const valid = /^[1-9]\d{0,5}$/.test(quantity);
  const ready = enabled && citation && citesRow(citation, row);
  async function submit() {
    if (!ready || !valid || submitting.current) return;
    const key = ["pr-draft", scope.principal, scope.configuration, scope.asset_id || "", row.occurrence_id, quantity].join(":");
    const operation = sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key, operation);
    submitting.current = true; setSaving(true); setError("");
    try {
      const result = await api<Draft>("product/case", {}, undefined, {
        text: (row.assembly_number ? "装配 " + row.assembly_number + " " : "") + "料号 " + row.part_number + " 位号 " + row.bom_position,
        operation_id: operation, version: scope.version,
        configuration: scope.configuration, asset_id: scope.asset_id, position: row.bom_position,
        quantity: Number(quantity), principal_id: scope.principal, confirmed_by: scope.principal,
        occurrence_id: row.occurrence_id, evidence_id: row.evidence_id, document_version_id: row.document_version_id,
      });
      if (result.status !== "REQUEST_DRAFTED" || !result.request?.request_id) {
        throw new Error(result.reasons?.map(reason => {
          const code = typeof reason === "string" ? reason : reason.code;
          if (code === "inventory_insufficient" || code === "insufficient_available_stock") return "申请数量超过可用库存（含已预留），请核对库存并调整数量。";
          return typeof reason === "string" ? reason : reason.message || code;
        }).join("、") || "未生成需求单，请检查证据与配置。");
      }
      sessionStorage.removeItem(key);
      if (mounted.current) navigate("/requests/" + encodeURIComponent(result.request.request_id));
    } catch (failure) { if (mounted.current) setError((failure as Error).message); }
    finally { submitting.current = false; if (mounted.current) setSaving(false); }
  }
  return <>
    <Button type="primary" block disabled={!ready} onClick={() => setOpen(true)}>生成备件申请</Button>
    {!enabled && <p className="meta">工程师身份方可确认申请。</p>}
    <Modal title="确认备件申请" open={open} onCancel={() => !saving && setOpen(false)} onOk={submit}
      okText="确认生成待审批需求" cancelText="取消" confirmLoading={saving} okButtonProps={{ disabled: !valid || !ready || saving }} cancelButtonProps={{ disabled: saving }}>
      <p className="mono">{row.part_number} · 位号 {row.bom_position} · BOM 第 {row.pdf_page} 页</p>
      <p>BOM 用量 {row.quantity ?? "未登记"}</p>
      <label htmlFor="draft-quantity">本次申请数量</label>
      <Input id="draft-quantity" inputMode="numeric" disabled={saving} value={quantity} onChange={(event) => setQuantity(event.target.value)} />
      {error && <Alert type="error" title={error} />}
    </Modal>
  </>;
}

export function DrawingWorkspace({ canApprove }: { canApprove: boolean }) {
  const principal = usePrincipal();
  const navigate = useNavigate();
  const { assembly } = useParams();
  useEffect(() => { window.scrollTo(0, 0); }, [assembly]);
  const [params, setParams] = useSearchParams();
  const version = params.get("version") || "issue-B";
  const configuration = params.get("configuration") || "630451-0200";
  const entry = params.get("occurrence");
  const sessionId = params.get("sessionId");
  const asset = params.get("asset") || undefined;
  const sheetMode = params.get("sheet") === "bom" ? "bom" : "drawing";
  // Prefilled by the assistant: the same resolved row identity, plus the quantity
  // the user typed. It travels in the URL so the confirm page can be checked and
  // reloaded without inventing state.
  const draftQuantity = Number(params.get("draft")) || undefined;
  const requestedCandidate = Number(params.get("candidate"));
  const scope: Scope = { principal, version, configuration, asset_id: asset };
  const catalog = useResource<Catalogue>("product/catalogue", { version, principal });
  const configured = catalog.data?.configurations.includes(configuration);
  const list = useResource<Catalogue>(configured ? "product/catalogue" : null, { version, configuration, principal });
  const hierarchy = useResource<{ links: AssemblyLink[] }>(configured && assembly ? "product/assembly-links" : null,
    { principal, version, configuration });
  const inConfig = list.data?.assemblies.some(item => item.assembly_number === assembly);
  const bom = useResource<{ lines: Row[]; document_version_id: string; row_count: number }>(inConfig ? "product/bom" : null,
    { assembly, configuration, version, principal });
  const row = bom.data?.lines.find(item => item.occurrence_id === entry);
  const drawing = useResource<Drawing>(inConfig ? "drawing" : null, { assembly, version, principal, occurrence: row?.occurrence_id });
  const citation = useResource<Row>(row ? "evidence" : null, { occurrence: row?.occurrence_id, version, principal });
  const [filter, setFilter] = useState("");
  const [bomFilter, setBomFilter] = useState("");
  const [bomNavigation, setBomNavigation] = useState<{ context: string; page: number }>();
  const [revealRow, setRevealRow] = useState(false);
  const table = useRef<HTMLDivElement>(null);

  const [preview, setPreview] = useState<{ key: string; sequence: number }>();
  const candidatePage = sheetMode === "drawing" && drawing.data?.disambiguation
    && drawing.data.candidates.includes(requestedCandidate) ? requestedCandidate : undefined;
  const contextKey = [principal, version, configuration, assembly, entry, sheetMode, candidatePage].join("/");
  const page = sheetMode === "bom" ? row?.pdf_page || drawing.data?.bom_pdf_page : candidatePage ?? drawing.data?.drawing_pdf_page;
  const expectedSha = drawing.data?.expected_pdf_sha256;
  const identityVerified = Boolean(expectedSha && expectedSha === drawing.data?.pdf_sha256);
  const canRender = identityVerified && (sheetMode === "bom" || candidatePage !== undefined || drawing.data?.verification === "verified");
  const pageResult = useResource<Sheet>(page && canRender ? "page" : null,
    { page, version, principal, dpi: 125 });
  const sheet = pageResult.data;
  const sheetReady = sheet && sheet.page === page && sheet.sha_matches && sheet.pdf_sha256 === expectedSha;
  const onOriginalDrawing = sheetMode === "drawing" && !candidatePage
    && drawing.data?.verification === "verified" && page === drawing.data?.drawing_pdf_page;
  const previewKey = contextKey + "/" + page;
  const previewRun = useResource<Preview>(preview?.key === previewKey && row && sheetReady && onOriginalDrawing ? "leader-preview" : null,
    { occurrence: row?.occurrence_id, version, principal, request: preview?.sequence });
  const lead = previewRun.data;
  const matched = lead?.status === "matched" && lead.drawing_pdf_page === sheet?.page
    && lead.pdf_sha256 === sheet?.pdf_sha256 && lead.occurrence_id === row?.occurrence_id && lead.evidence_id === row?.evidence_id;
  const hotspot = drawing.data?.hotspots?.[0];
  const samePageRect = (geometry?: number[]) => sheet?.rotation === 0
    && geometry?.every((value, i) => Math.abs(value - sheet.page_rect[i]) < 0.5);
  const layer = sheetReady && onOriginalDrawing
    ? (matched && samePageRect(lead?.page_rect) ? { box: lead?.bbox, path: lead?.leader?.path }
      : hotspot && samePageRect(hotspot.page_rect) ? { box: hotspot.bbox, path: hotspot.leader } : undefined)
    : undefined;
  useEffect(() => {
    setPreview(undefined); setRevealRow(false);
  }, [contextKey]);
  function update(next: Record<string, string | null>) {
    const updated = new URLSearchParams(params);
    // The assistant quantity belongs to the original row and scope.
    if (["version", "configuration", "occurrence"].some(key => key in next && next[key] !== params.get(key))) {
      updated.delete("draft");
    }
    for (const [key, value] of Object.entries(next)) value == null ? updated.delete(key) : updated.set(key, value);
    setParams(updated);
  }
  function chooseAssembly(value: string, source?: AssemblyLink) {
    const updated = new URLSearchParams(params);
    updated.set("configuration", configuration); updated.set("version", version);
    updated.delete("occurrence"); updated.delete("candidate"); updated.delete("draft");
    updated.set("sheet", source ? "bom" : "drawing");
    if (source) {
      updated.set("occurrence", source.node_id);
      setBomFilter(""); setBomNavigation(undefined);
    }
    navigate("/drawings/" + encodeURIComponent(value) + "?" + updated);
  }
  const lines = (bom.data?.lines || []).filter(item => [item.part_number, item.bom_position, item.description].join(" ").toLowerCase().includes(bomFilter.toLowerCase()));
  const rowIndex = lines.findIndex(item => item.occurrence_id === entry);
  const tableContext = JSON.stringify([principal, version, configuration, assembly, entry, bomFilter]);
  const bomPage = bomNavigation?.context === tableContext && !revealRow ? bomNavigation.page
    : Math.max(1, Math.floor(rowIndex / BOM_PAGE_SIZE) + 1);
  useEffect(() => {
    if (rowIndex < 0 || !entry) return;
    const element = Array.from(table.current?.querySelectorAll("tr[data-row-key]") || [])
      .find(node => node.getAttribute("data-row-key") === entry);
    if (revealRow) {
      element?.scrollIntoView({ block: "nearest" });
    } else if (element) {
      const body = element.closest(".ant-table-body");
      if (body) {
        const rowBounds = element.getBoundingClientRect();
        const bodyBounds = body.getBoundingClientRect();
        if (rowBounds.bottom > bodyBounds.bottom) body.scrollTop += rowBounds.bottom - bodyBounds.bottom;
        if (rowBounds.top < bodyBounds.top) body.scrollTop += rowBounds.top - bodyBounds.top;
      }
    }
  }, [entry, rowIndex, bomPage, revealRow]);
  const assemblies = (list.data?.assemblies || []).filter(item => item.assembly_number.includes(filter));
  const currentAssembly = assemblies.find(item => item.assembly_number === assembly);
  const visibleAssemblies = currentAssembly
    ? [currentAssembly, ...assemblies.filter(item => item !== currentAssembly)] : assemblies;
  const layerText = layer?.path?.length ? (matched ? "候选引线" : "已复核引线") : layer?.box ? "仅位号高亮" : "仅页级定位";
  return <div className="page drawing-page">
    <Title name="智能审图">
      {sessionId && <Link to={"/assistant/" + encodeURIComponent(sessionId)}>← 返回助手</Link>}
    </Title>
    <div className="drawing-scope surface">
      <label>资料版次 <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="资料版次" value={version} options={editions}
        onChange={value => update({ version: value, occurrence: null, candidate: null })} /></label>
      <label>设备配置 <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="审图设备配置" value={configured ? configuration : undefined}
        placeholder="选择当前版次的配置" options={(catalog.data?.configurations || []).map(value => ({ value }))}
        onChange={value => update({ configuration: value, occurrence: null, candidate: null })} /></label>
      {assembly && <span className="version-chip">装配 {assembly}</span>}
    </div>
    <LoadState {...catalog} /><LoadState {...list} />
    {assembly && <nav className="drawing-jumps" aria-label="审图快捷入口">
      <a href="#sheet">看图</a><a href="#part-info">物料详情</a><a href="#bom-lines">BOM 明细</a><a href="#assembly-list">换装配</a>
    </nav>}
    <div className={"review-grid"+(assembly ? " has-assembly" : "")}>
      <aside id="assembly-list" className="surface assemblies">
        <div className="panel-head"><h2>装配与物料</h2>
          <BatchDrawingCheck key={[principal, version, configuration].join("/")} scope={scope}
            assemblies={visibleAssemblies.map(item => item.assembly_number)} openAssembly={chooseAssembly} />
        </div>
        <Input className="mono" prefix={<SearchOutlined />} aria-label="搜索装配" placeholder="搜索装配号" value={filter} onChange={event => setFilter(event.target.value)} />
        <LoadState {...hierarchy} />
        {inConfig && assembly && hierarchy.data && <AssemblyHierarchy key={[principal, version, configuration, assembly].join("/")}
          assembly={assembly} links={hierarchy.data.links} openAssembly={chooseAssembly}
          openSource={link => chooseAssembly(link.parent_id, link)} />}
        <div className="assembly-tree">
          {visibleAssemblies.map(item =>
            <div key={item.assembly_number}>
              <button className={"assembly-item " + (assembly === item.assembly_number ? "selected" : "")}
                onClick={() => chooseAssembly(item.assembly_number)} aria-expanded={assembly === item.assembly_number}>
                <span>{assembly === item.assembly_number ? "▾" : "▸"} {item.assembly_number}</span><small>{item.rows}</small>
              </button>
              {assembly === item.assembly_number && <div className="tree-lines">
                {lines.map(itemRow => <button key={itemRow.occurrence_id} aria-pressed={itemRow.occurrence_id === entry}
                  onClick={() => update({ occurrence: itemRow.occurrence_id })}>{label(itemRow)}</button>)}
              </div>}
            </div>)}
        </div>
      </aside>
      <div className="review-center">
        <section id="sheet" className="surface sheet-panel">
          <div className="panel-head"><h2>原厂资料</h2>{sheetReady && <Tag color="green" className="mono">第 {sheet?.page} 页 · 版次已核验</Tag>}</div>
          {assembly && list.data && !inConfig && <Alert type="warning" title="此装配不在当前配置与版次中" />}
          {entry && bom.data && !row && <Alert type="warning" title="旧引用不在当前范围，请从装配和 BOM 重新选位。" />}
          {!assembly && <div className="canvas-empty"><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择装配，或从助手打开证据" /></div>}
          <LoadState {...drawing} />
          {drawing.data && <>
            <div className="sheet-tabs">
              <Button className="mono" type={sheetMode === "drawing" && !candidatePage ? "primary" : "default"}
                onClick={() => update({ sheet: "drawing", candidate: null })}>装配图 {drawing.data.drawing_pdf_page ?? "—"}</Button>
              <Button className="mono" type={sheetMode === "bom" ? "primary" : "default"}
                onClick={() => update({ sheet: "bom", candidate: null })}>BOM {row?.pdf_page || drawing.data.bom_pdf_page || "—"}</Button>
              {sheetReady && onOriginalDrawing && row && <Button onClick={() => {
                setPreview(previous => ({ key: previewKey, sequence: (previous?.sequence ?? 0) + 1 }));
              }}>预览引线</Button>}
            </div>
            {row && <div className="active-part"><strong>位号 {row.bom_position || "—"}</strong><span>{row.part_number}</span>
              <a href="#bom-lines">核对明细 ↓</a></div>}
            <DrawingCandidates drawing={drawing.data} selected={candidatePage}
              inspect={value => update({ sheet: "drawing", candidate: String(value) })} />
            {!page || !canRender ? <Alert type="warning" title="无法唯一核验该图面，请回查证据并人工核对。" /> : null}
            <LoadState {...pageResult} />
            {sheet && !sheetReady && <Alert type="error" title="原页与版次哈希不一致，已清除图层。" />}
            {sheetReady && sheet && <Viewport key={previewKey} sheet={sheet} layer={layer} position={row?.bom_position} pick={() => {
              setBomFilter(""); setRevealRow(true);
            }} />}
            {sheetReady && <div className="sheet-note"><span>{onOriginalDrawing ? layerText : candidatePage ? "候选原页 · 仅供核对" : "原页证据"}
              {onOriginalDrawing && previewRun.loading && " · 正在核对引线"}
              {onOriginalDrawing && previewRun.error && " · 引线读取失败"}</span>
              <span className="mono">PDF 第 {page} 页</span>
            </div>}
          </>}
        </section>
        <section id="bom-lines" className="surface bom-panel" ref={table} data-testid="bom-panel">
          <div className="panel-head"><h2>BOM 明细</h2><span>{bom.data?.row_count ?? 0} 行</span></div>
          <Input aria-label="筛选 BOM" placeholder="筛选位号、料号或描述" value={bomFilter} onChange={event => setBomFilter(event.target.value)} />
          <LoadState {...bom} />
          <Table<Row> size="small" rowKey="occurrence_id" dataSource={lines} pagination={lines.length > BOM_PAGE_SIZE ? {
            pageSize: BOM_PAGE_SIZE, current: bomPage, showSizeChanger: false,
            onChange: next => { setRevealRow(false); setBomNavigation({ context: tableContext, page: next }); },
          } : false}
            scroll={{ x: 430, y: 280 }} rowClassName={item => item.occurrence_id === entry ? "selected-row" : ""}
            columns={[
              { title: "位号", dataIndex: "bom_position", width: 95, className: "mono",
                render: (_value, item) => <Button type="link" onClick={() => update({ occurrence: item.occurrence_id })}>{item.bom_position || "选中"}</Button> },
              { title: "料号", dataIndex: "part_number", width: 138, className: "mono" },
              { title: "描述", dataIndex: "description" },
              { title: "用量", dataIndex: "quantity", width: 68 },
            ]} />
        </section>
      </div>
      <aside id="part-info" className="surface inspector">
        <div className="panel-head"><h2>物料详情</h2></div>
        {!row ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择一条 BOM 行查看证据" /> :
          <><div className="part-card"><span className="meta">当前定位料号</span><h3>{row.part_number}</h3><span>{row.bom_position} · {version}</span></div>
          <dl><dt>物料描述</dt><dd>{row.description || "未登记"}</dd><dt>BOM 用量</dt><dd>{row.quantity ?? "未登记"}</dd>
            <dt>图纸证据</dt><dd className="mono">{drawing.data?.drawing_pdf_page ? "PDF " + drawing.data.drawing_pdf_page + " 页" : "待核验"}</dd>
            <dt>BOM 证据</dt><dd className="mono">PDF {row.pdf_page} 页</dd><dt>装配配置</dt><dd className="mono">{configuration}</dd></dl>
          <LoadState {...citation} />
          {citation.data && citesRow(citation.data, row) && <details className="evidence-detail"><summary>证据详情</summary>
            <p className="mono">{citation.data.document_id}</p><p className="mono">{citation.data.evidence_id}</p></details>}
          <DraftAction key={JSON.stringify([scope.principal, version, configuration, asset, row.occurrence_id, draftQuantity])} row={row} scope={scope}
            citation={citation.data} enabled={canApprove} prefill={draftQuantity} /></>}
          {row && draftQuantity ? <p className="meta">申请数量已按助手输入预填 {draftQuantity}，请核对后显式确认。</p> : null}
      </aside>
    </div>
  </div>;
}
