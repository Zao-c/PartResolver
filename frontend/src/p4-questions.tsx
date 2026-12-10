import { useState } from "react";
import { Alert, Button, Checkbox, Input } from "antd";
import { Title } from "./shared";
import { useDemoPost } from "./p4-api";

const chatExamples = [
  { label: "装配用量聚合", question: "按装配统计装机总量 Top 2" },
  { label: "BOM 关联库存", question: "列出装配、料号和用量，筛选版次为R2且可用库存低于3" },
  { label: "越权拦截", question: "按装配统计高频更换备件 Top 5" },
  { label: "预检执行计划", question: "列出装配、料号和用量，筛选版次为R2且可用库存低于3", dryRun: true },
];
const ragExamples = [
  { label: "合规型号", question: "清单里哪个型号完全合规？" },
  { label: "不合规原因", question: "型号 B 为什么不符合采购要求？" },
  { label: "无依据拒答", question: "质保期是否满 5 年？" },
];

interface ChatResult {
  status: "ok" | "refused";
  dry_run: boolean;
  original_sql: string | null;
  rewritten_sql: string | null;
  query_plan: { id: number; parent: number; detail: string }[];
  columns: string[];
  rows: Record<string, string | number | null>[];
  metric_definitions: Record<string, string>;
  semantics_version: string;
  refusal_code?: string;
  message?: string;
  repair_hint?: { suggestion?: string; [key: string]: unknown };
}

interface Citation {
  doc_name: string;
  page?: number;
  sheet?: string;
  row?: number;
  exact_quote: string;
}

interface RagResult {
  status: "answered" | "insufficient_evidence";
  answer: string;
  citations: Citation[];
}

function ChatOutput({ result }: { result: ChatResult }) {
  return <div aria-label="ChatBI 响应" className="p4-output">
    {result.status === "refused" && <Alert type="warning" title={`已拒绝 · ${result.refusal_code}`}
      description={<>{result.message}{result.repair_hint && <div>
        <strong>repair_hint</strong> {result.repair_hint.suggestion}
        <details><summary>查看完整修复提示</summary><pre>{JSON.stringify(result.repair_hint, null, 2)}</pre></details>
      </div>}</>} />}
    <div className="p4-sql sql-comparison">
      <section aria-label="原始 SQL"><h3>原始 SQL</h3><pre>{result.original_sql ?? "服务端未提供"}</pre></section>
      <section aria-label="AST 改写 SQL"><h3>AST 改写 SQL</h3>
        <pre>{result.rewritten_sql?.split(/(\bWHERE\s+"site"\s+IN\s+\([^)]*\)|\bLIMIT\s+\d+)/gi).map((chunk, index) =>
          index % 2 ? <mark key={index} className={/^LIMIT/i.test(chunk) ? "sql-limit" : undefined}>{chunk}</mark> : chunk) ?? "服务端未提供"}</pre>
        {result.rewritten_sql && <div className="sql-legend"><span>站点限域</span><span>LIMIT</span></div>}
      </section>
    </div>
    <div className="query-diagnostics">
      <section aria-label="执行计划"><h3>执行计划 <code>{result.dry_run ? "dry_plan" : "query_plan"}</code></h3>
        {result.query_plan.length ? <ul className="p4-plan">{result.query_plan.map(node =>
          <li key={node.id}><code className="plan-node-id" title="节点 ID / 父节点 ID">{node.id} / {node.parent}</code>
            <code>{node.detail}</code></li>)}</ul> : <p>服务端未返回计划。</p>}
      </section>
      <section><h3>指标口径 <small>{result.semantics_version}</small></h3>
        {Object.keys(result.metric_definitions).length ? <dl className="p4-definitions">
          {Object.entries(result.metric_definitions).map(([metric, definition]) => <div key={metric}><dt>{metric}</dt><dd>{definition}</dd></div>)}
        </dl> : <p>服务端未返回指标定义。</p>}
      </section>
    </div>
    <section>
      <h3>结果表</h3>
      {result.status === "refused" ? <p>已拒绝查询，未返回结果行。</p>
        : result.dry_run ? <p role="status">dry_run 预检完成，未执行数据查询。</p>
        : result.columns.length ? <div className="p4-table-scroll" tabIndex={0} aria-label="问数结果表">
          <table className="p4-table" aria-label="问数结果"><thead><tr>
            {result.columns.map(column => <th key={column} scope="col">{column}</th>)}
          </tr></thead><tbody>{result.rows.map((row, index) => <tr key={index}>
            {result.columns.map(column => <td key={column}>{row[column] ?? "—"}</td>)}
          </tr>)}</tbody></table>{!result.rows.length && <p>查询结果为 0 行。</p>}
        </div> : <p>服务端未返回结果列。</p>}
    </section>
  </div>;
}

function ChatPanel() {
  const request = useDemoPost<ChatResult>("chatbi/query", true);
  const [question, setQuestion] = useState("");
  const [dryRun, setDryRun] = useState(false);

  function query(text: string, preview: boolean) {
    setQuestion(text);
    setDryRun(preview);
    void request.submit({ question: text.trim(), dry_run: preview });
  }

  return <section className="surface chatbi-panel">
    <div className="panel-head"><h2>受控 ChatBI</h2><span className="meta">站点范围由服务端角色决定</span></div>
    <div className="p4-actions" aria-label="问数示例">
      {chatExamples.map(example => <Button key={example.label} disabled={request.loading}
        onClick={() => query(example.question, Boolean(example.dryRun))}>{example.label}</Button>)}
    </div>
    <form className="p4-form" onSubmit={event => {
      event.preventDefault();
      if (question.trim() && !request.loading) query(question, dryRun);
    }}>
      <label htmlFor="chatbi-question">问数问题</label>
      <Input.TextArea id="chatbi-question" value={question} maxLength={2000} rows={2}
        onChange={event => setQuestion(event.target.value)} />
      <div className="p4-actions">
        <Button type="primary" htmlType="submit" disabled={!question.trim() || request.loading}>提交问数</Button>
        <Checkbox checked={dryRun} onChange={event => setDryRun(event.target.checked)}>仅预检（dry_run）</Checkbox>
      </div>
    </form>
    {request.loading && <p role="status">正在处理问数…</p>}
    {request.error && <Alert type="error" title={request.error} />}
    {request.data && <ChatOutput result={request.data} />}
  </section>;
}

function RagPanel() {
  const request = useDemoPost<RagResult>("rag/ask", true);
  const [question, setQuestion] = useState("");
  function ask(text: string) {
    setQuestion(text);
    void request.submit({ question: text.trim() });
  }
  return <section className="surface selection-panel">
    <div className="panel-head"><h2>选型追问</h2></div>
    <div className="p4-actions" aria-label="选型示例">
      {ragExamples.map(example => <Button key={example.label} disabled={request.loading}
        onClick={() => ask(example.question)}>{example.label}</Button>)}
    </div>
    <form className="p4-form" onSubmit={event => {
      event.preventDefault();
      if (question.trim() && !request.loading) ask(question);
    }}>
      <label htmlFor="selection-question">选型问题</label>
      <Input.TextArea id="selection-question" value={question} maxLength={2000} rows={2}
        onChange={event => setQuestion(event.target.value)} />
      <Button type="primary" htmlType="submit" disabled={!question.trim() || request.loading}>提交追问</Button>
    </form>
    {request.loading && <p role="status">正在查找选型依据…</p>}
    {request.error && <Alert type="error" title={request.error} />}
    {request.data && <div aria-label="选型响应" className="p4-output">
      <Alert type={request.data.status === "answered" ? "success" : "warning"}
        title={request.data.status === "answered" ? "选型答复" : "依据不足"} description={<div className="p4-answer">{request.data.answer}</div>} />
      {request.data.citations.length > 0 && <section aria-label="原文引用">
        <h3>原文引用</h3>
        <div className="p4-citations">{request.data.citations.map((citation, index) => <article key={index}>
          <div className="citation-head"><strong>{citation.doc_name}</strong>
            <small className="page-stamp">{citation.page != null ? `PDF 第 ${citation.page} 页`
              : citation.row != null ? `${citation.sheet ?? ""} · 第 ${citation.row} 行` : "来源位置未返回"}</small></div>
          <blockquote><mark>{citation.exact_quote}</mark></blockquote>
        </article>)}</div>
      </section>}
    </div>}
  </section>;
}

export function ControlledQuestions() {
  return <div className="page p4-demo questions-workbench">
    <Title name="受控问数与选型" description="SQL 审计 / 选型证据" />
    <div className="questions-layout"><ChatPanel /><RagPanel /></div>
  </div>;
}
