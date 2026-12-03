# PartResolver

面向维修技师与售后工程师的**工业备件决策 Demo**：把一句维修描述变成带原厂 BOM 依据的待审核备件需求单，工程师确认后可模拟提报，全过程可回放。

产品源码在 `backend/` 和 `frontend/`。用 VS Code 打开 [PartResolver 源码工作区](tetrapak-code.code-workspace)，可以在资源管理器中直接浏览产品代码、文档和仓库入口。

<a id="run-it"></a>

## 一、从空目录启动新版

使用 Windows x64、PowerShell、Git、Python 3.9 x64、Node 24 和 npm。浏览器全组复跑使用本机 Chrome。先取得 PartResolver Git 仓库、下表所列获准本地使用的资料，以及与 Python 匹配的已核验 wheel 目录和 `WHEELSET.txt`。

| 授权资料根目录下的路径 | 用途 |
| --- | --- |
| `data/private/tetrapak/raw/TP-A1-SPC-85603-0106.pdf` | 2003 版原厂图册 |
| `experiments/w3_document_versioning/data/testdocs/TP-A1-SPC-85603-0106-issue-B.pdf` | Issue B 原厂图册 |
| `experiments/w3_document_versioning/data/w3_versions.sqlite` | 版次、BOM 与页证据索引 |
| `experiments/d_003/artifacts/d003_joint.sqlite` | 联合目录与自检 |
| `experiments/w5_business_evaluation/data/gold_cases.jsonl` | 固定评测输入 |
| `experiments/w6_finalization/data/heldout_queries.jsonl` | 固定评测输入 |

授权资料按表中的相对路径放在独立根目录。准备脚本会按仓库的来源登记校验权限，核对已登记的哈希，并核对六份文件复制前后的 SHA-256。SQLite 输入须是来源方给出的完整快照。有非空 WAL 或回滚日志时，向来源方取得一致的快照。

在 Git 源码检出根目录执行。把下面四个路径换成本机实际位置。`$dest` 必须指向尚未创建的目录。脚本从当前 `HEAD` 导出源码，准备授权数据、离线安装 Python 依赖，并生成 `preparation.json`。

```powershell
$python = 'D:/tools/Python39/python.exe'
$assets = 'D:/authorized/partresolver'
$wheels = 'D:/authorized/partresolver-env/wheels'
$manifest = 'D:/authorized/partresolver-env/WHEELSET.txt'
$dest = Join-Path $PWD ('.artifacts/clean-' + [guid]::NewGuid().ToString('N').Substring(0,8))

& $python -I -B -X utf8 experiments/maintenance_agent/demo/prepare_clean.py `
  --destination $dest --python $python --asset-root $assets --wheels $wheels --wheel-manifest $manifest
if ($LASTEXITCODE) { throw 'PartResolver preparation failed' }
Set-Location -LiteralPath $dest

& .venv/Scripts/python.exe -I -B -X utf8 backend/run.py doctor --strict
if ($LASTEXITCODE) { throw 'PartResolver doctor failed' }
npm --prefix frontend ci
if ($LASTEXITCODE) { throw 'Frontend install failed' }
npm --prefix frontend run build
if ($LASTEXITCODE) { throw 'Frontend build failed' }

& .venv/Scripts/python.exe -I -B -X utf8 backend/workbench/server.py `
  --frontend frontend/dist --store .artifacts/runtime/business.sqlite --port 8765
```

npm 使用锁文件安装。已有完整 npm 缓存时可加 `--offline`。运行使用本机 SQLite，投递由模拟接收方写入回执。

1. 打开 [PartResolver](http://127.0.0.1:8765/)。以工程师身份在「AI 助手」输入「进料机构更换垫圈 495765-0000 位号 100」，选中 Issue B 候选。
2. 打开图纸核对第 480 页位号 100，再切到 BOM 第 481 页。确认 BOM 用量为 4，将本次申请数量填为 1，生成待审批申请。
3. 打开申请详情，点击「审批通过」和「确认通过」，再点击「模拟提报」和「确认提报」。从「查看工单回执」核对料号、数量和原申请编号。可切换审计员并从回执追溯维修单。[旧调试台](http://127.0.0.1:8765/legacy/)

整组浏览器复跑使用空业务库。若已完成手工试走，用新的 `--store .artifacts/runtime/browser.sqlite` 重启服务，再在另一终端进入同一发布目录并执行以下命令。

```powershell
& .venv/Scripts/python.exe -I -B -X utf8 experiments/maintenance_agent/demo/document_fixture.py .artifacts/pr-fullstack-pr2/fixture
$env:PR_FRONTEND_URL = 'http://127.0.0.1:8765'
Set-Location frontend
npm run test:e2e -- --output ../.artifacts/chrome
```

### 现役流程依赖的实验路径

| 路径 | 当前用途 |
| --- | --- |
| `experiments/w3_document_versioning/data/`、`experiments/d_003/artifacts/` | 授权的运行资料，从外部资料目录准备 |
| `experiments/maintenance_agent/demo/` | 洁净准备、全组浏览器的 PDF 夹具和离线演示 |
| `experiments/maintenance_agent/tests/`、`evaluation/` | Python 回归及 HTTP 对账。评测输入来自上表的 W5/W6 目录 |
| `experiments/w6_finalization/data/` | W6 检索模式和 MCP 写入开关的兼容路径。全新部署按代码默认值运行 |
| `experiments/pr_maintenance_r09/workbench/`、`experiments/maintenance_agent/.runtime/`、`output/`、`.deps/` | 旧默认业务库、CLI 检查点、CLI 输出及 LangGraph 兼容回退。新版启动显式指定业务库，Python 依赖从独立虚拟环境加载 |
| `experiments/pr_maintenance_r01/`、`experiments/eval_004/`、`experiments/eval_005/` | 历史证据及 CLI 保护路径 |

以下 CLI 和旧工作台命令用于已有环境中的排查和历史记录。

## 二、源码和验收入口

| 我想做什么 | 入口 |
| --- | --- |
| 开发新版前端 | [frontend/README.md](frontend/README.md) |
| 跟读工作台请求 | [HTTP 服务](backend/workbench/server.py) → [业务适配](backend/workbench/adapters.py) → [运行图](backend/runtime/graph.py) |
| 跟读备件证据 | [检索](backend/partresolver/retrieve.py) → [证据与版次](backend/partresolver/evidence.py) |
| 跟读申请到回执 | [申请](backend/partresolver/request.py) → [审批](backend/partresolver/approval.py) → [投递](backend/partresolver/dispatch.py) |
| 跑离线 CLI 演示 | [五分钟演示](experiments/maintenance_agent/demo/CLEAN_START.md) |
| 本地 MCP 调试 | [MCP 启动与工具](backend/mcp_spare_parts/README.md) |
| 查看交付边界与本地目录处置 | [仓库导航](NAVIGATION.md) |

在已准备的发布目录可运行 `.venv/Scripts/python.exe -B backend/run.py anchors` 核对两条图纸锚点，运行 `.venv/Scripts/python.exe -B backend/run.py negative` 复跑四条反例。

产品使用授权原厂资料和 BOM 证据。人员、资产、库存与投递接收方使用演示数据。当前交付范围是本机试用和回归，容器部署、企业身份接入和外部 ERP 投递分别验收。
