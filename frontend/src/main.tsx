import { lazy, Suspense, useState } from "react";
import { createRoot } from "react-dom/client";
import { ConfigProvider, Empty, Select } from "antd";
import { XProvider } from "@ant-design/x";
import { ApartmentOutlined, AppstoreOutlined, AuditOutlined, BarChartOutlined, CodeOutlined, ExportOutlined, FileSearchOutlined, FileExcelOutlined, FolderOpenOutlined, MessageOutlined, TableOutlined, ToolOutlined, UnorderedListOutlined } from "@ant-design/icons";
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
    <Title name="工程工作台" />
    <section className="home-hero">
      <div><h2>从维修需求找到备件依据</h2><p>按设备配置和资料版次定位装配图与 BOM 原页。</p></div>
      <div className="home-actions">
        <Link className="hero-action" to="/assistant"><MessageOutlined /> 打开 AI 助手</Link>
        <Link className="secondary-action" to="/drawings">进入智能审图 →</Link>
      </div>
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
    <header className="topbar">
      <div><Link className="brand" to="/"><span className="brand-icon"><ApartmentOutlined /></span>PartResolver</Link>
        <span className="product-area">备件工程</span></div>
      <div><span className="demo-tag">本地演示</span>
        <Select aria-label="演示身份" value={principal} options={roles} onChange={(value) => {
          sessionStorage.setItem("pr-role", value); setPrincipal(value);
        }} />
      </div>
    </header>
    <aside className="sidebar">
      <nav aria-label="产品导航">
        <NavLink end to="/" title="工程工作台"><AppstoreOutlined aria-hidden="true" /><span className="nav-label">工程工作台</span></NavLink>
        <NavLink to="/assistant" title="AI 助手"><MessageOutlined aria-hidden="true" /><span className="nav-label">AI 助手</span></NavLink>
        <NavLink to="/drawings" title="智能审图"><FileSearchOutlined aria-hidden="true" /><span className="nav-label">智能审图</span></NavLink>
        <NavLink to="/documents" title="文档中心"><FolderOpenOutlined aria-hidden="true" /><span className="nav-label">文档中心</span></NavLink>
        <NavLink to="/bom" title="BOM 管理"><TableOutlined aria-hidden="true" /><span className="nav-label">BOM 管理</span></NavLink>
        <NavLink to="/assets" title="设备与备件"><ToolOutlined aria-hidden="true" /><span className="nav-label">设备与备件</span></NavLink>
        <NavLink to="/work-orders" title="业务工单"><UnorderedListOutlined aria-hidden="true" /><span className="nav-label">业务工单</span></NavLink>
        <NavLink to="/analytics" title="企业问数"><BarChartOutlined aria-hidden="true" /><span className="nav-label">企业问数</span></NavLink>
        <NavLink to="/controlled-questions" title="受控问数与选型"><CodeOutlined aria-hidden="true" /><span className="nav-label">受控问数与选型</span></NavLink>
        <NavLink to="/cross-document-audit" title="跨文档审表"><FileExcelOutlined aria-hidden="true" /><span className="nav-label">跨文档审表</span></NavLink>
        <NavLink to="/audit" title="审计中心"><AuditOutlined aria-hidden="true" /><span className="nav-label">审计中心</span></NavLink>
      </nav>
      <a className="legacy" href="/legacy/" target="_blank" rel="noreferrer" title="旧调试工作台"><ExportOutlined aria-hidden="true" /><span className="nav-label">旧调试工作台 ↗</span></a>
    </aside>
    <div className="main-frame">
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
  <ConfigProvider theme={{
    token: { colorPrimary: "#0369a1", colorLink: "#075985", colorText: "#0f172a", colorBorder: "#cbd5e1",
      borderRadius: 4, fontSize: 13, fontFamily: '"Segoe UI", "Microsoft YaHei", sans-serif' },
    components: { Table: { headerBg: "#f1f5f9", headerColor: "#334155", cellPaddingBlockSM: 6, cellPaddingInlineSM: 9 } },
  }}>
    <XProvider><BrowserRouter><App /></BrowserRouter></XProvider>
  </ConfigProvider>
);
