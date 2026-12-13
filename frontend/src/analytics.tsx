import { useState, type FormEvent } from "react";
import { Alert, Button, Input, Select, Table, Tabs, Tag } from "antd";
import { Link } from "react-router-dom";
import { useResource } from "./api";
import { LoadState, Title, usePrincipal } from "./shared";

type StockRow = { part_number: string; warehouse: string; unit: string; on_hand: number | null; status: string; shortage?: number };
type Stock = { status: string; checked?: number; risk_count?: number; unknown_count?: number;
  snapshot?: { id: string; as_of?: string }; rows?: StockRow[] };
type Order = { work_order_id: string; request_id: string; receipt_id: string; quantity: number;
  pdf_page?: number; bom_position?: string };
type Impact = { status: string; match_count?: number; rows: Order[] };
type EditionRow = { part_number: string; quantity: number; unit?: string; pdf_page: number; occurrence_id: string };
type Change = { status: string; reason?: string; assembly_number: string; bom_position: string;
  old_candidates?: number; new_candidates?: number; before?: EditionRow; after?: EditionRow; orders?: Impact };
const stockExamples = ["哪些备件库存低于 5 件？", "495765-0000 申请 3 件库存够吗？"];

function StockQuery() {
  const principal = usePrincipal();
  const [input, setInput] = useState(stockExamples[0]);
  const [question, setQuestion] = useState("");
  const result = useResource<Stock>(question ? "inventory-risk" : null, { question, principal });
  function ask(text: string) {
    if (question === text) result.retry();
    else setQuestion(text);
  }
  const data = result.data;
  return <>
    <form className="analytics-form" onSubmit={event => { event.preventDefault(); if (input.trim()) ask(input.trim()); }}>
      <label htmlFor="stock-question">库存问题<Input className="mono" id="stock-question" value={input} onChange={event => setInput(event.target.value)} /></label>
      <Button type="primary" htmlType="submit" disabled={!input.trim()}>查询库存风险</Button>
    </form>
    <div className="analytics-examples">{stockExamples.map(example =>
      <Button className="mono" size="small" key={example} onClick={() => { setInput(example); ask(example); }}>{example}</Button>)}</div>
    <LoadState {...result} />
    {data?.status === "clarify" && <Alert type="info" title="请按示例填写库存阈值、仓库或料号" />}
    {(data?.status === "no_scope_data" || data?.status === "unknown_part") &&
      <Alert type="warning" title="库存快照中没有这个查询范围的记录" />}
    {data?.status === "answered" && <>
      <p className="analytics-summary">检查 <strong>{data.checked}</strong> 条 · 库存不足 <strong>{data.risk_count}</strong> 条 · 待确认 <strong>{data.unknown_count}</strong> 条</p>
      <p className="meta">模拟库存快照 {data.snapshot?.id} {data.snapshot?.as_of}</p>
      <Table<StockRow> size="small" pagination={false} scroll={{ x: 530 }} locale={{ emptyText: "当前范围没有需关注的库存行" }}
        rowKey={row => row.part_number + "/" + row.warehouse} dataSource={data.rows} columns={[
          { title: "料号", dataIndex: "part_number", className: "mono" }, { title: "仓库", dataIndex: "warehouse" },
          { title: "现有量", render: (_, row) => row.status === "unknown_stock" ? "—" : [row.on_hand, row.unit].filter(value => value != null).join(" ") },
          { title: "缺口", dataIndex: "shortage", render: value => value ?? "—" },
          { title: "判定", dataIndex: "status", render: value => <Tag color={value === "available" ? "green" : "orange"}>
            {{ available: "库存够用", insufficient: "库存不足", unknown_stock: "库存待确认" }[value as string] || value}</Tag> },
        ]} />
    </>}
  </>;
}

function ImpactResult({ data }: { data: Impact }) {
  if (data.status === "clarify") return <Alert type="info" title="请输入料号并选择资料版次" />;
  if (data.status === "unavailable") return <Alert type="info" title="业务库暂无可核对的投递记录" />;
  if (data.status === "no_match") return <Alert type="info" title="本版次没有匹配的已回执工单" />;
  return <>
    <p className="analytics-summary">匹配 {data.match_count} 张已回执工单{data.rows.length < (data.match_count || 0) ? ` · 显示前 ${data.rows.length} 张` : ""}</p>
    <Table<Order> size="small" rowKey="work_order_id" scroll={{ x: 725 }} dataSource={data.rows} columns={[
      { title: "工单", render: (_, row) => <Link to={"/work-orders/" + encodeURIComponent(row.work_order_id)}>{row.work_order_id}</Link> },
      { title: "回执", dataIndex: "receipt_id" }, { title: "数量", dataIndex: "quantity" },
      { title: "BOM 依据", className: "mono", render: (_, row) => row.pdf_page ? `第 ${row.pdf_page} 页 · 位号 ${row.bom_position}` : "待核对" },
    ]} />
  </>;
}

function ImpactQuery() {
  const principal = usePrincipal();
  const [part, setPart] = useState("2543086-0000");
  const [version, setVersion] = useState("issue-B");
  const [query, setQuery] = useState<{ part_number: string; version: string }>();
  const result = useResource<Impact>(query ? "work-order-impact" : null, { ...query, principal });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (query?.part_number === part.trim() && query?.version === version) result.retry();
    else setQuery({ part_number: part.trim(), version });
  }
  return <>
    <form className="analytics-form" onSubmit={submit}>
      <label htmlFor="impact-part">料号<Input className="mono" id="impact-part" value={part} onChange={event => setPart(event.target.value)} /></label>
      <label>资料版次<Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="工单资料版次" value={version} onChange={setVersion}
        options={[{ value: "issue-B", label: "Issue B" }, { value: "2003", label: "2003" }]} /></label>
      <Button type="primary" htmlType="submit" disabled={!part.trim()}>查受影响工单</Button>
    </form>
    <LoadState {...result} />
    {result.data && <ImpactResult data={result.data} />}
  </>;
}

const changeReasons: Record<string, string> = {
  slot_not_unique: "此位号在两版中缺行或有多条候选",
  evidence_not_bound: "资料证据尚未完成版次绑定",
  configuration_not_aligned: "两版记录的设备配置不同",
  quantity_missing: "至少有一版缺少用量",
  description_changed: "描述有变化，需要人工核对",
  unsupported_part_number: "旧料号需要人工核对",
};
function Edition({ row, version, assembly, canObserve }: { row: EditionRow; version: string; assembly: string; canObserve: boolean }) {
  return <div className="edition-review">
    <strong className="mono">{version === "issue-B" ? "Issue B" : version}</strong>
    <p className="mono">{row.part_number} · 用量 {row.quantity ?? "—"} {row.unit}</p>
    {canObserve && row.occurrence_id ? <Link className="mono" to={"/drawings/" + encodeURIComponent(assembly) + "?" + new URLSearchParams({
      version, occurrence: row.occurrence_id, sheet: "bom",
    })}>查看 BOM 第 {row.pdf_page} 页</Link> : <span className="mono">BOM 第 {row.pdf_page} 页</span>}
  </div>;
}
function ChangeQuery({ canObserve }: { canObserve: boolean }) {
  const principal = usePrincipal();
  const [assembly, setAssembly] = useState("2524111-0100");
  const [position, setPosition] = useState("010");
  const [query, setQuery] = useState<{ assembly: string; position: string }>();
  const result = useResource<Change>(query ? "engineering-change" : null, { ...query, principal });
  const data = result.data;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (query?.assembly === assembly.trim() && query?.position === position.trim()) result.retry();
    else setQuery({ assembly: assembly.trim(), position: position.trim() });
  }
  return <>
    <form className="analytics-form" onSubmit={submit}>
      <label htmlFor="change-assembly">装配号<Input className="mono" id="change-assembly" value={assembly} onChange={event => setAssembly(event.target.value)} /></label>
      <label htmlFor="change-position">位号<Input className="mono" id="change-position" value={position} onChange={event => setPosition(event.target.value)} /></label>
      <Button type="primary" htmlType="submit" disabled={!assembly.trim() || !position.trim()}>对比两个版次</Button>
    </form>
    <LoadState {...result} />
    {data?.status === "clarify" && <Alert type="info" title="请输入有效的装配号和位号" />}
    {data?.status === "review_required" && <Alert type="warning" title={changeReasons[data.reason || ""] || "需要核对两版 BOM"}
      description={data.reason === "slot_not_unique" ? `2003 有 ${data.old_candidates} 条，Issue B 有 ${data.new_candidates} 条` : undefined} />}
    {data?.status === "changed" && <Tag color="orange">关键字段有变化</Tag>}
    {data?.status === "unchanged" && <Tag color="green">关键字段一致</Tag>}
    {data?.before && data.after && <div className="edition-grid">
      <Edition row={data.before} version="2003" assembly={data.assembly_number} canObserve={canObserve} />
      <Edition row={data.after} version="issue-B" assembly={data.assembly_number} canObserve={canObserve} />
    </div>}
    {data?.orders && <ImpactResult data={data.orders} />}
  </>;
}

export function Analytics({ canObserve, canInspectOrders }: { canObserve: boolean; canInspectOrders: boolean }) {
  const tabs = [{ key: "stock", label: "库存风险", children: <StockQuery /> }];
  if (canInspectOrders) tabs.push(
    { key: "impact", label: "工单影响", children: <ImpactQuery /> },
    { key: "change", label: "工程变更", children: <ChangeQuery canObserve={canObserve} /> });
  return <div className="page business-page">
    <Title name="企业问数" description="按库存快照、工单回执和 BOM 版次核对业务。" />
    <section className="surface business-panel"><Tag color="blue">本地模拟库存与工单</Tag><Tabs destroyOnHidden items={tabs} /></section>
  </div>;
}
