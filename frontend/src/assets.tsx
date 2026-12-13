import { useState, type FormEvent } from "react";
import { Alert, Button, Descriptions, Input, InputNumber, Table, Tag } from "antd";
import { Link, useParams } from "react-router-dom";
import { drawingUrl, isCitable, useResource, type Row } from "./api";
import { LoadState, Title, usePrincipal } from "./shared";

type Asset = { asset_id: string; serial_number: string; display_name: string; equipment_model: string;
  base_configuration_id: string; base_document_version: string; installed_source?: { doc_ref?: string };
  retrofits: { retrofit_id: string; title: string; status: string; effective_from?: string }[] };
type Match = { status: string; message?: string; configuration_id: string; effective_part_number: string;
  effective_option_code: string; basis_summary: string; target_record?: Row };
type StockRow = { part_number: string; warehouse: string; unit: string; on_hand: number | null;
  shortage: number | null; status: "available" | "insufficient" | "unknown_stock" };
type Stock = { status: string; snapshot?: { as_of?: string }; rows?: StockRow[] };
const stockLabels = { available: "库存够用", insufficient: "库存不足", unknown_stock: "库存待确认" };

function Inventory({ part = "" }: { part?: string }) {
  const principal = usePrincipal();
  const [number, setNumber] = useState(part);
  const [quantity, setQuantity] = useState<number | null>(1);
  const [query, setQuery] = useState("");
  const response = useResource<Stock>(query ? "inventory-risk" : null, { question: query, principal });
  const valid = /^\d{3,7}-\d{4}$/.test(number.trim()) && quantity !== null
    && Number.isInteger(quantity) && quantity >= 1 && quantity <= 999999;
  function search(event: FormEvent) {
    event.preventDefault();
    if (!valid) return;
    const next = number.trim() + " 申请 " + quantity + " 件库存够吗？";
    if (next === query) response.retry();
    else setQuery(next);
  }
  return <section className="surface business-panel">
    <div className="panel-head"><h2>备件库存</h2><Tag color="blue">模拟库存</Tag></div>
    <form className="stock-form" onSubmit={search}>
      <label htmlFor="stock-part">料号<Input className="mono" id="stock-part" value={number} placeholder="例如 495765-0000"
        onChange={event => { setNumber(event.target.value); setQuery(""); }} /></label>
      <label htmlFor="stock-quantity">需求数量<InputNumber id="stock-quantity" min={1} max={999999} precision={0}
        value={quantity} onChange={value => { setQuantity(value); setQuery(""); }} /></label>
      <Button htmlType="submit" type="primary" disabled={!valid} loading={response.loading}>查询库存</Button>
    </form>
    <LoadState {...response} />
    {response.data?.status === "unknown_part" && <Alert type="warning" title="当前库存快照没有该料号记录" />}
    {response.data?.status === "clarify" && <Alert type="warning" title="请核对料号和需求数量" />}
    {response.data?.rows?.length ? <>
      <p className="meta">按仓库比较需求量{response.data.snapshot?.as_of ? " · 快照 " + response.data.snapshot.as_of : ""}</p>
      <Table<StockRow> size="small" rowKey={row => row.part_number + "/" + row.warehouse} pagination={false}
        scroll={{ x: 410 }} dataSource={response.data.rows} columns={[
          { title: "仓库", dataIndex: "warehouse" },
          { title: "现有量", render: (_, row) => row.status === "unknown_stock" ? "—" : [row.on_hand, row.unit].filter(value => value != null).join(" ") },
          { title: "缺口", dataIndex: "shortage", render: value => value ?? "—" },
          { title: "判断", dataIndex: "status", render: (value: StockRow["status"]) =>
            <Tag color={value === "available" ? "green" : "orange"}>{stockLabels[value]}</Tag> },
        ]} />
    </> : null}
  </section>;
}

export function Assets() {
  const principal = usePrincipal();
  const assets = useResource<{ assets: Asset[] }>("assets", { principal });
  const [filter, setFilter] = useState("");
  const search = filter.trim().toLowerCase();
  return <div className="page business-page">
    <Title name="设备与备件" description="核对设备配置、改装记录和备件库存。" />
    <section className="surface business-panel">
      <div className="panel-head"><h2>设备资产</h2><Tag color="blue">演示资产</Tag></div>
      <Input className="business-search" aria-label="搜索设备" placeholder="搜索设备编号、序列号或名称" value={filter} onChange={event => setFilter(event.target.value)} />
      <LoadState {...assets} />
      {assets.data && <Table<Asset> rowKey="asset_id" size="small" pagination={false} scroll={{ x: 580 }}
        locale={{ emptyText: "没有符合条件的资产" }}
        dataSource={assets.data.assets.filter(asset => [asset.asset_id, asset.serial_number, asset.display_name, asset.equipment_model]
          .join(" ").toLowerCase().includes(search))}
        columns={[
          { title: "资产编号", render: (_, asset) => <Link to={"/assets/" + encodeURIComponent(asset.asset_id)}>{asset.asset_id}</Link> },
          { title: "设备名称", dataIndex: "display_name" },
          { title: "序列号", dataIndex: "serial_number", className: "mono" },
          { title: "配置", dataIndex: "base_configuration_id", className: "mono" },
        ]} />}
    </section>
    <Inventory />
  </div>;
}

export function AssetPage({ canObserve }: { canObserve: boolean }) {
  const principal = usePrincipal();
  const { assetId = "" } = useParams();
  const records = useResource<{ assets: Asset[] }>("assets", { principal });
  const asset = records.data?.assets.find(item => item.asset_id === assetId);
  const match = useResource<Match>(asset && canObserve ? "asset" : null, {
    asset_id: assetId, text: "摆动滚轮", version: asset?.base_document_version, principal,
  });
  const selected = match.data?.status === "ok" ? match.data : undefined;
  const row = selected?.target_record;
  const citation = useResource<Row>(row ? "evidence" : null, {
    occurrence: row?.occurrence_id, version: asset?.base_document_version, principal,
  });
  return <div className="page business-page">
    <Title name={asset?.display_name || "设备资产"} description={assetId}><Link to="/assets">返回设备与备件</Link></Title>
    <LoadState {...records} />
    {records.data && !asset && <Alert type="warning" title="当前资产清单中没有该编号" />}
    {asset && <>
      <section className="surface business-panel">
        <div className="panel-head"><h2>设备档案</h2><Tag color="blue">演示资产</Tag></div>
        <Descriptions size="small" column={{ xs: 1, sm: 2 }} items={[
          { key: "serial", label: "序列号", children: asset.serial_number },
          { key: "configuration", label: "装机配置", children: <span className="mono">{asset.base_configuration_id}</span> },
          { key: "version", label: "手册版次", children: <span className="mono">{asset.base_document_version}</span> },
          { key: "source", label: "装机记录", children: asset.installed_source?.doc_ref || "待核对" },
        ]} />
        <h3>改装记录</h3>
        {asset.retrofits.length ? <ul className="retrofit-list">{asset.retrofits.map(item =>
          <li key={item.retrofit_id}>{item.title} · {item.effective_from?.slice(0, 10) || "未登记生效日期"} · {item.status === "active" ? "生效" : item.status === "pending" ? "待审" : item.status}</li>)}</ul>
          : <p className="meta">暂无登记改装</p>}
      </section>
      {canObserve && <section className="surface business-panel">
        <div className="panel-head"><h2>适用备件 · 摆动滚轮</h2></div>
        <LoadState {...match} />
        {match.data && !selected && <Alert type="warning" title={match.data.message || "当前资料不足以确认适用备件"} />}
        {selected && <>
          <p><strong className="mono">{selected.effective_part_number}</strong> · 选件 {selected.effective_option_code}</p>
          <p>{selected.basis_summary}</p>
          <LoadState {...citation} />
          {row && citation.data && isCitable(citation.data) && citation.data.evidence_id === row.evidence_id
            && citation.data.document_version_id === row.document_version_id && <Link className="mono" to={drawingUrl(row, {
            principal, version: asset.base_document_version, configuration: selected.configuration_id, asset_id: asset.asset_id,
          }, undefined, "bom")}>核对 BOM 第 {row.pdf_page} 页 · 位号 {row.bom_position}</Link>}
        </>}
      </section>}
      <Inventory key={asset.asset_id + ":" + (selected?.effective_part_number || "")} part={selected?.effective_part_number} />
    </>}
  </div>;
}
