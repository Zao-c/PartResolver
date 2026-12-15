import { useState } from "react";
import { Alert, Button, Tag } from "antd";
import { FileExcelOutlined, FilePdfOutlined, PaperClipOutlined } from "@ant-design/icons";
import { Title } from "./shared";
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
  pdf: { pdf_file?: string | null; pdf_page?: number | null; occurrence_id?: string | null } | null;
}

interface AuditReport {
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

function PdfEvidence({ finding }: { finding: Finding }) {
  if (finding.trace_status === "no_counterpart") {
    return <div className="pdf-evidence pdf-missing"><strong>库内无对应</strong><code>no_counterpart</code>
      {finding.trace_reason && <small>{finding.trace_reason}</small>}</div>;
  }
  return <div className="pdf-evidence">
    <div className="pdf-evidence-header">
      {finding.pdf?.pdf_file && <strong className="mono"><FilePdfOutlined /> {finding.pdf.pdf_file}</strong>}
      {finding.pdf?.pdf_page != null && <span className="page-stamp">PDF 第 {finding.pdf.pdf_page} 页</span>}
    </div>
    {finding.pdf?.occurrence_id && <code>{finding.pdf.occurrence_id}</code>}
    {finding.trace_status !== "complete" && <small>引用不完整</small>}
  </div>;
}

export function CrossDocumentAudit() {
  const request = useDemoPost<AuditReport>("audit/excel-bom");
  const [file, setFile] = useState<File>();
  const [expanded, setExpanded] = useState<number | null>(null);
  const validFile = file && /\.xlsx$/i.test(file.name);
  // Only display a report belonging to the current submission.
  const report = request.resultSeq === request.requestSeq ? request.data : undefined;
  return <div className="page p4-demo audit-workbench">
    <Title name="跨文档审表" description="采购料表 / 冻结 BOM 证据库" />
    <section className="surface audit-intake">
      <form className="p4-actions" aria-label="上传采购料表" onSubmit={event => {
        event.preventDefault();
        if (!validFile || request.loading) return;
        const body = new FormData();
        body.set("file", file);
        setExpanded(null);
        void request.submit(body);
      }}>
        <label htmlFor="audit-workbook"><PaperClipOutlined aria-hidden="true" /> 采购料表（.xlsx）</label>
        <input id="audit-workbook" type="file" accept=".xlsx" disabled={request.loading}
          onChange={event => setFile(event.currentTarget.files?.[0])} />
        <Button htmlType="submit" type="primary" disabled={!validFile || request.loading}>上传并审表</Button>
        <Button disabled={request.loading} onClick={() => {
          setExpanded(null);
          void request.submit({ path: demoWorkbook });
        }}>加载演示料表（46 行 · 双 Sheet）</Button>
      </form>
      {file && !validFile && <Alert type="warning" title="请选择 .xlsx 文件" />}
      {request.loading && <p role="status">正在核对料表与 BOM 证据…</p>}
      {request.error && request.data && request.resultSeq !== request.requestSeq && <p role="status">当前任务未完成，请重试以生成本次审查报告。</p>}
      {request.error && <Alert type="error" title={request.error} />}
    </section>
    {report && <>
      <CoverageNotice coverage={report.coverage} />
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
            <td><strong className="mono">{finding.message}</strong><small className="mono">{finding.code}</small></td>
            <td><button type="button" className="excel-locator" aria-expanded={expanded === index} aria-controls={`excel-row-${index}`}
              onClick={() => setExpanded(expanded === index ? null : index)}>
              <span aria-hidden="true">{expanded === index ? "▾" : "▸"}</span> {finding.excel.sheet} · 第 {finding.excel.row} 行
            </button>
              <dl className="p4-raw" id={`excel-row-${index}`} hidden={expanded !== index}>{Object.entries(finding.excel.raw_values).map(([column, value]) =>
                <div key={column}><dt>{column}</dt><dd className="mono">{value == null ? "—" : String(value)}</dd></div>)}</dl>
            </td>
            <td><PdfEvidence finding={finding} /></td>
            <td>{finding.needs_human_review && <Tag color="gold">待人工复核</Tag>}</td>
          </tr>)}</tbody>
        </table></div> : <p>{report.coverage?.status === "COMPLETE" ? "完整审查范围内未发现规则异常。" : "当前审查范围内暂无规则异常，请核对完整性提示。"}</p>}
      </section>
    </>}
  </div>;
}
