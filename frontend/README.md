# PartResolver 正式工作台

本机试用入口使用 React、TypeScript、Vite、Ant Design、Ant Design X 和 React-PDF。旧工作台保留在后端地址，用于回归和调试。

## 从项目根目录启动

终端一使用已经按 [干净启动流程](../experiments/maintenance_agent/demo/CLEAN_START.md) 配好的 Python 解释器。以下路径适用于本工作区留存的虚拟环境。

```powershell
$py = '.artifacts/pr-mainline-candidate/r5-install/venv/Scripts/python.exe'
$run = New-Item -ItemType Directory -Force '.artifacts/pr-fullstack-pr1'
$store = Join-Path $run.FullName ('demo-' + [guid]::NewGuid().ToString('N') + '.sqlite')
& $py -B experiments/maintenance_agent/workbench/server.py --store $store --port 8765
```

终端二在项目根目录执行。

```powershell
cd frontend
npm ci
npm run dev
```

访问 http://127.0.0.1:5173/。旧站为 http://127.0.0.1:8765/。开发和构建预览同源代理到本机后端。试用身份来自现有演示注册表，系统只在本机运行。受限的图纸由既有授权接口按页返回，不进前端构建产物。

## 浏览器演示

1. 从首页进「AI 助手」，问 `359241-0228`。按设备配置和版次出现三个位置。点 `A022.1`，展开第 468 页图纸和第 469 页 BOM。页面说明当前能定位到位号。
2. 继续查 `495765-0000 位号 100`，点来源进第 480 页图纸。试缩放、平移、预览引线、点位号看 BOM 行。
3. 点「生成备件申请」，用量为 4，输入本次申请 1 件。明确确认后进入待审批详情，可刷新按原 ID 读回。
4. 从新版「业务工单」继续确认审批和模拟投递，切换审计员后可追溯回执。助手支持带引用的选位与追问，会话保存在当前浏览器标签页。

### 多级装配与图面核对

- 在「智能审图」搜索 `2562331-0100`，展开 `1349775-0101` 下的 `1369440-0100`。点击关系旁的 BOM 页码，会打开父装配原页并在列表中选中引用行。
- 搜索 `2562326-0100`，可在「批量查页」中核对装配，也可在原厂资料面板逐一打开第 462、464 页。第 464 页作为候选原页展示，当前定位图层只用于默认核验页。
- 装配关系来自当前版次、当前配置中带有效证据的同号 BOM 引用。图面有差异时需逐页核对，BOM 仍可独立查看。批量入口每次最多八个装配。

### 设备、备件与工单

1. 打开「设备与备件」，搜索 `A1-SYN-02`。查看改装记录和摆动滚轮适用料号 `2543086-0000`，输入需求 5 件后查模拟库存。
2. 跳到第 183 页 BOM 的位号 130，核对 BOM 用量。库存闸门会拦截 5 件申请，改为 3 件后确认生成，申请会进入「业务工单」队列。
3. 使用工程师演示身份依次确认审批和模拟提报。打开工单回执并刷新，可读回同一张回执。审计员能回查演示申请和回执，申请和提报权限由后端角色与申请归属共同校验。

### 企业问数和审计

- 「企业问数」支持库存风险、同料号同版次的工单影响、两版 BOM 的工程变更。工程变更样例使用装配 `2524111-0100`、位号 `010`，2003 用量为 1，Issue B 用量为 3。
- 切换为审计员，在已送达工单中点「追溯工单审计」。可看需求、审批、入队、回执时间线、工程检查、工具状态以及 BOM 证据编号。导出的 JSON 是业务摘要。

## 本机发布运行

在项目根目录运行。新站、API 和旧调试页面共用一个回环地址。

```powershell
npm --prefix frontend ci
npm --prefix frontend run build
$py = '.artifacts/pr-mainline-candidate/r5-install/venv/Scripts/python.exe'
$run = New-Item -ItemType Directory -Force '.artifacts/pr-local-release'
& $py -B experiments/maintenance_agent/workbench/server.py --frontend frontend/dist --store (Join-Path $run.FullName 'business.sqlite') --port 8765
```

打开 [新版工作台](http://127.0.0.1:8765/) 或 [旧调试台](http://127.0.0.1:8765/legacy/)。已有离线 npm 缓存时可使用 `npm --prefix frontend ci --offline`。如需从 Git 归档重建 Python 环境及复制已授权资料，先执行[干净检出准备](../experiments/maintenance_agent/demo/CLEAN_START.md)，再从新检出根目录使用它的 `.venv/Scripts/python.exe` 执行上述启动命令。准备脚本会分别核对 wheel 和资料文件的 SHA-256。

部署入口限定本机。公开网络部署需要真实身份会话、组织和资源级授权；ERPNext 接入单独验证。保留旧环境时，启动参数可沿用旧版路径和数据库。

## 构建与验收

文档中心可用工程师演示身份上传已授权 PDF。解析候选和原页按文档、版次及权限读取，可从候选 BOM 跳到原文行框。导入件只用于资料核对，既有业务查件和审批仍使用受控手册。

从项目根目录生成 PR2 浏览器样本。

```powershell
& '.artifacts/pr-mainline-candidate/r5-install/venv/Scripts/python.exe' -B experiments/maintenance_agent/demo/document_fixture.py .artifacts/pr-fullstack-pr2/fixture
```

```powershell
npm run typecheck
npm run build
npm run preview
npm run test:e2e
```

正式构建本地预览为 http://127.0.0.1:4173/。首次跑 E2E 需要本机 Chrome 和新的空业务库，测试会实际创建一张待审批申请。可用 `PR_FRONTEND_URL` 改测构建预览。Windows 沙箱若限制系统临时目录，可将本次构建的 `TEMP`、`TMP` 指向工作区 `.artifacts` 下的目录。

若既有端口已被另一套试用站占用，可换后端 `--port`，并在 Vite 启动前设置同一个 `PR_API_PORT`。当前导入以单个本机服务独占业务库运行。重启后继续处理排队任务，正在解析的任务标记为中断，可按原文件和版次重试。
