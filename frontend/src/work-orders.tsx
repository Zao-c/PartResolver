import { useRef, useState } from "react";
import { Alert, Button, Descriptions, Input, Modal, Select, Table, Tag } from "antd";
import { Link, useParams } from "react-router-dom";
import { api, useResource, type Identity, type RequestDetail, type RequestRecord } from "./api";
import { LoadState, Title, usePrincipal } from "./shared";

const statuses: Record<string, [string, string]> = {
  DRAFT: ["待审批", "gold"], APPROVED: ["已审批", "blue"],
  DELIVERED: ["已送达", "green"], BLOCKED: ["已阻断", "red"],
  // Terminal states. They are listed here so a closed request renders as a
  // readable label instead of its raw enum value in the queue and the detail.
  WITHDRAWN: ["已撤回", "default"], REJECTED: ["已驳回", "volcano"],
};
// Only these two may still be decided: delivered/terminal rows are history.
const CLOSABLE = ["DRAFT", "APPROVED"];
const people: Record<string, string> = { "eng:demo": "工程师", "tech:demo": "维修技师", "auditor:demo": "审计员" };
// One place for the four confirmation dialogs, so their wording cannot drift
// apart from the action each one performs.
type RequestAction = "approve" | "submit" | "withdraw" | "reject";
const MODAL_COPY: Record<RequestAction, { title: string; ok: string; hint: string }> = {
  approve: { title: "确认审批", ok: "确认通过", hint: "请确认当前需求行、申请数量和资料证据。" },
  submit: { title: "确认模拟提报", ok: "确认提报", hint: "提交后将在本机演示库生成工单和回执。" },
  withdraw: { title: "确认撤回申请", ok: "确认撤回", hint: "撤回后该申请转为终态，从待办队列移除，且不能再审批或投递。" },
  reject: { title: "确认驳回申请", ok: "确认驳回", hint: "驳回后该申请转为终态，原因会记入审计，申请人可据此重提。" },
};
const requestUrl = (id: string) => "/requests/" + encodeURIComponent(id);
const orderUrl = (id: string) => "/work-orders/" + encodeURIComponent(id);
function Status({ value }: { value: string }) {
  const [label, color] = statuses[value] || [value, "default"];
  return <Tag color={color}>{label}</Tag>;
}
type QueueItem = RequestRecord & { part_number?: string; asset_id?: string; request_quantity?: number; unit?: string; updated_at: string };
type Queue = { items: QueueItem[]; total: number; page: number; page_size: number };

export function WorkOrders() {
  const principal = usePrincipal();
  const [selection, setSelection] = useState({ status: "", page: 1 });
  const queue = useResource<Queue>("product/requests", { ...selection, principal });
  return <div className="page">
    <Title name="业务工单" description={principal === "auditor:demo" ? "查看演示申请及回执。" : "处理和查看当前身份创建的备件申请。"} />
    <section className="surface business-panel">
      <div className="panel-head"><h2>备件申请队列</h2>
        <Select aria-label="申请状态" style={{ minWidth: 128 }} value={selection.status}
          options={[{ value: "", label: "全部状态" }, ...Object.entries(statuses).map(([value, [label]]) => ({ value, label }))]}
          onChange={status => setSelection({ status, page: 1 })} />
      </div>
      <LoadState {...queue} />
      {queue.data && <Table<QueueItem> rowKey="request_id" size="small" dataSource={queue.data.items}
        locale={{ emptyText: "此状态下暂无备件申请" }} scroll={{ x: 690 }}
        pagination={{ current: queue.data.page, total: queue.data.total, pageSize: queue.data.page_size,
          showSizeChanger: false, onChange: page => setSelection(old => ({ ...old, page })) }}
        columns={[
          { title: "需求编号", render: (_, item) => <Link to={requestUrl(item.request_id)}>{item.request_id}</Link> },
          { title: "申请状态", dataIndex: "status", render: value => <Status value={value} /> },
          { title: "料号", dataIndex: "part_number", className: "mono" },
          { title: "设备资产", dataIndex: "asset_id", render: value => value || "—" },
          { title: "本次申请", render: (_, item) => item.request_quantity == null ? "—" : [item.request_quantity, item.unit].filter(Boolean).join(" ") },
          { title: "更新时间", dataIndex: "updated_at", render: date => new Date(date).toLocaleString("zh-CN") },
        ]} />}
    </section>
  </div>;
}

function RequestLines({ detail, canObserve }: { detail: RequestDetail; canObserve: boolean }) {
  return <section className="surface business-panel request-detail">
    <div className="panel-head"><h2>{detail.request.request_id}</h2><Status value={detail.request.status} /></div>
    {detail.lines.map(line => <div className="request-line" key={line.line_id}>
      <strong className="mono">{line.part_number}</strong><span className="mono">位号 {line.bom_position}</span>
      <span>BOM 用量 {line.bom_quantity ?? "—"}</span><span>本次申请 {line.request_quantity} {line.unit}</span>
      {canObserve && line.pdf_page && line.assembly_number && line.occurrence_id ?
        <Link className="mono" to={"/drawings/" + encodeURIComponent(line.assembly_number) + "?" + new URLSearchParams({
          version: line.document_version_id, occurrence: line.occurrence_id, sheet: "bom",
          ...(line.asset_id ? { asset: line.asset_id } : {}),
        })}>BOM 原页 {line.pdf_page}</Link> : line.pdf_page ? <span className="mono">BOM 原页 {line.pdf_page}</span> : null}
    </div>)}
  </section>;
}

export function RequestPage({ identity }: { identity?: Identity }) {
  const principal = usePrincipal();
  const { requestId = "" } = useParams();
  return <RequestById key={requestId} requestId={requestId} principal={principal} identity={identity} />;
}

function RequestById({ requestId, principal, identity }: { requestId: string; principal: string; identity?: Identity }) {
  const result = useResource<RequestDetail>("product/requests/" + encodeURIComponent(requestId), { principal });
  const [action, setAction] = useState<RequestAction>();
  const [reviewedAction, setReviewedAction] = useState<RequestAction>();
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const busy = useRef(false);
  const detail = result.data;
  const owner = detail?.request.requested_by === principal;
  const status = detail?.request.status || "";
  const canReview = Boolean(identity?.permissions.includes("check:approve"));
  const canSubmit = Boolean(identity?.permissions.includes("request:submit"));
  const allowed: Record<RequestAction, boolean> = {
    approve: status === "DRAFT" && canReview,
    submit: status === "APPROVED" && owner && canSubmit,
    withdraw: owner && CLOSABLE.includes(status) && (canSubmit || Boolean(identity?.permissions.includes("case:observe"))),
    reject: CLOSABLE.includes(status) && canReview,
  };
  const needsReason = action === "withdraw" || action === "reject";
  const ready = Boolean(action && allowed[action] && !result.loading && !error && !saving && (!needsReason || reason.trim()));
  function openAction(next: RequestAction) {
    if (busy.current || !allowed[next]) return;
    setReviewedAction(undefined); setAction(next); setReason(""); setError("");
  }
  function checkLatest() {
    if (busy.current) return;
    if (action && error) setReviewedAction(action);
    setAction(undefined); setReason(""); setError("");
    result.retry();
  }
  async function perform() {
    if (!action || !ready || busy.current) return;
    busy.current = true; setSaving(true); setError("");
    try {
      const key = "pr-submit:" + principal + ":" + requestId;
      const operation = action === "submit" ? sessionStorage.getItem(key) || crypto.randomUUID() : undefined;
      if (operation) sessionStorage.setItem(key, operation);
      await api<RequestDetail>("product/request-action", {}, undefined, {
        request_id: requestId, principal_id: principal, action, operation_id: operation,
        ...(needsReason ? { reason: reason.trim() } : {}),
      });
      setAction(undefined); setReason(""); setReviewedAction(undefined); result.retry();
    } catch (failure) {
      setError((failure as Error).message);
    } finally { busy.current = false; setSaving(false); }
  }
  return <div className="page business-page">
    <Title name="需求申请" description="核对原页证据、申请数量和处理进度。"><Link to="/work-orders">返回申请队列</Link></Title>
    <LoadState {...result} />
    {reviewedAction && <Alert type="info" showIcon
      title={detail ? "已核对最新申请状态：" + (statuses[status]?.[0] || status) : "正在核对本次操作的最新状态"}
      description={detail ? "请根据当前状态及工单回执判断操作结果，再选择后续操作。" : "请等待业务数据读取完成；读取失败时使用重试入口。"} />}
    {detail && <>
      <RequestLines detail={detail} canObserve={Boolean(identity?.permissions.includes("case:observe"))} />
      <section className="surface business-panel">
        <div className="panel-head"><h2>审批与提报</h2><div><Tag color="blue">模拟投递</Tag><Button size="small" disabled={saving || Boolean(action)} onClick={checkLatest}>刷新状态</Button></div></div>
        <Descriptions size="small" column={{ xs: 1, sm: 2 }} items={[
          { key: "requester", label: "申请人", children: people[detail.request.requested_by] || detail.request.requested_by },
          { key: "approval", label: "审批", children: detail.approval
            ? (people[detail.approval.approved_by] || detail.approval.approved_by) + " · " + new Date(detail.approval.approved_at).toLocaleString("zh-CN") : "待审批" },
          // A terminal request must say WHO closed it and WHY: that reason is the
          // whole record of a decision nobody can undo.
          ...(detail.request.decided_by || detail.request.decision_reason ? [{
            key: "decision", label: detail.request.status === "REJECTED" ? "驳回" : "撤回",
            children: [
              people[detail.request.decided_by || ""] || detail.request.decided_by || "—",
              detail.request.decided_at ? new Date(detail.request.decided_at).toLocaleString("zh-CN") : "",
            ].filter(Boolean).join(" · "),
          }, {
            key: "reason", label: "处理原因", children: detail.request.decision_reason || "—",
          }] : []),
          ...(detail.request.supersedes_request_id ? [{
            key: "supersedes", label: "原申请",
            children: <Link to={requestUrl(detail.request.supersedes_request_id)}>{detail.request.supersedes_request_id}</Link>,
          }] : []),
        ]} />
        {allowed.approve && <Button type="primary" disabled={saving || Boolean(action)} onClick={() => openAction("approve")}>审批通过</Button>}
        {allowed.submit && <Button type="primary" disabled={saving || Boolean(action)} onClick={() => openAction("submit")}>模拟提报</Button>}
        {allowed.withdraw && <Button disabled={saving || Boolean(action)} onClick={() => openAction("withdraw")}>撤回申请</Button>}
        {allowed.reject && <Button danger disabled={saving || Boolean(action)} onClick={() => openAction("reject")}>驳回申请</Button>}
        {detail.delivery && <Link to={orderUrl(detail.delivery.work_order_id)}>查看工单回执</Link>}
      </section>
    </>}
    <Modal open={Boolean(action)} title={MODAL_COPY[action || "approve"].title}
      okText={MODAL_COPY[action || "approve"].ok} cancelText="取消" confirmLoading={saving}
      okButtonProps={{ danger: action === "reject", disabled: !ready }}
      cancelButtonProps={{ disabled: saving }}
      onCancel={() => { if (!busy.current) { if (error) checkLatest(); else { setAction(undefined); setReason(""); } } }} onOk={perform}>
      <p>{MODAL_COPY[action || "approve"].hint}</p>
      {needsReason && <label className="business-alert" htmlFor="decision-reason">
        {action === "withdraw" ? "撤回原因" : "驳回原因"}（必填）
        <Input.TextArea id="decision-reason" rows={3} maxLength={500} disabled={saving || Boolean(error)} value={reason}
          placeholder={action === "withdraw" ? "例如：数量填错，改为 2 件重新提交" : "例如：证据不足，请补充版次核对"}
          onChange={event => setReason(event.target.value)} />
      </label>}
      {error && <Alert className="business-alert" type="error" title={error}
        description="请先读取服务端最新申请状态，再决定后续操作。"
        action={<Button size="small" onClick={checkLatest}>核对最新状态</Button>} />}
    </Modal>
  </div>;
}

export function WorkOrderPage() {
  const principal = usePrincipal();
  const { workOrderId = "" } = useParams();
  const result = useResource<RequestDetail>("product/work-orders/" + encodeURIComponent(workOrderId), { principal });
  const delivery = result.data?.delivery;
  return <div className="page business-page">
    <Title name="工单回执" description="根据工单编号查看数据库中的投递结果。"><Link to="/work-orders">返回申请队列</Link></Title>
    <LoadState {...result} />
    {delivery && result.data && <section className="surface business-panel">
      <div className="panel-head"><h2>{delivery.work_order_id}</h2><Tag color="green">模拟投递已送达</Tag></div>
      <Descriptions column={{ xs: 1, sm: 2 }} items={[
        { key: "receipt", label: "回执编号", children: delivery.receipt_id },
        { key: "request", label: "来源申请", children: <Link to={requestUrl(result.data.request.request_id)}>{result.data.request.request_id}</Link> },
        { key: "part", label: "料号", children: <span className="mono">{delivery.part_number}</span> },
        { key: "quantity", label: "申请数量", children: [delivery.quantity, result.data.lines[0]?.unit].filter(Boolean).join(" ") },
        { key: "received", label: "回执时间", children: new Date(delivery.received_at).toLocaleString("zh-CN") },
      ]} />
      {principal === "auditor:demo" && <Link to={"/audit?" + new URLSearchParams({ reference: delivery.work_order_id })}>追溯工单审计</Link>}
    </section>}
  </div>;
}
