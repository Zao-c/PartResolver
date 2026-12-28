import { lazy, Suspense, useState, type FocusEvent, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { Drawer, ConfigProvider, Empty, Select } from "antd";
import { XProvider } from "@ant-design/x";
import { MenuOutlined, ApartmentOutlined, AppstoreOutlined, AuditOutlined, BarChartOutlined, CodeOutlined, ExportOutlined, FileSearchOutlined, FileExcelOutlined, FolderOpenOutlined, MessageOutlined, TableOutlined, ToolOutlined, UnorderedListOutlined } from "@ant-design/icons";
import { BrowserRouter, Link, NavLink, Route, Routes, useNavigate } from "react-router-dom";
import { useResource, type Identity, type Overview } from "./api";
import { LoadState, Principal, usePrincipal } from "./shared";
import { RequestStatusTag } from "./business-status";
import "./style.css";
import "./workbench.css";
import "./parts-shell.css";
import {AssemblyBench} from "./AssemblyBench";
import "./engineering.css";
import "./field.css";
import {conversationKey, readSessions} from "./conversation-store";

const Assistant = lazy(() => import("./assistant").then(module => ({ default: module.Assistant })));
const DrawingWorkspace = lazy(() => import("./drawing").then(module => ({ default: module.DrawingWorkspace })));
const DocumentCenter = lazy(() => import("./documents").then(module => ({ default: module.DocumentCenter })));
const DocumentVersionPage = lazy(() => import("./documents").then(module => ({ default: module.DocumentVersionPage })));
const BomManager = lazy(() => import("./documents").then(module => ({ default: module.BomManager })));
const Assets = lazy(() => import("./assets").then(module => ({ default: module.Assets })));
const AssetPage = lazy(() => import("./assets").then(module => ({ default: module.AssetPage })));
const WorkOrders = lazy(() => import("./work-orders").then(module => ({ default: module.WorkOrders })));
const RequestPage = lazy(() => import("./work-orders").then(module => ({ default: module.RequestPage })));
const WorkOrderPage = lazy(() => import("./work-orders").then(module => ({ default: module.WorkOrderPage })));
const Analytics = lazy(() => import("./analytics").then(module => ({ default: module.Analytics })));
const AuditCatalogue = lazy(() => import("./audit").then(module => ({ default: module.AuditCatalogue })));
const AuditCase = lazy(() => import("./audit").then(module => ({ default: module.AuditCase })));
const CrossDocumentAudit = lazy(() => import("./p4-audit").then(module => ({ default: module.CrossDocumentAudit })));
const ControlledQuestions = lazy(() => import("./p4-questions").then(module => ({ default: module.ControlledQuestions })));
const roles = [
  { value: "eng:demo", label: "工程师" },
  { value: "tech:demo", label: "维修技师" },
  { value: "auditor:demo", label: "审计员" },
];
function revealOnFocus(event: FocusEvent<HTMLElement>) {
  // "nearest" on both axes keeps a wide screen from jumping while still fully
  // revealing the entry inside the narrow horizontal scroller. Tab forward and
  // Shift+Tab backward both land here, so traversal stays inside the viewport.
  event.currentTarget.scrollIntoView({ block: "nearest", inline: "nearest" });
}
function NavItem({ to, end, title, icon, label }: {
  to: string; end?: boolean; title: string; icon: ReactNode; label: string;
}) {
  return <NavLink end={end} to={to} title={title} onFocus={revealOnFocus}>
    {icon}
    {/* Keeps the accessible name and the desktop hover tooltip. */}
    <span className="nav-label">{title}</span>
    {/* Visual caption: hidden from assistive tech so the name is not read twice. */}
    <span aria-hidden="true" className="nav-caption">{label}</span>
  </NavLink>;
}
function Workspace() {
  const principal = usePrincipal();
  const navigate = useNavigate();
  const recent = readSessions(conversationKey(principal)).slice(0, 4);
  const [draft, setDraft] = useState("");
  const result = useResource<Overview>("product/overview", { version: "issue-B", principal });
  return <div className="page home">
    <AssemblyBench />
    <div className="bench-index"><section className="parts-search">
      <h1>工程工作台</h1><label htmlFor="part-query">零件检索</label>
      <form onSubmit={e=>{e.preventDefault();if(draft.trim()) navigate("/assistant",{state:{draft:draft.trim(),principal,search:true}});}}>
        <input id="part-query" aria-label="备件查询草稿" value={draft} onChange={e=>setDraft(e.target.value)} placeholder="输入料号、位号或维修描述" />
        <button disabled={!draft.trim()}>查件</button>
      </form>
      <div className="scope-hint">Issue B · 配置 630451-0200 <Link to="/assistant" state={{draft,principal}} aria-label="打开 AI 助手，更换配置">更换配置</Link></div>
      <div className="samples">试查
        {["料号 359241-0228","进料机构更换垫圈 495765-0000 位号 100"].map((s,i)=>
          <button key={s} onClick={()=>setDraft(s)}>{i?"更换垫圈":"359241-0228"}</button>)}
      </div>
    </section>
    {!!recent.length && <section className="recent-lookup">
      <h2>本页查件记录</h2>
      {recent.map(session=><Link key={session.id} to={"/assistant/"+encodeURIComponent(session.id)}><MessageOutlined/>{session.title}</Link>)}
    </section>}
    <LoadState {...result} />
    {result.data && <div className="home-grid">
      <section className="surface"><div className="panel-head"><h2>我的待处理申请</h2><span className="count">{result.data.pending_count}</span></div>
        {result.data.tasks.length ? result.data.tasks.map(task => <Link className="list-row" key={task.request_id}
          to={"/requests/" + encodeURIComponent(task.request_id)}><span>{task.request_id}</span><RequestStatusTag value={task.status} /></Link>)
          : <p className="done-line">暂无待处理申请　<Link to="/work-orders">查看工单 →</Link></p>}
      </section>
      <section className="surface"><div className="panel-head"><h2>已登记文档</h2><FileSearchOutlined /></div>
        {result.data.documents.length ? result.data.documents.map(doc => <Link className="list-row"
          key={doc.document_version_id} to={"/drawings?version=" + encodeURIComponent(doc.issue)}>
          <span><strong>备件目录 · {doc.issue}</strong><small>{doc.document_id}</small></span><span>看图 →</span>
        </Link>) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前身份无可浏览文档" />}
      </section>
    </div>}
    </div>
  </div>;
}
function WorkspaceLinks() {
  return <>
      <nav aria-label="产品导航">
        <NavItem end to="/" title="工程工作台" icon={<AppstoreOutlined aria-hidden="true" />} label="工作台" />
        <NavItem to="/assistant" title="查件助手" icon={<MessageOutlined aria-hidden="true" />} label="助手" />
        <NavItem to="/drawings" title="智能审图" icon={<FileSearchOutlined aria-hidden="true" />} label="审图" />
        <NavItem to="/documents" title="文档中心" icon={<FolderOpenOutlined aria-hidden="true" />} label="文档" />
        <NavItem to="/bom" title="BOM 管理" icon={<TableOutlined aria-hidden="true" />} label="BOM" />
        <NavItem to="/assets" title="设备与备件" icon={<ToolOutlined aria-hidden="true" />} label="设备" />
        <NavItem to="/work-orders" title="业务工单" icon={<UnorderedListOutlined aria-hidden="true" />} label="工单" />
        <NavItem to="/analytics" title="企业问数" icon={<BarChartOutlined aria-hidden="true" />} label="问数" />
        <NavItem to="/controlled-questions" title="受控问数与选型" icon={<CodeOutlined aria-hidden="true" />} label="受控" />
        <NavItem to="/cross-document-audit" title="跨文档审表" icon={<FileExcelOutlined aria-hidden="true" />} label="审表" />
        <NavItem to="/audit" title="审计中心" icon={<AuditOutlined aria-hidden="true" />} label="审计" />
      </nav>
      <a className="legacy" href="/legacy/" target="_blank" rel="noreferrer" title="旧调试工作台" onFocus={revealOnFocus}>
        <ExportOutlined aria-hidden="true" /><span className="nav-label">旧版调试工作台</span><span aria-hidden="true" className="nav-caption">旧版</span></a>
  </>;
}

function App() {
  const [menu, setMenu] = useState(false);
  const [principal, setPrincipal] = useState(() => roles.some(role => role.value === sessionStorage.getItem("pr-role"))
    ? sessionStorage.getItem("pr-role")! : "eng:demo");
  const profile = useResource<{ current: Identity }>("identity", { principal });
  const permissions = profile.data?.current.permissions || [];
  return <Principal.Provider value={principal}><div className="product">
    <a className="skip-link" href="#main-content" onClick={event => {
      event.preventDefault(); document.getElementById("main-content")?.focus();
    }}>跳至主要内容</a>
    <header className="topbar">
      <div><button className="parts-menu" aria-label="打开导航" aria-expanded={menu} onClick={()=>setMenu(true)}><MenuOutlined /></button><Link className="brand" to="/"><span className="brand-icon"><ApartmentOutlined /></span>PartResolver</Link>
        <span className="product-area">备件工程</span></div>
      <div><span className="demo-tag">本地演示</span>
        <Select aria-label="演示身份" value={principal} options={roles} onChange={(value) => {
          sessionStorage.setItem("pr-role", value); setPrincipal(value);
        }} />
        {/* The switcher is a permission SIMULATION, not a login. Saying so next
            to it keeps a demo from being mistaken for an authenticated session. */}
        <span className="synthetic-principal" title="仅为本地演示模拟角色权限，不替代生产登录与鉴权">
          模拟权限
        </span>
      </div>
    </header>
    <Drawer title="备件工程" placement="left" size="min(300px,90vw)" open={menu} onClose={()=>setMenu(false)}>
      <div className="parts-sheet" onClick={e=>{if((e.target as Element).closest("a"))setMenu(false);}}><WorkspaceLinks /></div>
    </Drawer>
    <aside className="sidebar">
      <WorkspaceLinks />
    </aside>
    <div className="main-frame">
      {profile.error && <LoadState {...profile} />}
      <main key={principal} id="main-content" tabIndex={-1}><Suspense fallback={<LoadState loading />}><Routes>
        <Route path="/" element={<Workspace />} />
        <Route path="/assistant/:sessionId?" element={<Assistant />} />
        <Route path="/drawings/:assembly?" element={<DrawingWorkspace canApprove={Boolean(profile.data?.current.permissions.includes("check:approve"))} />} />
        <Route path="/requests/:requestId" element={<RequestPage identity={profile.data?.current} />} />
        <Route path="/assets" element={<Assets />} />
        <Route path="/assets/:assetId" element={<AssetPage canObserve={Boolean(profile.data?.current.permissions.includes("case:observe"))} />} />
        <Route path="/work-orders" element={<WorkOrders />} />
        <Route path="/work-orders/:workOrderId" element={<WorkOrderPage />} />
        <Route path="/analytics" element={<Analytics canObserve={permissions.includes("case:observe")}
          canInspectOrders={permissions.includes("case:read") || permissions.includes("request:submit")} />} />
        <Route path="/audit" element={<AuditCatalogue />} />
        <Route path="/cross-document-audit" element={<CrossDocumentAudit />} />
        <Route path="/controlled-questions" element={<ControlledQuestions />} />
        <Route path="/audit/:caseId" element={<AuditCase />} />
        <Route path="/documents" element={<DocumentCenter />} />
        <Route path="/documents/:documentId/versions/:versionId" element={<DocumentVersionPage />} />
        <Route path="/bom" element={<BomManager />} />
        <Route path="*" element={<div className="page"><Empty description="页面未找到" /><Link to="/">返回工作台</Link></div>} />
      </Routes></Suspense></main>
    </div>
  </div></Principal.Provider>;
}
createRoot(document.getElementById("root")!).render(
  <ConfigProvider theme={{
    token: { colorPrimary: "#0369a1", colorLink: "#075985", colorText: "#0f172a", colorBorder: "#cbd5e1",
      borderRadius: 7, fontSize: 14, fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif' },
    components: { Table: { headerBg: "#f1f5f9", headerColor: "#334155", cellPaddingBlockSM: 6, cellPaddingInlineSM: 9 } },
  }}>
    <XProvider><BrowserRouter><App /></BrowserRouter></XProvider>
  </ConfigProvider>
);
