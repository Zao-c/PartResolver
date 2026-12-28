import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Alert, Button, Empty, Select, Spin } from "antd";
import { Bubble, Conversations, Sender } from "@ant-design/x";
import { FileTextOutlined, PlusOutlined, RightOutlined, SearchOutlined } from "@ant-design/icons";
import "./lookup.css";
import {conversationKey, readSessions} from "./conversation-store";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, drawingUrl, citesRow, useResource, type Catalogue, type Choice, type Row, type Scope, type Search } from "./api";
import { LoadState, ReadinessNotice, Title, usePrincipal, useReadiness } from "./shared";

type Turn = { id: string; text: string; scope: Scope; quantity?: number; answer?: Search; chosen?: Row; error?: string };
type Conversation = { id: string; title: string; turns: Turn[] };
const options = [{ value: "issue-B", label: "Issue B" }, { value: "2003", label: "2003" }];
const starters = ["帮我查一下料号 359241-0228，在哪些位置使用？", "进料机构更换垫圈 495765-0000 位号 100"];

function summary(turn: Turn) {
  if (turn.error) return turn.error;
  if (turn.chosen) return "已核对该物料的版次和原页证据。";
  if (!turn.answer) return "正在查询备件…";
  if (turn.answer.status === "clarify") return turn.answer.position_options?.length
    ? "这个料号对应多个装配位号。请选择实际位置。" : (turn.answer.clarification?.ask || "请补充料号、配置或位号。");
  if (turn.answer.candidates?.length) return "查询到有证据的备件。请选择要核对的记录。";
  return "当前配置与版次内没有可确认的备件。";
}
// The scope fingerprint. Typed text resolves against EXACTLY the same key the
// click path records on a turn, so a selection can never leak across a change of
// person, asset, configuration or edition.
function scopeOf(scope: Scope) {
  return [scope.principal, scope.version, scope.configuration, scope.asset_id || ""].join("/");
}
function positionToken(value: string) {
  return value.trim().toLowerCase().normalize("NFKC");
}
// "申请 1 件" carries two facts the click path needs: that an application was
// asked for, and how many. Reading the number here keeps the quantity the user
// already typed instead of making them retype it on the confirm page.
const applicationIntent = /(申请|申领|领用|补料|报缺|要\s*备件)/;
// Read the FULL numeric token (including decimals/negatives) so "1.5 件" is
// never silently truncated into "1". Whole-piece requests must be positive
// integers; anything else is refused with a prompt to correct it.
const quantityPattern = /(?:申请|申领|领用|补料|报缺)\s*(-?\d+(?:\.\d+)?)|(-?\d+(?:\.\d+)?)\s*(?:个|件|只|套|pcs|pc)/i;
function parseRequestedQuantity(text: string): { quantity?: number; invalid?: string } {
  if (!applicationIntent.test(text)) return {};
  const match = quantityPattern.exec(text);
  if (!match) return {};
  const raw = (match[1] || match[2] || "").trim();
  if (!/^[1-9]\d{0,5}$/.test(raw)) return { invalid: raw };
  return { quantity: Number(raw) };
}
export function Assistant() {
  const principal = usePrincipal();
  const storage = conversationKey(principal);
  const { sessionId } = useParams();
  const navigate = useNavigate();
  const [sessions, setSessions] = useState(() => readSessions<Conversation>(storage));
  const active = sessions.find(session => session.id === sessionId);
  const messages = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const feed = messages.current;
    if (feed) feed.scrollTop = feed.scrollHeight;
  }, [active?.turns]);
  const { state } = useLocation();
  const [input, setInput] = useState((): string => !sessionId && state?.principal === principal && typeof state.draft === "string" ? state.draft : "");
  const [version, setVersion] = useState("issue-B");
  const [configuration, setConfiguration] = useState("630451-0200");
  const [asset, setAsset] = useState("");
  const [busy, setBusy] = useState(false);
  // Text refused because the directory was missing. Keeping it is what makes the
  // draft survive, so a recovered directory can send it with one click.
  const [held, setHeld] = useState("");
  const controller = useRef<AbortController | null>(null);
  const requestSession = useRef<string | undefined>(undefined);
  const catalog = useResource<Catalogue>("product/catalogue", { version, principal });
  const assets = useResource<{ assets: { asset_id: string }[] }>("assets", { principal });
  const readiness = useReadiness();
  useLayoutEffect(() => {
    // The first query creates its own session; other route changes cancel work.
    if (requestSession.current !== sessionId) {
      controller.current?.abort();
      setBusy(false);
      setInput("");
      setHeld("");
    }
  }, [sessionId]);
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => { sessionStorage.setItem(storage, JSON.stringify(sessions)); }, [sessions, storage]);
  const scope = { version, configuration, principal, ...(asset ? { asset_id: asset } : {}) };
  // Neither signal is authoritative alone: /api/ready says the process is ready,
  // the catalogue says THIS scope actually resolved. A failed catalogue read is
  // the "directory missing" case, so it disables the composer even when readiness
  // answers 200.
  const ready = readiness.readiness?.ok === true && !readiness.loading;
  const catalogueOk = Boolean(catalog.data?.configurations.includes(configuration));
  const catalogueMissing = Boolean(catalog.error) || (ready && !catalogueOk && !catalog.loading);
  const disabledSend = !ready || !catalogueOk;
  const canSearch = !disabledSend && !busy;
  // The draft must become a stated fact, not an accident of the component tree: a
  // read-only composer can still be remounted, so the text is ALSO mirrored into
  // `held`. The field itself keeps showing the same value, which is what makes
  // "草稿保留" observable while recovery offers a one-click send.
  useEffect(() => {
    if (!disabledSend || !input.trim() || (readiness.loading && !catalog.error) || catalog.loading) return;
    setHeld(input.trim());
  }, [disabledSend, input, readiness.loading, catalog.loading, catalog.error]);
  const activeScope = scopeOf(scope);
  const lastAnswer = [...(active?.turns || [])].reverse().find(turn => turn.answer && scopeOf(turn.scope) === activeScope);
  const candidates = lastAnswer?.answer?.candidates || [];
  const choices = lastAnswer?.answer?.position_options || [];
  function cancelPending() {
    controller.current?.abort();
    setBusy(false);
  }
  function changeSession(id?: string) {
    cancelPending(); setInput(""); setHeld("");
    navigate(id ? "/assistant/" + id : "/assistant");
  }
  function write(id: string, turn: Turn) {
    setSessions(list => list.map(session => session.id !== id ? session : {
      ...session, turns: session.turns.map(item => item.id === turn.id ? turn : item),
    }));
  }
  // One selection routine for both paths: resolve the full row identity
  // (assembly + position + part no + occurrence), verify the citation against the
  // current edition, and only then hand back the row. It writes no request.
  async function resolve(turn: Turn, choice: Choice, candidate?: Row) {
    if (!active || busy) return undefined;
    const run = new AbortController();
    controller.current?.abort(); controller.current = run; requestSession.current = active.id; setBusy(true);
    try {
      const row = candidate || await api<Row>("row", { ...turn.scope, assembly: choice.assembly_number, position: choice.bom_position }, run.signal);
      const citation = await api<Row>("evidence", { ...turn.scope, occurrence: row.occurrence_id }, run.signal);
      if (run.signal.aborted) return undefined;
      if (!citesRow(citation, row)) {
        throw new Error("当前版次与物料证据不一致，请重新查询。");
      }
      const chosen = { ...row, ...citation };
      write(active.id, { ...turn, chosen, error: undefined });
      return chosen;
    } catch (error) {
      if (!run.signal.aborted) write(active.id, { ...turn, error: (error as Error).message });
      return undefined;
    } finally { if (!run.signal.aborted) setBusy(false); }
  }
  // Typed position -> the very same selection the button performs. The tokens are
  // matched against the CURRENT scope candidates only.
  function matchCandidate(text: string) {
    const token = positionToken(text);
    if (!token) return undefined;
    const parts = token.split(/[\s,，、]+/).filter(Boolean);
    const hits = candidates.filter(row => parts.includes(positionToken(row.bom_position)));
    if (hits.length === 1) return { turn: lastAnswer!, choice: hits[0] as Choice, candidate: hits[0] };
    const picks = choices.filter(choice => parts.includes(positionToken(choice.bom_position)));
    if (picks.length === 1) return { turn: lastAnswer!, choice: picks[0], candidate: undefined as Row | undefined };
    return undefined;
  }
  // Prefill the confirm page with the resolved identity plus the parsed quantity.
  // It jumps to the page; the confirmation button there stays the only writer.
  function confirmUrl(row: Row, turn: Turn, sheet = "drawing") {
    const url = drawingUrl(row, turn.scope, active?.id, sheet);
    if (!turn.quantity) return url;
    return url + "&draft=" + encodeURIComponent(String(turn.quantity));
  }
  function openConfirm(row: Row, turn: Turn) {
    navigate(confirmUrl(row, turn));
  }
  // Only consume an explicit home search once. Never send an edited or recovered draft.
  const pendingSearch = useRef(Boolean(state?.search && input && !sessionId));
  useEffect(() => {
    if (!pendingSearch.current) return;
    if (input !== state?.draft || configuration !== "630451-0200" || version !== "issue-B" || asset || held || catalog.error || catalogueMissing || readiness.readiness?.ok === false) {
      pendingSearch.current = false;
    } else if (canSearch) {
      pendingSearch.current = false;
      void ask(input, true);
    }
  }, [input, canSearch, version, configuration, asset, held, catalog.error, catalogueMissing, readiness.readiness, state]);
  async function ask(text: string, replace = false) {
    if (!text.trim() || busy) return;
    // A missing directory used to make this a silent return: the composer looked
    // usable, Enter did nothing, and the typed text vanished. Hold the draft and
    // let the notice say why.
    if (!canSearch) { setHeld(text.trim()); setInput(""); return; }
    const id = active?.id || crypto.randomUUID();
    const contextual = [...(active?.turns || [])].reverse().find(item => item.chosen && scopeOf(item.scope) === activeScope);
    const follow = contextual && /^(再)?(看|打开|查看|这件的?)(图纸|BOM|来源|依据)[？?。]?$/i.test(text.trim());
    const parsedQty = parseRequestedQuantity(text);
    const picked = !follow && active ? matchCandidate(text.trim()) : undefined;
    const applyContextual = Boolean(!follow && !picked && contextual && applicationIntent.test(text) && /(这个|这件|它|该备件|刚才)/.test(text));
    const turn: Turn = {
      id: crypto.randomUUID(),
      text: text.trim(),
      scope,
      quantity: parsedQty.quantity ?? picked?.turn.quantity,
      ...(follow || applyContextual ? { chosen: contextual?.chosen } : {}),
      ...(parsedQty.invalid ? { error: "申请数量不合法（" + parsedQty.invalid + "）：整件备件请输入 1 至 999999 的正整数，不会自动取整。" } : {}),
    };
    setInput(""); setHeld("");
    setSessions(list => active ? list.map(item => item.id === id ? { ...item, turns: [...item.turns, turn] } : item)
      : [{ id, title: text.trim().slice(0, 26), turns: [turn] }, ...list]);
    if (!active) navigate("/assistant/" + id, {replace});
    if (follow || parsedQty.invalid) return;
    if (picked) {
      // Typed position: run the same selection the button runs, then prefill.
      const chosen = await resolve(turn, picked.choice, picked.candidate);
      if (chosen) openConfirm(chosen, turn);
      return;
    }
    if (applyContextual && contextual?.chosen) {
      openConfirm(contextual.chosen, turn);
      return;
    }
    const run = new AbortController();
    controller.current?.abort(); controller.current = run; requestSession.current = id;
    setBusy(true);
    try {
      const answer = await api<Search>("search", { ...scope, text: turn.text }, run.signal);
      if (!run.signal.aborted) write(id, { ...turn, answer });
    } catch (error) {
      if (!run.signal.aborted) write(id, { ...turn, error: (error as Error).message });
    } finally { if (!run.signal.aborted) setBusy(false); }
  }
  async function select(turn: Turn, choice: Choice, candidate?: Row) {
    const chosen = await resolve(turn, choice, candidate);
    if (chosen) openConfirm(chosen, turn);
  }
  const notice = disabledSend
    ? <ReadinessNotice readiness={readiness.readiness}
        reasons={catalog.error ? ["备件目录读取失败：" + catalog.error.message]
          : catalogueMissing ? ["当前版次与配置没有可用的备件目录，请切换版次或配置后重试"] : undefined}
        onRetry={() => { readiness.retry(); catalog.retry(); }}
        note={held ? "已保留草稿：「" + held.slice(0, 26) + "」，恢复后可由“发送草稿”一键发出。" : undefined} />
    : null;
  return <div className="page assistant-page"><Title name="查件助手" />
    <div className="chat-layout surface">
      <aside className="chat-history">
        <Button icon={<PlusOutlined />} block onClick={() => changeSession()}>新建会话</Button>
        {!!sessions.length && <Select className="compact-history" aria-label="切换会话" placeholder="历史会话"
          value={active?.id} onChange={changeSession}
          options={sessions.map(item => ({value:item.id,label:item.title}))} />}
        {sessions.length>0 && <h2>会话</h2>}
        <Conversations items={sessions.map(item => ({ key: item.id, label: <span className="mono">{item.title}</span> }))}
          activeKey={sessionId} onActiveChange={changeSession} />
      </aside>
      <section className="chat-main">
        <div className="chat-scope">
          <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="手册版次" value={version} options={options} onChange={value => { cancelPending(); setVersion(value); }} />
          <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="设备配置" value={configuration} onChange={value => { cancelPending(); setConfiguration(value); }}
            options={(catalog.data?.configurations || []).map(value => ({ value, label: "配置 " + value }))} />
          <Select aria-label="设备资产" value={asset} onChange={value => { cancelPending(); setAsset(value); }} options={[
            { value: "", label: "不限资产" }, ...(assets.data?.assets || []).map(item => ({ value: item.asset_id, label: item.asset_id })),
          ]} />
        </div>
        <LoadState {...catalog} />
        {notice}
        <div className="messages" ref={messages} aria-live="polite">
          {!active?.turns.length && <div className="chat-intro"><SearchOutlined className="lookup-symbol"/><h2>按料号或故障描述查找</h2>
            <p>请先核对上方版次和配置。也可以直接试查以下示例。</p>
            {starters.map(text => <Button className="mono" key={text} disabled={!canSearch} onClick={() => ask(text)}>{text}</Button>)}
            {disabledSend && <p className="meta">备件目录未就绪，示例按钮已停用；已输入的文本会原样保留。</p>}
          </div>}
          {active?.turns.map(turn => <div className="turn" key={turn.id}>
            <Bubble className="mono" placement="end" content={turn.text} />
            <div className="answer">
              <Bubble content={summary(turn)} />
              <div className="answer-body">
                <span className="meta mono">{turn.scope.version} · {turn.scope.configuration}{turn.scope.asset_id && " · " + turn.scope.asset_id}</span>
                {!turn.answer && !turn.error && !turn.chosen && !busy && <Alert type="info" title="查询已中断，请重新发送。" />}
                {turn.answer?.tool_calls?.length ? <details className="tools"><summary>工具调用状态</summary>
                  {turn.answer.tool_calls.map((tool, i) => <div key={i}>{tool.tool === "search_candidates" ? "检索备件候选" : tool.tool} · {tool.ok ? "完成" : "失败"}</div>)}
                </details> : null}
                {turn.answer?.position_options?.map(choice => <button className="lookup-choice" key={choice.assembly_number + choice.bom_position}
                  aria-label={choice.bom_position+" · 装配 "+choice.assembly_number}
                  disabled={busy || disabledSend} onClick={() => select(turn, choice)}>
                  <strong>{choice.bom_position}</strong><span>装配 {choice.assembly_number}</span><RightOutlined aria-hidden/></button>)}
                {turn.answer?.candidates?.map(row => <button className="lookup-choice" key={row.occurrence_id} disabled={busy || disabledSend}
                  aria-label={row.part_number+" · 位号 "+row.bom_position}
                  onClick={() => select(turn, row, row)}><strong>{row.part_number}</strong>
                  <span>位号 {row.bom_position}<small>装配 {row.assembly_number} · BOM 第 {row.pdf_page} 页</small></span><RightOutlined aria-hidden/></button>)}
                {turn.chosen && <div className="citation">
                  <FileTextOutlined /><div><strong className="mono">{turn.chosen.part_number} · {turn.chosen.bom_position}</strong>
                    <div><Link to={confirmUrl(turn.chosen, turn)}>打开装配图</Link><Link className="mono" to={confirmUrl(turn.chosen, turn, "bom")}>BOM 第 {turn.chosen.pdf_page} 页</Link></div>
                  </div>
                </div>}
              </div>
            </div>
          </div>)}
          {busy && <div className="chat-busy"><Spin size="small" /> 正在读取服务结果</div>}
          {sessionId && !active && <Empty description="此标签页未保存该会话" />}
        </div>
        {held && !disabledSend && <Alert type="warning" showIcon
          title={"备件目录已恢复，草稿仍保留：「" + held.slice(0, 26) + "」"}
          action={<Button size="small" onClick={() => ask(held)}>发送草稿</Button>} />}
        <div className="composer">{/* A disabled Sender is still controlled: the value stays
           rendered, so a draft typed before the outage remains visible while sending is refused. */}
        <Sender value={input} onChange={value=>{setInput(value); if(!disabledSend) setHeld("");}} disabled={disabledSend}
          onSubmit={(message) => ask(typeof message === "string" && message ? message : input)}
          placeholder={disabledSend ? "备件目录未就绪：已输入内容会保留，恢复后可发送" : "输入料号、位号或维修描述"} loading={busy} onCancel={cancelPending} /></div>
      </section>
    </div>
  </div>;
}
