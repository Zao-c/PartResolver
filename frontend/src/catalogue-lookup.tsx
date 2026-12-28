import { FieldTable as Table } from "./FieldTable";
import { useState } from "react";
import { Alert, Button, Input, Pagination, Select } from "antd";
import { useResource } from "./api";
import { CalloutMap, type Mark } from "./callout-map";

type Version = { version: string; configuration: string };
type Hit = { row_id: number; part_number: string; pdf_page: number; position: string;
  description: string | null; quantity: number | null; version: string; assembly: string;
  parent_group: string; parent_position: string; drawing: string; section: string };

type SheetResult = {
  labels: string[];
  panels: {row_id: number; png: string; marks: Mark[]; vision:string}[];
  pairs: {region: number | null}[];
};

function SheetComparison({rows, principal}: {rows: Hit[]; principal: string}) {
  const [open, setOpen] = useState(false);
  const [indices, setIndices] = useState([0, 1]);
  const [region, setRegion] = useState<number | null>(null);
  const pair = indices.map(i => rows[i]);
  const request = useResource<SheetResult>(open ? "product/local-catalogues/compare" : null,
    {principal, version: rows[0].version, rows: pair.map(r=>r.row_id).join(",")});
  const data = request.data;
  const strongest = data?.pairs[0]?.region;
  const options = rows.map((r,i)=>({value:i,label:"候选 "+(i+1)+" · 明细页 "+r.pdf_page+" · 位号 "+r.position}));
  return <section>
    <Button onClick={()=>setOpen(!open)}>{open ? "收起图面" : "并排对比装配图"}</Button>
    {open && <>
      <p>仅对比本页候选的图面中部。红框标出灰度差异最大的区域，图幅或视角变化也会产生差异，请核对位号和引线。</p>
      <div style={{display:"flex",flexWrap:"wrap",gap:12}}>
        {indices.map((value, side)=><Select key={side} value={value} aria-label={side ? "右图" : "左图"}
          options={options.filter(o=>o.value!==indices[1-side])}
          onChange={v=>{setIndices(side ? [indices[0],v]:[v,indices[1]]);setRegion(null);}}/>)}
      </div>
      {request.loading && <p>正在核对装配图与明细行…</p>}
      {request.error && <Alert type="warning" message={request.error.message}/>}
      {data && <>
        <p>{strongest == null ? "缩略图未检出差异，仍需核原图。" : "差异最大："+data.labels[strongest]} 点击区域名称同步放大。</p>
        <Button onClick={()=>setRegion(null)} type={region===null?"primary":"default"}>全览</Button>
        {data.labels.map((name,i)=><Button key={name} onClick={()=>setRegion(i)}
          type={region===i?"primary":"default"}>{name}</Button>)}
        <div style={{display:"grid",gridTemplateColumns:"repeat(2,minmax(0,1fr))",gap:10}}>
          {data.panels.map(({row_id,png,marks,vision},i)=><figure key={row_id} style={{margin:"12px 0"}}>
            <figcaption>{options[indices[i]].label}</figcaption>
            <CalloutMap png={png} marks={marks} vision={vision} alt={"候选装配图 "+(indices[i]+1)}
              principal={principal} version={pair[i].version} position={pair[i].position}
              region={region} strongest={strongest}/>
          </figure>)}
        </div>
        <p>青框标出与查询位号相符的读数。点击图中数字或疑似引线端点查阅本页物料，识别结果需核对原件。</p>
      </>}
    </>}
  </section>;
}

export function CatalogueLookup({principal}: {principal: string}) {
  const books = useResource<Version[]>("product/local-catalogues", { principal });
  const [version, setVersion] = useState<string>();
  const [part, setPart] = useState("");
  const [position, setPosition] = useState("");
  const [assembly, setAssembly] = useState("");
  const [parentGroup, setParentGroup] = useState("");
  const [parentPosition, setParentPosition] = useState("");
  const [drawing, setDrawing] = useState("");
  const [sectionMode, setSectionMode] = useState("exact");
  function resetContext() {
    setParentPosition(""); setDrawing(""); setSectionMode("exact");
    setPosition(""); setAssembly(""); setParentGroup(""); setSection(""); setPdfPage(""); setQuery("");
  }
  const [section, setSection] = useState("");
  const [pdfPage, setPdfPage] = useState("");
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState("");
  const search = useResource<{total: number; candidates: Hit[]; clarification?: string}>(query && version ? "search" : null,
    { principal, scope: "local_catalogue", version, text: query, position, assembly, parent_group: parentGroup,
      section, section_mode: section.trim() ? sectionMode : "exact", drawing,
      parent_position: parentPosition, pdf_page: pdfPage, offset: (page - 1) * 25 });
  if (!books.data?.length) return null;
  return <section className="surface docs-card">
    <h2>本机图册查件</h2>
    <p>选择机型与版次后输入完整料号。识别结果仅供复核，请打开原页查看标记行。</p>
    <form className="document-form catalogue-form" onSubmit={event => {
      event.preventDefault(); setPage(1); setQuery(part.trim());
    }}>
      <label>机型与配置<Select placeholder="选择图册" value={version}
        options={books.data.map(v => ({value: v.version, label: v.version + " · " + v.configuration}))}
        onChange={value => {setVersion(value); resetContext();}} /></label>
      <label>料号<Input value={part} maxLength={48} onChange={e => {
        setPart(e.target.value); resetContext();
      }} /></label>
      <label>位号（选填）<Input value={position} maxLength={32} placeholder="保留前导零"
        onChange={e => {setPosition(e.target.value); setQuery("");}} /></label>
      <label>总成名（选填）<Input value={assembly} maxLength={120} placeholder="图上完整英文名"
        onChange={e => {setAssembly(e.target.value); setQuery("");}} /></label>
      <label>上级组号（选填）<Input value={parentGroup} maxLength={48} placeholder="Used-In 编号"
        onChange={e => {setParentGroup(e.target.value); setQuery("");}} /></label>
      <label>上级位号（选填）<Input value={parentPosition} maxLength={32} placeholder="Used-In 后的 Pos."
        onChange={e => {setParentPosition(e.target.value); setQuery("");}} /></label>
      <label>装配图号（选填）<Input value={drawing} maxLength={64} placeholder="Assembly Drawing 完整编号"
        onChange={e => {setDrawing(e.target.value); setQuery("");}} /></label>
      <label>配置段匹配<Select value={sectionMode}
        options={[{value:"exact",label:"完整段名"},{value:"fragment",label:"部分配置词（需复核）"}]}
        onChange={value => {setSectionMode(value); setQuery("");}} /></label>
      <label>配置段（选填）<Input value={section} maxLength={300} placeholder={sectionMode === "exact" ? "完整段标题，不含图页提示" : "完整配置词，至少四位"}
        onChange={e => {setSection(e.target.value); setQuery("");}} /></label>
      <label>PDF 页码（选填）<Input value={pdfPage} maxLength={7} inputMode="numeric"
        onChange={e => {setPdfPage(e.target.value); setQuery("");}} /></label>
      <Button type="primary" htmlType="submit" disabled={!version || !part.trim()} loading={search.refreshing}>查找零件</Button>
    </form>
    {search.error && <Alert type="error" message={search.error.message} />}
    {search.data?.clarification && <Alert type="warning"
      message={(search.data.total ? "找到 " + search.data.total + " 行。" : "") + search.data.clarification} />}
    {search.data && (search.data.total > 0 || !search.data.clarification) && <Table<Hit> rowKey="row_id" pagination={false} size="small"
      locale={{emptyText:"本册索引没有匹配行，请检查料号或切换版次。"}} dataSource={search.data.candidates}
      columns={[
        {title:"料号", dataIndex:"part_number"}, {title:"位号",dataIndex:"position"},
        {title:"总成名",render:(_,r)=>r.assembly || "待核"},
        {title:"上级组号 / 位号",render:(_,r)=>[r.parent_group || "待核",r.parent_position || "待核"].join(" / ")},
        {title:"装配图号",render:(_,r)=>r.drawing || "待核"},
        {title:"配置段",render:(_,r)=>r.section || "待核"},
        {title:"名称",dataIndex:"description"}, {title:"数量",render:(_,r)=>r.quantity ?? "待核"},
        {title:"原页",render:(_,r)=><a target="_blank" rel="noreferrer"
          href={"/api/product/local-catalogues/page?" + new URLSearchParams({principal,version:r.version,row:String(r.row_id)})}>
          查看第 {r.pdf_page} 页</a>}
      ]} />}
    {search.data && search.data.candidates.length>1 &&
      <SheetComparison principal={principal} rows={search.data.candidates}
        key={JSON.stringify([principal,version,search.data.candidates.map(r=>r.row_id)])}/>}
    {search.data && search.data.total>25 &&
      <Pagination current={page} onChange={setPage} total={search.data.total} pageSize={25} showSizeChanger={false}/>}
  </section>;
}
