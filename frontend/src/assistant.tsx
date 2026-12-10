import { useEffect, useRef, useState } from "react";
import { Alert, Button, Empty, Select, Spin } from "antd";
import { Bubble, Conversations, Sender } from "@ant-design/x";
import { FileTextOutlined, PlusOutlined } from "@ant-design/icons";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, drawingUrl, isCitable, useResource, type Catalogue, type Choice, type Row, type Scope, type Search } from "./api";
import { LoadState, Title, usePrincipal } from "./shared";

type Turn = { id: string; text: string; scope: Scope; answer?: Search; chosen?: Row; error?: string };
type Conversation = { id: string; title: string; turns: Turn[] };
const options = [{ value: "issue-B", label: "Issue B" }, { value: "2003", label: "2003" }];
const starters = ["帮我查一下料号 359241-0228，在哪些位置使用？", "进料机构更换垫圈 495765-0000 位号 100"];
function saved(key: string): Conversation[] {
  try { return JSON.parse(sessionStorage.getItem(key) || "[]"); } catch { return []; }
}
function summary(turn: Turn) {
  if (turn.error) return turn.error;
  if (turn.chosen) return "已核对该物料的版次和原页证据。";
  if (!turn.answer) return "正在查询备件…";
  if (turn.answer.status === "clarify") return turn.answer.position_options?.length
    ? "这个料号对应多个装配位号。请选择实际位置。" : (turn.answer.clarification?.ask || "请补充料号、配置或位号。");
  if (turn.answer.candidates?.length) return "查询到有证据的备件。请选择要核对的记录。";
  return "当前配置与版次内没有可确认的备件。";
}
export function Assistant() {
  const principal = usePrincipal();
  const storage = "pr-conversations:" + principal;
  const { sessionId } = useParams();
  const navigate = useNavigate();
  const [sessions, setSessions] = useState(() => saved(storage));
  const active = sessions.find(session => session.id === sessionId);
  const [input, setInput] = useState("");
  const [version, setVersion] = useState("issue-B");
  const [configuration, setConfiguration] = useState("630451-0200");
  const [asset, setAsset] = useState("");
  const [busy, setBusy] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const catalog = useResource<Catalogue>("product/catalogue", { version, principal });
  const assets = useResource<{ assets: { asset_id: string }[] }>("assets", { principal });
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => { sessionStorage.setItem(storage, JSON.stringify(sessions)); }, [sessions, storage]);
  const scope = { version, configuration, principal, ...(asset ? { asset_id: asset } : {}) };
  function changeSession(id?: string) {
    controller.current?.abort(); setBusy(false); setInput("");
    navigate(id ? "/assistant/" + id : "/assistant");
  }
  function write(id: string, turn: Turn) {
    setSessions(list => list.map(session => session.id !== id ? session : {
      ...session, turns: session.turns.map(item => item.id === turn.id ? turn : item),
    }));
  }
  async function ask(text: string) {
    if (!text.trim() || busy || !catalog.data?.configurations.includes(configuration)) return;
    const id = active?.id || crypto.randomUUID();
    const contextual = [...(active?.turns || [])].reverse().find(item => item.chosen
      && item.scope.version === version && item.scope.configuration === configuration && item.scope.asset_id === scope.asset_id);
    const follow = contextual && /^(再)?(看|打开|查看|这件的?)(图纸|BOM|来源|依据)[？?。]?$/i.test(text.trim());
    const turn: Turn = { id: crypto.randomUUID(), text: text.trim(), scope, ...(follow ? { chosen: contextual.chosen } : {}) };
    const run = new AbortController();
    controller.current?.abort(); controller.current = run;
    setInput(""); setBusy(!follow);
    setSessions(list => active ? list.map(item => item.id === id ? { ...item, turns: [...item.turns, turn] } : item)
      : [{ id, title: text.trim().slice(0, 26), turns: [turn] }, ...list]);
    if (!active) navigate("/assistant/" + id);
    if (follow) return;
    try {
      const answer = await api<Search>("search", { ...scope, text: turn.text }, run.signal);
      if (!run.signal.aborted) write(id, { ...turn, answer });
    } catch (error) {
      if (!run.signal.aborted) write(id, { ...turn, error: (error as Error).message });
    } finally { if (!run.signal.aborted) setBusy(false); }
  }
  async function select(turn: Turn, choice: Choice, candidate?: Row) {
    if (!active || busy) return;
    const run = new AbortController();
    controller.current?.abort(); controller.current = run; setBusy(true);
    try {
      const row = candidate || await api<Row>("row", { ...turn.scope, assembly: choice.assembly_number, position: choice.bom_position }, run.signal);
      const citation = await api<Row>("evidence", { ...turn.scope, occurrence: row.occurrence_id }, run.signal);
      if (!isCitable(citation) || citation.evidence_id !== row.evidence_id || citation.document_version_id !== row.document_version_id) {
        throw new Error("当前版次与物料证据不一致，请重新查询。");
      }
      if (!run.signal.aborted) write(active.id, { ...turn, chosen: { ...row, ...citation }, error: undefined });
    } catch (error) {
      if (!run.signal.aborted) write(active.id, { ...turn, error: (error as Error).message });
    } finally { if (!run.signal.aborted) setBusy(false); }
  }
  return <div className="page assistant-page"><Title name="AI 助手" description="查找备件、澄清位号并回到原厂资料。" />
    <div className="chat-layout surface">
      <aside className="chat-history">
        <Button icon={<PlusOutlined />} block onClick={() => changeSession()}>新建会话</Button>
        <h2>会话</h2>
        <Conversations items={sessions.map(item => ({ key: item.id, label: <span className="mono">{item.title}</span> }))}
          activeKey={sessionId} onActiveChange={changeSession} />
      </aside>
      <section className="chat-main">
        <div className="chat-scope">
          <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="手册版次" value={version} options={options} onChange={setVersion} />
          <Select className="mono" classNames={{ popup: { root: "mono" } }} aria-label="设备配置" value={configuration} onChange={setConfiguration}
            options={(catalog.data?.configurations || []).map(value => ({ value, label: "配置 " + value }))} />
          <Select aria-label="设备资产" value={asset} onChange={setAsset} options={[
            { value: "", label: "不限资产" }, ...(assets.data?.assets || []).map(item => ({ value: item.asset_id, label: item.asset_id })),
          ]} />
        </div>
        <LoadState {...catalog} />
        <div className="messages" aria-live="polite">
          {!active?.turns.length && <div className="chat-intro"><h2>今天要查哪件备件？</h2>
            <p>输入料号或维修描述。遇到多个位号时，助手会先请你选定位置。</p>
            {starters.map(text => <Button className="mono" key={text} onClick={() => ask(text)}>{text}</Button>)}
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
                {turn.answer?.position_options?.map(choice => <Button className="mono" key={choice.assembly_number + choice.bom_position}
                  disabled={busy} onClick={() => select(turn, choice)}>{choice.bom_position} · 装配 {choice.assembly_number}</Button>)}
                {turn.answer?.candidates?.map(row => <Button className="mono" key={row.occurrence_id} disabled={busy}
                  onClick={() => select(turn, row, row)}>{row.part_number} · 位号 {row.bom_position}</Button>)}
                {turn.chosen && <div className="citation">
                  <FileTextOutlined /><div><strong className="mono">{turn.chosen.part_number} · {turn.chosen.bom_position}</strong>
                    <div><Link to={drawingUrl(turn.chosen, turn.scope, active.id)}>打开装配图</Link><Link className="mono" to={drawingUrl(turn.chosen, turn.scope, active.id, "bom")}>BOM 第 {turn.chosen.pdf_page} 页</Link></div>
                  </div>
                </div>}
              </div>
            </div>
          </div>)}
          {busy && <div className="chat-busy"><Spin size="small" /> 正在读取服务结果</div>}
          {sessionId && !active && <Empty description="此标签页未保存该会话" />}
        </div>
        <div className="composer"><Sender value={input} onChange={setInput} onSubmit={ask}
          placeholder="输入料号、位号或维修描述" loading={busy} onCancel={() => {
            controller.current?.abort(); setBusy(false);
          }} /></div>
      </section>
    </div>
  </div>;
}
