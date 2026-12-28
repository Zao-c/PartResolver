import { useState } from "react";
import { Alert, Button, Tag } from "antd";
import { FileExcelOutlined, FilePdfOutlined, PaperClipOutlined } from "@ant-design/icons";
import { Title } from "./shared";
import { useResource } from "./api";
import { useDemoPost } from "./p4-api";

const demoWorkbook = "backend/evaluation/fixtures/p2_procurement_audit.xlsx";
const metrics = [
  ["total_rows", "总行数"],
  ["issue_count", "异常数"],
  ["trace_complete", "双向溯源完整"],
  ["trace_absent", "无库内依据"],
] as const;

interface Finding {
  code: string;
  message: string;
  needs_human_review: boolean;
  trace_status: string;
  trace_reason?: string | null;
  excel: { sheet: string; row: number; raw_values: Record<string, unknown> };
  pdf: { pdf_file?: string | null; pdf_page?: number | null; occurrence_id?: string | null;
    document_version_id?: string | null } | null;
}

interface CatalogueScope {
  document_id: string;
  document_version_id: string;
  configuration_id: string;
  issue?: string;
  demo_rows?: number;
}

function scopeKey(scope: CatalogueScope) {
  return JSON.stringify([scope.document_id, scope.document_version_id, scope.configuration_id]);
}

function scopeLabel(scope: CatalogueScope) {
  return [scope.document_id, scope.issue || scope.document_version_id, scope.configuration_id].join(" / ");
}

interface AuditReport {
  scope?: CatalogueScope & { source_id: string; versions_checked: string[]; synthetic?: boolean };
  workbook: { name: string; sheets: { sheet: string }[] };
  summary: Record<(typeof metrics)[number][0] | "elapsed_ms", number>;
  issues: Finding[];
  coverage: { status: "COMPLETE" | "PARTIAL" | "INVALID"; reasons: string[];
    review_ready: boolean; rows_scanned: number; rows_audited: number; skipped_rows: number;
    row_limit: number; sheets_examined: number; sheets_total: number };
}

const coverageReasons: Record<string, string> = {
  row_limit_reached: "达到行数上限，请拆分工作簿后继续审查",
  unmapped_sheets: "部分工作表需要确认表头",
  skipped_rows: "部分记录需要核对料号或字段长度",
  invalid_quantity: "部分数量需要人工校验",
  uncached_formulas: "存在待计算的公式，请重新计算并保存 Excel",
  no_auditable_rows: "请提供包含有效料号的采购记录",
  historical_only_parts: "部分料号仅存在于历史版本，请核对当前生效目录",
  unmatched_bom_locations: "部分装配或位号与当前 BOM 不对应，请核对采购记录",
};

function CoverageNotice({ coverage }: { coverage?: AuditReport["coverage"] }) {
  if (!coverage) return <Alert type="warning" showIcon title="审查完整性待确认" />;
  const complete = coverage.status === "COMPLETE";
  return <Alert type={complete ? "success" : coverage.status === "INVALID" ? "error" : "warning"}
    showIcon title={complete ? "完整审查" : coverage.status === "INVALID" ? "输入待修正" : "部分审查"}
    description={<>
      <p>已扫描 {coverage.rows_scanned} 行 · 已审查 {coverage.rows_audited} 行 ·
        待核对 {coverage.skipped_rows} 行 · 已检查 {coverage.sheets_examined}/{coverage.sheets_total} 个工作表</p>
      {coverage.reasons.length > 0 && <ul>{coverage.reasons.map(reason =>
        <li key={reason}>{coverageReasons[reason] ?? reason}</li>)}</ul>}
      {!coverage.review_ready && <p>请完成输入核对后重新生成完整审查报告。</p>}
    </>} />;
}

function PdfEvidence({ finding, synthetic }: { finding: Finding; synthetic?: boolean }) {
  if (finding.trace_status === "no_counterpart") {
    return <div className="pdf-evidence pdf-missing"><strong>库内无对应</strong><code>no_counterpart</code>
      {finding.trace_reason && <small>{finding.trace_reason}</small>}</div>;
  }
  return <div className="pdf-evidence">
    <div className="pdf-evidence-header">
      {finding.pdf?.pdf_file && <strong className="mono"><FilePdfOutlined /> {finding.pdf.pdf_file}</strong>}
      {finding.pdf?.pdf_page != null && <span className="page-stamp">PDF 第 {finding.pdf.pdf_page} 页</span>}
      {synthetic && finding.pdf?.document_version_id && finding.pdf.pdf_page != null &&
        <a href={`/api/audit/demo-document?version=${encodeURIComponent(finding.pdf.document_version_id)}#page=${finding.pdf.pdf_page}`}
          target="_blank" rel="noopener noreferrer">打开合成 PDF 依据</a>}
    </div>
    {finding.pdf?.occurrence_id && <code>{finding.pdf.occurrence_id}</code>}
    {finding.trace_status !== "complete" && <small>引用不完整</small>}
  </div>;
}

export function CrossDocumentAudit() {
  const request = useDemoPost<AuditReport>("audit/excel-bom");
  const scopes = useResource<{ source_id: string; scopes: CatalogueScope[]; synthetic?: boolean }>("audit/scopes", {});
  const [selectedKey, setSelectedKey] = useState("");
  const options = scopes.data?.scopes ?? [];
  const selected = options.find(option => scopeKey(option) === selectedKey)
    ?? (options.length === 1 ? options[0] : undefined);
  const selectedScope = selected ? {
    document_id: selected.document_id, document_version_id: selected.document_version_id,
    configuration_id: selected.configuration_id,
  } : undefined;
  const canSubmit = Boolean(selectedScope && !request.loading);
  const [file, setFile] = useState<File>();
  const [expanded, setExpanded] = useState<number | null>(null);
  const validFile = file && /\.xlsx$/i.test(file.name);
  const report = request.current ? request.data : undefined;
  return <div className="page p4-demo audit-workbench">
    <Title name="跨文档审表" description="采购料表 / 冻结 BOM 证据库" />
    <section className="surface audit-intake">
      <div className="p4-form">
        {scopes.data?.synthetic && <Alert type="info" title="原创合成工业资料 · 仅用于演示与测试" showIcon />}
        <label htmlFor="audit-scope">审查范围（目录 / 当前版次 / 配置）</label>
        <div className="scope-picker">
          <select id="audit-scope" value={selected ? scopeKey(selected) : ""} disabled={request.loading || scopes.loading}
            onChange={event => setSelectedKey(event.target.value)}>
            <option value="">请选择审查范围</option>
            {options.map(option => <option key={scopeKey(option)} value={scopeKey(option)}>{scopeLabel(option)}</option>)}
          </select>
          <span aria-hidden="true">{selected ? scopeLabel(selected) : "请选择审查范围"}</span>
        </div>
        {scopes.loading && <p role="status">正在读取可用审查范围…</p>}
        {scopes.error && <Alert type="warning" title={scopes.error.message}
          action={<Button size="small" onClick={scopes.retry}>重试范围检查</Button>} />}
        {!scopes.loading && !scopes.error && !selected && <p>请选择有效目录、版次及配置后开始审查。</p>}
      </div>
      <form className="p4-actions" aria-label="上传采购料表" onSubmit={event => {
        event.preventDefault();
        if (!validFile || !canSubmit || !selectedScope) return;
        const body = new FormData();
        body.set("file", file);
        body.set("scope", JSON.stringify(selectedScope));
        setExpanded(null);
        void request.submit(body);
      }}>
        <label htmlFor="audit-workbook"><PaperClipOutlined aria-hidden="true" /> 采购料表（.xlsx）</label>
        <input id="audit-workbook" type="file" accept=".xlsx" disabled={request.loading}
          onChange={event => setFile(event.currentTarget.files?.[0])} />
        <Button htmlType="submit" type="primary" disabled={!validFile || !canSubmit}>上传并审表</Button>
        <Button disabled={!canSubmit} onClick={() => {
          setExpanded(null);
          void request.submit(scopes.data?.synthetic ? { demo: true, scope: selectedScope }
            : { path: demoWorkbook, scope: selectedScope });
        }}>{scopes.data?.synthetic ? `加载演示料表（${selected?.demo_rows ?? 0} 行）` : "加载演示料表（46 行 · 双 Sheet）"}</Button>
      </form>
      {file && !validFile && <Alert type="warning" title="请选择 .xlsx 文件" />}
      {request.loading && <p role="status">正在核对料表与 BOM 证据…</p>}
      {request.error && request.data && <p role="status">当前任务未完成，请重试以生成本次审查报告。</p>}
      {request.error && <Alert type="error" title={request.error} />}
    </section>
    {report && <>
      <CoverageNotice coverage={report.coverage} />
      {report.scope && <p className="meta">报告审查范围：{scopeLabel(report.scope)} · 来源 {report.scope.source_id}</p>}
      {report.scope && selected && scopeKey(report.scope) !== scopeKey(selected) &&
        <Alert type="warning" title="当前选择已变更，上方为此前范围的报告，请重新提交审查。" />}
      <div className="p4-metrics" aria-label="审表汇总">
        {metrics.map(([key, label]) => <dl className="surface" key={key}><dt>{key === "total_rows" && report.coverage?.status !== "COMPLETE" ? "已扫描行数" : label}</dt><dd>{report.summary[key]}</dd></dl>)}
      </div>
      <section className="surface audit-comparison">
        <div className="panel-head">
          <h2>异常明细</h2><span className="mono meta">{report.summary.elapsed_ms} ms</span>
        </div>
        <p className="audit-workbook"><FileExcelOutlined /> <strong>{report.workbook.name}</strong>
          <span>{report.workbook.sheets.map(sheet => sheet.sheet).join(" / ")}</span></p>
        {report.issues.length ? <div className="p4-table-scroll" tabIndex={0} aria-label="异常明细表"><table className="p4-table audit-table">
          <colgroup><col className="finding-column" /><col className="excel-column" /><col /><col className="status-column" /></colgroup>
          <thead><tr><th scope="col">异常</th><th scope="col">Excel 原始行</th><th scope="col">PDF 证据</th><th scope="col">复核状态</th></tr></thead>
          <tbody>{report.issues.map((finding, index) => <tr key={index}
            className={finding.trace_status === "no_counterpart" ? "p4-no-counterpart" : undefined}
            data-expanded={expanded === index || undefined}>
            <td data-field="异常"><strong className="mono">{finding.message}</strong><small className="mono">{finding.code}</small></td>
            <td data-field="原始行"><button type="button" className="excel-locator" aria-expanded={expanded === index} aria-controls={`excel-row-${index}`}
              onClick={() => setExpanded(expanded === index ? null : index)}>
              <span aria-hidden="true">{expanded === index ? "▾" : "▸"}</span> {finding.excel.sheet} · 第 {finding.excel.row} 行
            </button>
              <dl className="p4-raw" id={`excel-row-${index}`} hidden={expanded !== index}>{Object.entries(finding.excel.raw_values).map(([column, value]) =>
                <div key={column}><dt>{column}</dt><dd className="mono">{value == null ? "—" : String(value)}</dd></div>)}</dl>
            </td>
            <td data-field="PDF 证据"><PdfEvidence finding={finding} synthetic={report.scope?.synthetic} /></td>
            <td data-field="状态">{finding.needs_human_review && <Tag color="gold">待人工复核</Tag>}</td>
          </tr>)}</tbody>
        </table></div> : <p>{report.coverage?.status === "COMPLETE" ? "完整审查范围内未发现规则异常。" : "当前审查范围内暂无规则异常，请核对完整性提示。"}</p>}
      </section>
    </>}
  </div>;
}
