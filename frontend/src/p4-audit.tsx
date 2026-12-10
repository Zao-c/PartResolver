import { useState } from "react";
import { Alert, Button, Tag } from "antd";
import { Title } from "./shared";
import { useDemoPost } from "./p4-api";

const demoWorkbook = "backend/evaluation/fixtures/p2_procurement_audit.xlsx";
const metrics = [
  ["total_rows", "总行数"],
  ["issue_count", "异常数"],
  ["trace_complete", "双向溯源完整"],
  ["trace_absent", "无库内依据"],
  ["elapsed_ms", "耗时（ms）"],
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
  summary: Record<(typeof metrics)[number][0], number>;
  issues: Finding[];
}

function PdfEvidence({ finding }: { finding: Finding }) {
  if (finding.trace_status === "no_counterpart") {
    return <><Tag color="default">无库内依据 · no_counterpart</Tag>{finding.trace_reason && <small>{finding.trace_reason}</small>}</>;
  }
  return <>
    {finding.pdf?.pdf_file && <div>{finding.pdf.pdf_file}</div>}
    {finding.pdf?.pdf_page != null && <div>PDF 第 {finding.pdf.pdf_page} 页</div>}
    {finding.pdf?.occurrence_id && <code>{finding.pdf.occurrence_id}</code>}
    {finding.trace_status !== "complete" && <small>引用不完整</small>}
  </>;
}

export function CrossDocumentAudit() {
  const request = useDemoPost<AuditReport>("audit/excel-bom");
  const [file, setFile] = useState<File>();
  const validFile = file && /\.xlsx$/i.test(file.name);
  const report = request.data;
  return <div className="page p4-demo">
    <Title name="跨文档审表" description="将采购料表逐行与冻结 BOM 证据库核对，查看需要人工复核的异常。" />
    <section className="surface">
      <form className="p4-actions" aria-label="上传采购料表" onSubmit={event => {
        event.preventDefault();
        if (!validFile || request.loading) return;
        const body = new FormData();
        body.set("file", file);
        void request.submit(body);
      }}>
        <label htmlFor="audit-workbook">采购料表（.xlsx）</label>
        <input id="audit-workbook" type="file" accept=".xlsx" disabled={request.loading}
          onChange={event => setFile(event.currentTarget.files?.[0])} />
        <Button htmlType="submit" type="primary" disabled={!validFile || request.loading}>上传并审表</Button>
        <Button disabled={request.loading} onClick={() => void request.submit({ path: demoWorkbook })}>加载演示料表（46 行 · 双 Sheet）</Button>
      </form>
      {file && !validFile && <Alert type="warning" title="请选择 .xlsx 文件" />}
      {request.loading && <p role="status">正在核对料表与 BOM 证据…</p>}
      {request.error && <Alert type="error" title={request.error} />}
    </section>
    {report && <>
      <div className="p4-metrics" aria-label="审表汇总">
        {metrics.map(([key, label]) => <dl className="surface" key={key}><dt>{label}</dt><dd>{report.summary[key]}</dd></dl>)}
      </div>
      <section className="surface">
        <h2>异常明细</h2>
        <p className="p4-context">{report.workbook.name} · {report.workbook.sheets.map(sheet => sheet.sheet).join(" / ")}</p>
        {report.issues.length ? <div className="p4-table-scroll" tabIndex={0} aria-label="异常明细表"><table className="p4-table">
          <thead><tr><th scope="col">异常</th><th scope="col">Excel 原始行</th><th scope="col">PDF 证据</th><th scope="col">复核状态</th></tr></thead>
          <tbody>{report.issues.map((finding, index) => <tr key={index} className={finding.trace_status === "no_counterpart" ? "p4-no-counterpart" : undefined}>
            <td><strong>{finding.message}</strong><small>{finding.code}</small></td>
            <td><strong>{finding.excel.sheet} · 第 {finding.excel.row} 行</strong>
              <dl className="p4-raw">{Object.entries(finding.excel.raw_values).map(([column, value]) =>
                <div key={column}><dt>{column}</dt><dd>{value == null ? "—" : String(value)}</dd></div>)}</dl>
            </td>
            <td><PdfEvidence finding={finding} /></td>
            <td>{finding.needs_human_review && <Tag color="gold">待人工复核</Tag>}</td>
          </tr>)}</tbody>
        </table></div> : <p>后端未返回异常。</p>}
      </section>
    </>}
  </div>;
}
