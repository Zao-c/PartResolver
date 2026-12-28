import { FieldTable as Table } from "./FieldTable";
import { useState, type FormEvent } from "react";
import { Alert, Button, Empty, Input, Tag, Timeline } from "antd";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { useResource } from "./api";
import { LoadState, Title, usePrincipal } from "./shared";
import { RequestStatusTag } from "./business-status";

type CaseRow = { case_id: string; status: string; case_revision: number; updated_at: string };
type AuditEvent = { event_id: string; request_id?: string; revision?: number; actor_principal: string; event_kind: string; created_at: string };
type Observation = { revision: number; status?: string; reported_by?: string; check?: string;
  reasons: string[]; tool_calls: { tool?: string; ok?: boolean }[] };
type Line = { line_id: string; part_number: string; assembly_number?: string; bom_position?: string; pdf_page?: number;
  document_version_id?: string; evidence_id?: string; request_quantity: number; unit?: string };
type AuditRequest = { request_id: string; status: string; lines: Line[];
  delivery?: { work_order_id: string; receipt_id: string; received_at: string; synthetic: boolean } };
type Detail = { found: boolean; case: CaseRow; events: AuditEvent[]; observations: Observation[]; requests: AuditRequest[] };
const conditions: Record<string, string> = {
  NEW: "新建", REQUEST_DRAFTED: "已出单", HUMAN_REVIEW: "待人工复核", NEEDS_EVIDENCE: "待补证据",
  BLOCKED: "已阻断", passed: "检查通过",
  REQUEST_READY: "可出单", READY: "证据已确认", failed: "检查未通过",
};
const eventNames: Record<string, string> = {
  request_drafted: "需求已生成", request_approved: "审批通过", submission_enqueued: "提报入队",
  submission_delivered: "投递已送达", submission_recovered: "已恢复投递", submission_blocked: "投递被阻断",
};
const names: Record<string, string> = { "eng:demo": "工程师", "tech:demo": "维修技师", "auditor:demo": "审计员", system: "系统" };
const date = (value: string) => new Date(value).toLocaleString("zh-CN");
const caseUrl = (id: string) => "/audit/" + encodeURIComponent(id);

function AuditSearchForm({ reference, onSearch }: { reference: string; onSearch: (value: string) => void }) {
  const [draft, setDraft] = useState(reference);
  function search(event: FormEvent) {
    event.preventDefault();
    const value = draft.trim();
    setDraft(value);
    onSearch(value);
  }
  return <form className="analytics-form" onSubmit={search}>
    <label htmlFor="audit-reference">业务编号<Input id="audit-reference" maxLength={80} allowClear
      placeholder="输入完整维修单、需求或工单编号" value={draft} onChange={event => setDraft(event.target.value)} /></label>
    <Button type="primary" htmlType="submit">查询审计</Button>
  </form>;
}

export function AuditCatalogue() {
  const principal = usePrincipal();
  const [params, setParams] = useSearchParams();
  const reference = params.get("reference") || "";
  const page = Number(params.get("page") || "1");
  const rows = useResource<{ items: CaseRow[]; total: number; page: number; page_size: number }>("product/audit", {
    principal, reference, page,
  });
  function search(value: string) {
    if (reference === value && page === 1) rows.retry();
    else setParams(value ? { reference: value } : {});
  }
  return <div className="page business-page">
    <Title name="审计中心" description="按维修单、需求或工单编号回查操作和证据。" />
    <section className="surface business-panel">
      <AuditSearchForm key={reference} reference={reference} onSearch={search} />
      {rows.error && "status" in rows.error && rows.error.status===403 ? <Alert showIcon type="warning" title="当前身份无权读取维修审计" description="如需演示，请在顶部身份菜单选择审计员。服务端会重新核验权限。" /> : <LoadState {...rows} />}
      {rows.data && <Table<CaseRow> size="small" rowKey="case_id" dataSource={rows.data.items} scroll={{ x: 600 }}
        locale={{ emptyText: reference ? "没有匹配的业务编号" : "暂无维修审计记录" }}
        pagination={{ current: rows.data.page, total: rows.data.total, pageSize: rows.data.page_size,
          showSizeChanger: false, onChange: next => setParams({ ...(reference ? { reference } : {}), page: String(next) }) }}
        columns={[
          { title: "维修单", render: (_, row) => <Link to={caseUrl(row.case_id)}>{row.case_id}</Link> },
          { title: "状态", dataIndex: "status", render: value => <Tag>{conditions[value] || value}</Tag> },
          { title: "当前修订", dataIndex: "case_revision" },
          { title: "更新时间", dataIndex: "updated_at", render: date },
        ]} />}
    </section>
  </div>;
}

export function AuditCase() {
  const principal = usePrincipal();
  const { caseId = "" } = useParams();
  const result = useResource<Detail>("product/audit/" + encodeURIComponent(caseId), { principal });
  const data = result.data;
  function exportCase() {
    if (!data) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "PartResolver-audit-" + caseId.replace(/[^a-zA-Z0-9_-]/g, "-") + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <div className="page business-page">
    <Title name="维修审计" description={caseId}><Link to="/audit">返回审计中心</Link></Title>
    <LoadState {...result} />
    {data && <>
      <section className="surface business-panel">
        <div className="panel-head"><h2>业务操作记录</h2><Button onClick={exportCase}>导出审计摘要</Button></div>
        {data.events.length ? <Timeline items={data.events.map(event => ({
          key: event.event_id, color: event.event_kind === "submission_delivered" ? "green" : "blue",
          children: <><strong>{eventNames[event.event_kind] || event.event_kind}</strong>
            <p className="meta">{date(event.created_at)} · {names[event.actor_principal] || event.actor_principal}
              {event.revision != null && " · 修订 " + event.revision}</p></>,
        }))} /> : <Empty description="该维修单暂无业务操作记录" />}
      </section>
      <section className="surface business-panel">
        <div className="panel-head"><h2>工程检查与工具调用</h2></div>
        {data.observations.length ? data.observations.map(item => <details className="audit-observation" key={item.revision}>
          <summary>修订 {item.revision} · {conditions[item.status || ""] || item.status || "待核对"}</summary>
          <p>工程检查 {conditions[item.check || ""] || item.check || "未执行"}</p>
          {item.reasons.length > 0 && <p>检查依据 {item.reasons.join("、")}</p>}
          {item.tool_calls.length ? <ul>{item.tool_calls.map((call, index) =>
            <li key={index}>{call.tool || "未登记工具"} · {call.ok === true ? "完成" : call.ok === false ? "未完成" : "待核对"}</li>)}</ul>
            : <p className="meta">本次修订暂无工具调用记录</p>}
        </details>) : <Empty description="暂无工程检查记录" />}
      </section>
      <section className="surface business-panel">
        <div className="panel-head"><h2>需求、BOM 证据与工单</h2></div>
        {data.requests.length ? data.requests.map(request => <div className="audit-request" key={request.request_id}>
          <Link to={"/requests/" + encodeURIComponent(request.request_id)}>{request.request_id}</Link> <RequestStatusTag value={request.status} />
          {request.lines.map(line => <div className="request-line" key={line.line_id}>
            <strong className="mono">{line.part_number}</strong><span>{line.request_quantity} {line.unit}</span>
            {line.pdf_page && <span className="mono">BOM 第 {line.pdf_page} 页 · 位号 {line.bom_position}</span>}
            {line.evidence_id && <details><summary>证据编号</summary><small className="mono">{line.evidence_id}</small></details>}
          </div>)}
          {request.delivery && <p><Link to={"/work-orders/" + encodeURIComponent(request.delivery.work_order_id)}>
            {request.delivery.work_order_id}</Link> · {request.delivery.receipt_id}</p>}
        </div>) : <Alert type="info" title="该维修单尚无备件申请" />}
      </section>
    </>}
  </div>;
}
