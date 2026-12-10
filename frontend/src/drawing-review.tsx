import { useState } from "react";
import { Button, Modal, Select, Tag } from "antd";
import { useResource, type AssemblyLink, type Drawing, type Scope } from "./api";
import { LoadState } from "./shared";

export function AssemblyHierarchy({ assembly, links, openAssembly, openSource }: {
  assembly: string; links: AssemblyLink[];
  openAssembly: (assembly: string) => void; openSource: (link: AssemblyLink) => void;
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const parents = links.filter(link => link.assembly_number === assembly);
  function renderBranch(parent: string, trail: string[], path: string) {
    return links.filter(link => link.parent_id === parent).map(link => {
      const child = link.assembly_number;
      const cycle = trail.includes(child);
      const node = path + "/" + link.node_id;
      return <details className="assembly-branch" key={node} onToggle={event => {
        const open = event.currentTarget.open;
        setExpanded(previous => previous[node] === open ? previous : { ...previous, [node]: open });
      }}>
        <summary className="mono">{child} · 位号 {link.position || "未登记"}</summary>
        <div className="relation-actions">
          <Button className="mono" size="small" type="link" onClick={() => openAssembly(child)}>打开 {child}</Button>
          <Button className="mono" size="small" type="link" onClick={() => openSource(link)}>BOM 第 {link.pdf_page} 页 · {link.position || "原行"}</Button>
        </div>
        {cycle && <Tag color="orange">循环引用，已停止展开</Tag>}
        {!cycle && expanded[node] && <div className="assembly-children">{renderBranch(child, [...trail, child], node)}</div>}
      </details>;
    });
  }
  const children = renderBranch(assembly, [assembly], assembly);
  return <section className="assembly-relations" aria-label="当前装配层级">
    <h3>当前装配层级</h3>
    {parents.map(link => <div className="assembly-parent" key={link.node_id}>
      上级 <Button className="mono" size="small" type="link" onClick={() => openAssembly(link.parent_id)}>{link.parent_id}</Button>
      <Button className="mono" size="small" type="link" onClick={() => openSource(link)}>第 {link.pdf_page} 页 · {link.position || "原行"}</Button>
    </div>)}
    {children}
    {!children.length && !parents.length && <p className="meta">当前版次和配置暂无可引用的装配关系。</p>}
  </section>;
}

function drawingVerdict(item: Drawing) {
  if (item.disambiguation?.kind === "duplicate_sheets") return "等效重复图面";
  if (item.disambiguation?.kind === "different_sheets") return "不同图面，待人工核对";
  if (item.verification === "verified") return "单一图面已核验";
  if (item.bom_pdf_page) return "仅返回 BOM 页";
  return "缺少页码依据";
}

export function DrawingCandidates({ drawing, selected, inspect }: {
  drawing: Drawing; selected?: number; inspect: (page: number) => void;
}) {
  if (!drawing.disambiguation) return null;
  const equivalent = drawing.disambiguation.kind === "duplicate_sheets";
  return <section className="drawing-candidates" aria-label="图面候选核对">
    <div><strong>{drawingVerdict(drawing)}</strong> <span className="meta mono">{drawing.drawing_reference}</span></div>
    <p>{equivalent ? "对比矢量、文字和页面像素，确认图面等效，已采用首份。"
      : "多个原页的图号一致，图面内容存在差异，需逐页核对。"}</p>
    <div className="sheet-tabs">
      {drawing.candidates.map(page => <Button className="mono" key={page} size="small"
        type={(selected ?? drawing.drawing_pdf_page) === page ? "primary" : "default"}
        onClick={() => inspect(page)}>核对第 {page} 页</Button>)}
    </div>
    <small className="meta mono">依据：BOM 第 {drawing.bom_pdf_page} 页{drawing.drawing_reference_source === "bom_page_header_recovery" ? "的原页表头" : "的已登记图号"}。</small>
  </section>;
}

export function BatchDrawingCheck({ scope, assemblies, openAssembly }: {
  scope: Scope; assemblies: string[]; openAssembly: (assembly: string) => void;
}) {
  const [batch, setBatch] = useState<string[]>();
  const [selected, setSelected] = useState<string[]>();
  const result = useResource<{ results: Drawing[] }>(batch ? "product/drawing-check" : null, {
    version: scope.version, configuration: scope.configuration, principal: scope.principal, assemblies: batch?.join(","),
  });
  return <>
    <Button size="small" disabled={!assemblies.length} onClick={() => setSelected(assemblies.slice(0, 8))}>批量查页</Button>
    <Modal title="批量查页" open={Boolean(selected)} onCancel={() => { setBatch(undefined); setSelected(undefined); }} footer={null}>
      <p className="meta mono">{scope.version} · {scope.configuration} · 每次最多 8 个装配</p>
      <Select mode="multiple" className="mono" classNames={{ popup: { root: "mono" } }} aria-label="待核对装配" value={selected} maxCount={8} style={{ width: "100%" }}
        options={assemblies.map(value => ({ value }))} onChange={values => { setSelected(values); setBatch(undefined); }} />
      <Button className="batch-run" type="primary" disabled={!selected?.length} loading={result.loading}
        onClick={() => setBatch(selected)}>核对图页</Button>
      <LoadState {...result} />
      {result.data && <ul className="drawing-check-results">{result.data.results.map(item => <li key={item.assembly_number}>
        <Button className="mono" type="link" onClick={() => { setBatch(undefined); setSelected(undefined); openAssembly(item.assembly_number); }}>{item.assembly_number}</Button>
        <span className="mono">{drawingVerdict(item)}
          {item.candidates.length > 0 && " · 图页 " + item.candidates.join("、")}
          {item.bom_pdf_page && " · BOM " + item.bom_pdf_page}</span>
      </li>)}</ul>}
    </Modal>
  </>;
}
