import { lazy, Suspense, useState } from "react";
import { createRoot } from "react-dom/client";
import { ConfigProvider, Empty, Select } from "antd";
import { XProvider } from "@ant-design/x";
import { ApartmentOutlined, AppstoreOutlined, FileSearchOutlined, FolderOpenOutlined, MessageOutlined, TableOutlined } from "@ant-design/icons";
import { BrowserRouter, Link, NavLink, Route, Routes, useParams } from "react-router-dom";
import { useResource, type Identity, type Overview, type RequestDetail } from "./api";
import { LoadState, Principal, Title, usePrincipal } from "./shared";
import "./style.css";

const Assistant = lazy(() => import("./assistant").then(module => ({ default: module.Assistant })));
const DrawingWorkspace = lazy(() => import("./drawing").then(module => ({ default: module.DrawingWorkspace })));
const DocumentCenter = lazy(() => import("./documents").then(module => ({ default: module.DocumentCenter })));
const DocumentVersionPage = lazy(() => import("./documents").then(module => ({ default: module.DocumentVersionPage })));
const BomManager = lazy(() => import("./documents").then(module => ({ default: module.BomManager })));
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
function RequestPage() {
  const principal = usePrincipal();
  const { requestId } = useParams();
  const result = useResource<RequestDetail>("product/requests/" + encodeURIComponent(requestId!), { principal });
  return <div className="page"><Title name="需求申请" description="按申请编号从业务库读回。" />
    <LoadState {...result} />
    {result.data && <section className="surface request-detail">
      <div className="panel-head"><h2>{result.data.request.request_id}</h2>
        <span className="version-chip">{({ DRAFT: "待审批", APPROVED: "已审批", DELIVERED: "已送达" } as Record<string, string>)[result.data.request.status] || result.data.request.status}</span></div>
      {result.data.lines.map(line => <div className="request-line" key={line.occurrence_id}>
        <strong>{line.part_number}</strong><span>位号 {line.bom_position}</span>
        <span>BOM 用量 {line.bom_quantity}</span><span>本次申请 {line.request_quantity} {line.unit}</span>
        <span>BOM 原页 {line.pdf_page}</span>
      </div>)}
    </section>}
  </div>;
}
function App() {
  const [principal, setPrincipal] = useState(() => roles.some(role => role.value === sessionStorage.getItem("pr-role"))
    ? sessionStorage.getItem("pr-role")! : "eng:demo");
  const profile = useResource<{ current: Identity }>("identity", { principal });
  return <Principal.Provider value={principal}><div className="product">
    <aside className="sidebar">
      <Link className="brand" to="/"><span className="brand-icon"><ApartmentOutlined /></span><span>PartResolver<small>工业备件与智能审图</small></span></Link>
      <nav aria-label="产品导航">
        <NavLink end to="/"><AppstoreOutlined />工程工作台</NavLink>
        <NavLink to="/assistant"><MessageOutlined />AI 助手</NavLink>
        <NavLink to="/drawings"><FileSearchOutlined />智能审图</NavLink>
        <NavLink to="/documents"><FolderOpenOutlined />文档中心</NavLink>
        <NavLink to="/bom"><TableOutlined />BOM 管理</NavLink>
      </nav>
      <a className="legacy" href="http://127.0.0.1:8765/" target="_blank" rel="noreferrer">旧调试工作台 ↗</a>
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
        <Route path="/requests/:requestId" element={<RequestPage />} />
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
