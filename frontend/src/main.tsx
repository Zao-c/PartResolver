import { lazy, Suspense, useState } from "react";
import { createRoot } from "react-dom/client";
import { ConfigProvider, Empty, Select } from "antd";
import { XProvider } from "@ant-design/x";
import { ApartmentOutlined, AppstoreOutlined, AuditOutlined, BarChartOutlined, FileSearchOutlined, FolderOpenOutlined, MessageOutlined, TableOutlined, ToolOutlined, UnorderedListOutlined } from "@ant-design/icons";
import { BrowserRouter, Link, NavLink, Route, Routes } from "react-router-dom";
import { useResource, type Identity, type Overview } from "./api";
import { LoadState, Principal, Title, usePrincipal } from "./shared";
import "./style.css";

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
function Workspace() {
  const principal = usePrincipal();
  const result = useResource<Overview>("product/overview", { version: "issue-B", principal });
  return <div className="page home">
    <Title name="工程工作台" description="核对备件证据、浏览装配图并处理需求申请。" />
    <section className="home-hero">
      <div><h2>从维修需求找到备件依据</h2><p>按设备配置和资料版次查询料号，定位到装配图与 BOM 原页。</p>
        <Link className="hero-action" to="/assistant"><MessageOutlined /> 打开 AI 助手</Link>
        <Link className="secondary-action" to="/drawings">进入智能审图 →</Link>
      </div>
      <div className="hero-art" aria-hidden="true"><ApartmentOutlined /></div>
    </section>
    <LoadState {...result} />
    {result.data && <div className="home-grid">
      <section className="surface"><div className="panel-head"><h2>我的待处理申请</h2><span className="count">{result.data.pending_count}</span></div>
        {result.data.tasks.length ? result.data.tasks.map(task => <Link className="list-row" key={task.request_id}
          to={"/requests/" + encodeURIComponent(task.request_id)}><span>{task.request_id}</span><span>{task.status === "DRAFT" ? "待审批" : "待提报"}</span></Link>)
          : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无待处理申请" />}
      </section>
      <section className="surface"><div className="panel-head"><h2>已登记文档</h2><FileSearchOutlined /></div>
        {result.data.documents.length ? result.data.documents.map(doc => <Link className="list-row"
          key={doc.document_version_id} to={"/drawings?version=" + encodeURIComponent(doc.issue)}>
          <span><strong>备件目录</strong><small>{doc.document_id}</small></span><span className="version-chip">{doc.issue}</span>
        </Link>) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前身份无可浏览文档" />}
      </section>
    </div>}
  </div>;
}
function App() {
  const [principal, setPrincipal] = useState(() => roles.some(role => role.value === sessionStorage.getItem("pr-role"))
    ? sessionStorage.getItem("pr-role")! : "eng:demo");
  const profile = useResource<{ current: Identity }>("identity", { principal });
  const permissions = profile.data?.current.permissions || [];
  return <Principal.Provider value={principal}><div className="product">
    <aside className="sidebar">
      <Link className="brand" to="/"><span className="brand-icon"><ApartmentOutlined /></span><span>PartResolver<small>工业备件与智能审图</small></span></Link>
      <nav aria-label="产品导航">
        <NavLink end to="/"><AppstoreOutlined />工程工作台</NavLink>
        <NavLink to="/assistant"><MessageOutlined />AI 助手</NavLink>
        <NavLink to="/drawings"><FileSearchOutlined />智能审图</NavLink>
        <NavLink to="/documents"><FolderOpenOutlined />文档中心</NavLink>
        <NavLink to="/bom"><TableOutlined />BOM 管理</NavLink>
        <NavLink to="/assets"><ToolOutlined />设备与备件</NavLink>
        <NavLink to="/work-orders"><UnorderedListOutlined />业务工单</NavLink>
        <NavLink to="/analytics"><BarChartOutlined />企业问数</NavLink>
        <NavLink to="/controlled-questions"><MessageOutlined />受控问数与选型</NavLink>
        <NavLink to="/cross-document-audit"><TableOutlined />跨文档审表</NavLink>
        <NavLink to="/audit"><AuditOutlined />审计中心</NavLink>
      </nav>
      <a className="legacy" href="/legacy/" target="_blank" rel="noreferrer">旧调试工作台 ↗</a>
    </aside>
    <div className="main-frame">
      <header className="topbar"><span>备件工程</span><div><span className="demo-tag">本地演示</span>
        <Select aria-label="演示身份" value={principal} options={roles} onChange={(value) => {
          sessionStorage.setItem("pr-role", value); setPrincipal(value);
        }} />
      </div></header>
      {profile.error && <LoadState {...profile} />}
      <main key={principal}><Suspense fallback={<LoadState loading />}><Routes>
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
  <ConfigProvider theme={{ token: { colorPrimary: "#2563eb", borderRadius: 8, fontFamily: "Inter, Segoe UI, Microsoft YaHei, sans-serif" } }}>
    <XProvider><BrowserRouter><App /></BrowserRouter></XProvider>
  </ConfigProvider>
);
