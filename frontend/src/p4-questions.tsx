import { useEffect, useRef, useState } from "react";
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

/*
 * 结果区绑定的「提交时快照」：这份回答到底是哪个问题、在哪种执行模式下拿到的。
 * formText 记录提交那一刻输入框里的草稿原文，用来区分「提交后改稿」与「提交动作自身写回草稿」。
 */
interface ChatSnapshot {
  submittedQuestion: string;
  submittedDryRun: boolean;
  formText: string;
}

interface RagSnapshot {
  submittedQuestion: string;
  formText: string;
}

function ChatOutput({ result }: { result: ChatResult }) {
  const refused = result.status === "refused";
  const sqlCards = <div className="p4-sql sql-comparison">
    <section aria-label="原始 SQL"><h3>原始 SQL</h3><pre>{result.original_sql ?? "服务端未提供"}</pre></section>
    <section aria-label="AST 改写 SQL"><h3>AST 改写 SQL</h3>
      <pre>{result.rewritten_sql?.split(/(\bWHERE\s+"site"\s+IN\s+\([^)]*\)|\bLIMIT\s+\d+)/gi).map((chunk, index) =>
        index % 2 ? <mark key={index} className={/^LIMIT/i.test(chunk) ? "sql-limit" : undefined}>{chunk}</mark> : chunk) ?? "服务端未提供"}</pre>
      {result.rewritten_sql && <div className="sql-legend"><span>站点限域</span><span>LIMIT</span></div>}
    </section>
  </div>;
  const planSection = <section aria-label="执行计划"><h3>执行计划 <code>{result.dry_run ? "dry_plan" : "query_plan"}</code></h3>
    {result.query_plan.length ? <ul className="p4-plan">{result.query_plan.map(node =>
      <li key={node.id}><code className="plan-node-id" title="节点 ID / 父节点 ID">{node.id} / {node.parent}</code>
        <code>{node.detail}</code></li>)}</ul> : <p>服务端未返回计划。</p>}
  </section>;
  const metricsSection = <section aria-label="指标口径"><h3>指标口径 <small>{result.semantics_version}</small></h3>
    {Object.keys(result.metric_definitions).length ? <dl className="p4-definitions">
      {Object.entries(result.metric_definitions).map(([metric, definition]) => <div key={metric}><dt>{metric}</dt><dd>{definition}</dd></div>)}
    </dl> : <p>服务端未返回指标定义。</p>}
  </section>;
  const businessSection = <section aria-label="业务结果">
    <h3>结果表{!refused && !result.dry_run && result.columns.length > 0 &&
      <small className="p4-result-count"> 返回 {result.rows.length} 行 · {result.columns.length} 列</small>}</h3>
    {refused ? <p>已拒绝查询，未返回结果行。</p>
      : result.dry_run ? <p role="status">dry_run 预检完成，未执行数据查询。</p>
      : result.columns.length ? <div className="p4-table-scroll" tabIndex={0} aria-label="问数结果表">
        <table className="p4-table" aria-label="问数结果"><thead><tr>
          {result.columns.map(column => <th key={column} scope="col">{column}</th>)}
        </tr></thead><tbody>{result.rows.map((row, index) => <tr key={index}>
          {result.columns.map(column => <td key={column}>{row[column] ?? "—"}</td>)}
        </tr>)}</tbody></table>{!result.rows.length && <p>查询结果为 0 行。</p>}
      </div> : <p>服务端未返回结果列。</p>}
  </section>;
  const diagnostics = <details className="p4-diagnostics">
    <summary>查看 SQL 与执行计划</summary>
    <div className="p4-diagnostics-body">{sqlCards}<div className="query-diagnostics">{planSection}</div></div>
  </details>;
  return <div aria-label="ChatBI 响应" className="p4-output">
    {refused && <Alert type="warning" title={`已拒绝 · ${result.refusal_code}`}
      description={<>{result.message}{result.repair_hint && <div>
        <strong>repair_hint</strong> {result.repair_hint.suggestion}
        <details><summary>查看完整修复提示</summary><pre>{JSON.stringify(result.repair_hint, null, 2)}</pre></details>
      </div>}</>} />}
    {result.dry_run && !refused
      /* 仅预检没有业务结果，诊断信息才是正文，保持展开前置。 */
      ? <>{<div className="query-diagnostics">{planSection}</div>}{sqlCards}{businessSection}{metricsSection}</>
      /* 正式执行先给业务结果；SQL 与执行计划收进默认折叠的 details，一键可展开。 */
      : <>{businessSection}{metricsSection}{diagnostics}</>}
  </div>;
}

function ChatPanel() {
  const request = useDemoPost<ChatResult, ChatSnapshot>("chatbi/query", true);
  const [question, setQuestion] = useState("");
  const [dryRun, setDryRun] = useState(false);
  const resultRef = useRef<HTMLDivElement>(null);

  // 新结果落地后把结果区滚到视口顶部：正式执行时业务结果因此落在首屏（UX-05）。
  useEffect(() => {
    if (!request.resultSeq) return;
    resultRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [request.resultSeq]);

  function query(text: string, preview: boolean) {
    const body = text.trim();
    if (!body) return;
    const fromExample = question.trim().length === 0;
    // 示例按钮在空输入框上提交：把问题写回草稿，否则结果一出现就会被误判为「已修改未提交」。
    if (fromExample) setQuestion(body);
    setDryRun(preview);
    void request.submit({ question: body, dry_run: preview }, {
      submittedQuestion: body,
      submittedDryRun: preview,
      formText: fromExample ? body : text,
    });
  }

  const snapshot = request.snapshot;
  const draftEdited = Boolean(snapshot && question !== snapshot.formText);
  const modeEdited = Boolean(snapshot && dryRun !== snapshot.submittedDryRun);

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
    {request.data && snapshot && <div className="p4-result-region" ref={resultRef} data-request-seq={request.resultSeq}>
      <div className="p4-result-head">
        <p className="p4-result-origin">回答对应问题：<strong>{snapshot.submittedQuestion}</strong>
          <span className="p4-mode-chip">{snapshot.submittedDryRun ? "仅预检" : "正式执行"}</span></p>
        {(draftEdited || modeEdited) && <p className="p4-stale-bar" role="status">
          当前输入或模式已修改（尚未提交），下方为上一条查询结果
          {modeEdited && !draftEdited && <span className="p4-stale-hint">（本次仅切换了执行模式）</span>}
        </p>}
      </div>
      <ChatOutput result={request.data} />
    </div>}
  </section>;
}

function RagPanel() {
  const request = useDemoPost<RagResult, RagSnapshot>("rag/ask", true);
  const [question, setQuestion] = useState("");
  const resultRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!request.resultSeq) return;
    resultRef.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [request.resultSeq]);

  function ask(text: string) {
    const body = text.trim();
    if (!body) return;
    const fromExample = question.trim().length === 0;
    if (fromExample) setQuestion(body);
    void request.submit({ question: body }, { submittedQuestion: body, formText: fromExample ? body : text });
  }

  const snapshot = request.snapshot;
  const draftEdited = Boolean(snapshot && question !== snapshot.formText);
  // 引用只认「作答」状态：拒答/依据不足一律渲染 0 条，不残留上一条的引用。
  const citations = request.data && request.data.status === "answered" ? request.data.citations.filter(Boolean) : [];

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
    {request.data && snapshot && <div className="p4-result-region" ref={resultRef} data-request-seq={request.resultSeq}>
      <div className="p4-result-head">
        <p className="p4-result-origin">回答对应问题：<strong>{snapshot.submittedQuestion}</strong>
          <span className="p4-mode-chip">{request.data.status === "answered" ? "作答" : "依据不足"}</span></p>
        {draftEdited && <p className="p4-stale-bar" role="status">当前输入已修改（尚未提交），下方为上一条选型答复</p>}
      </div>
      <div aria-label="选型响应" className="p4-output">
        <Alert type={request.data.status === "answered" ? "success" : "warning"}
          title={request.data.status === "answered" ? "选型答复" : "依据不足"} description={<div className="p4-answer">{request.data.answer}</div>} />
        {citations.length > 0 && <section aria-label="原文引用">
          <h3>原文引用</h3>
          <div className="p4-citations">{citations.map((citation, index) => <article key={index}>
            <div className="citation-head"><strong>{citation.doc_name}</strong>
              <small className="page-stamp">{citation.page != null ? `PDF 第 ${citation.page} 页`
                : citation.row != null ? `${citation.sheet ?? ""} · 第 ${citation.row} 行` : "来源位置未返回"}</small></div>
            <blockquote><mark>{citation.exact_quote}</mark></blockquote>
          </article>)}</div>
        </section>}
        {citations.length === 0 && <p className="meta">本次答复未引用原文（0 条引用）。</p>}
      </div>
    </div>}
  </section>;
}

export function ControlledQuestions() {
  return <div className="page p4-demo questions-workbench">
    <Title name="受控问数与选型" description="SQL 审计 / 选型证据" />
    <div className="questions-layout"><ChatPanel /><RagPanel /></div>
  </div>;
}
