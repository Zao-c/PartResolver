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

### 1. CLI（最快确认能跑）

```powershell
cd 'D:/work/AI-Development/PartResolver'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONDONTWRITEBYTECODE = '1'

python -B backend/run.py --help
python -B backend/run.py anchors
python -B backend/run.py negative
python -B backend/run.py trace "359241-0228" --version 2003
```

| 命令 | 实测结果（2026-11-27） | 退出码 |
|---|---|---|
| `--help` | 列出 20 个子命令（`doctor`…`trace-request`） | 0 |
| `anchors` | P01 与 F01 两处证据锚点 `found=true`，BOM 页 481/469，图纸页 480/468，PDF SHA 一致 | 0 |
| `negative` | 4 条反例 `passed`，`passed: 4 / total: 4` | 0 |
| `trace "359241-0228" --version 2003` | 该料号在 3 个位号（A022.1 / A023.1 / A025.1）都有，停在 `clarify` 要求补位号 | 0 |

最后一条是**故意的**：同一料号多个位号时不猜，要求确认。补上位号就能出单。

### 1.1 一条完整业务链（P01，实测）

```powershell
$store = 'D:/work/AI-Development/PartResolver/.artifacts/pr-product-baseline/p01.sqlite'
python -B backend/run.py request --store $store `
  --thread BL-P01 --principal eng:demo --confirmed-by eng:demo --quantity 1 `
  --text "495765-0000 Pos 100" --version issue-B
python -B backend/run.py approve --store $store --request-id <上一步的 request_id>
python -B backend/run.py submit  --store $store --request-id <同上>
python -B backend/run.py reconcile --store $store
```

| 阶段 | 实测结果（2026-11-28） |
|---|---|
| 建草稿 | `status=REQUEST_DRAFTED`，料号 `495765-0000`、位号 `100`、BOM 第 481 页 |
| BOM 用量 vs 申请量 | BOM `4.0`，申请 `1.0`，两个数分开存 |
| 未批先提报 | `submitted=False`，`gate=not_approved`，投递表新增 0/0/0/0 |
| 审批 | `decision=APPROVED`，绑定版次 `DV:34102060932f22cc3714` |
| 提报 | `submitted=True`，工单 `WO:1a55961d892e4bb0`、回执 `RCP:ff05d4bcd2234ca5` |
| 对账 | `consistent=True`；工单 1、回执 1、复核任务 1、(dispatch_receipt) |

> 表名提示：投递侧的实际表是 `dispatch_receipt` 与 `submission_review_task`，不是 `receipt` / `review_task`。
> 按短名统计会误得 0，这是统计写法问题，不是业务缺失。

### 2. 浏览器查件工作台

正式产品前端 PR1 的安装、运行和浏览器复跑见 [frontend/README.md](frontend/README.md)。以下命令启动原工作台及两套界面共用的本地后端。

```powershell
cd 'D:/work/AI-Development/PartResolver'
python -B backend/workbench/server.py --store "D:/work/AI-Development/PartResolver/.tmp-workbench.sqlite" --port 8765
```

浏览器打开 <http://127.0.0.1:8765/>。实测：首页 `200`（约 83 KB HTML），标题 `PartResolver · 工业备件与图纸决策工作台`；
`GET /api/health` 返回 `{"ok": true, ...}`；`GET /api/assets` 返回两台合成资产 `A1-SYN-01` / `A1-SYN-02`。

从顶栏选「库存问数」，可查全部或指定模拟仓库中低于需求量的备件，也可按料号核对库存和差额。试问「哪些备件库存低于 5 件？」或「90430-0335 申请 3 件库存够吗？」。页面显示快照编号与日期，计算只读模拟库存，单位为件。

从顶栏选「工单影响」，工程师或审计员可按原料号和原版次查询模拟投递中已确认送达的工单，核对交付回执、工单数量和 BOM 来源。完成一次 P01 模拟提报后，可试查 `495765-0000` 的 `issue-B` 记录。查询使用当前工作台的业务库。

同页选择「按位号比版次」，可对比 `2003` 和 `issue-B` 在同一装配、同一位号的 BOM 行，并追溯引用旧行的已送达工单。示例 `2524111-0100` / `010` 的用量从 1 变成 3，页面显示两版页码和证据。含糊、缺失或未通过校验的 BOM 行需要人工核对。

阶段 4 评测从应用目录运行 `python -B -m evaluation.stage4_business`。评测用临时业务库启动本地工作台，按固定参考答案检查 30 条 HTTP 用例。用 `--output` 指定 JSON 结果路径，可逐题查看预期、实测和差异。

| 注意 | 说明 |
|---|---|
| 必须显式给 `--store` | 不给就用默认库。验收 / 试验一律用**新的临时库**，不要拿历史验收库当测试库 |
| 健康检查是 `/api/health` | 旧文档写的 `/health` **已不存在**（实测 404） |
| 只监听回环地址 | 服务绑定 `127.0.0.1`，不能对外 |
| 停服务 | 在启动它的终端按 `Ctrl+C` |

### 3. 五分钟演示（可选）

[干净检出启动、离线安装和浏览器复跑](experiments/maintenance_agent/demo/CLEAN_START.md)。已经配好本地数据与依赖时，可直接运行 CLI 演示。

```powershell
cd 'D:/work/AI-Development/PartResolver'
python -B experiments/maintenance_agent/demo/five_minutes.py
```

6 步：环境自检 → 两个证据锚点 → P01 出草稿 → F01 缺位号停住 → 补 `A022.1` 恢复 → 回放审批与回执。
全部符合预期时最后一行是 `All six steps behaved as documented.`（R07 终验实测本机 24.85 秒）。

---

## 二、业务链与模拟范围

```text
① 维修描述 + 设备关联
      ↓  解析设备实例 / 配置 / 装配 / 位号
② 备件候选 + 工程规则核对（配置、装配、规格、位号、证据身份）
      ↓  产出：文档版本、BOM 页、图纸页、可回查证据
③ 技师确认申请数量
      ↓  BOM 用量 与 申请数量 分开存
④ 待审核需求单（可回读）
      ↓  授权工程师审批
⑤ 模拟提报 → 模拟工单 + 回执 + 复核任务
      ↓
⑥ Trace 可回答：当时依据、谁做的、做了什么、业务结果
```

**哪些是模拟的（面试必须说清）：**

| 项 | 真实 / 模拟 |
|---|---|
| 原厂 PDF 与 BOM 行 | 真实资料，仅本机只读；`public_demo` 已授权演示手册图，**再分发仍为 denied** |
| 设备实例（`A1-DEMO-0200`、`A1-SYN-01/02`） | 合成 |
| 人员身份与权限 | 模拟（但权限判定在服务端，见 `partresolver/policy.py`） |
| 库存 | 模拟（`fixtures/mock_inventory.json`） |
| 工单接收端与回执 | 模拟 |
| 模型建议 | scripted provider，经 schema 校验；**真实 LLM 效果未测** |

---

## 三、源码怎么读

产品前端位于 [frontend/](frontend/README.md)，现役后端见下表。历史评测与洁净启动脚本位于原实验目录。

| 读什么 | 从这里进 |
|---|---|
| 浏览器链（R09 工作台） | [workbench/server.py](backend/workbench/server.py) · [workbench/adapters.py](backend/workbench/adapters.py) · [runtime/graph.py](backend/runtime/graph.py) |
| CLI 链 | [run.py](backend/run.py) · [partresolver/cli.py](backend/partresolver/cli.py) |
| 检索与证据 | [retrieve.py](backend/partresolver/retrieve.py) · [evidence.py](backend/partresolver/evidence.py) · [bom.py](backend/partresolver/bom.py) |
| 出单与提报 | [request.py](backend/partresolver/request.py) · [approval.py](backend/partresolver/approval.py) · [dispatch.py](backend/partresolver/dispatch.py) |
| 资产级选件（R10） | [asset_context.py](backend/partresolver/asset_context.py) |
| 评测与纠错 | [evaluation/contract.py](experiments/maintenance_agent/evaluation/contract.py) · [evaluation/runner.py](experiments/maintenance_agent/evaluation/runner.py) |

### 一个输入，走完全程（P01）

> 「设备 A1-DEMO-0200 的 1349775-0101 装配有一处垫圈缺损，现场已记录 Pos 100，申请 1 件」

| 步 | 发生什么 | 看哪个文件 |
|---|---|---|
| 1 | 从正文抽料号角色、配置、位号、数量；配置与版次先定，再检索 | [retrieve.py](backend/partresolver/retrieve.py) |
| 2 | 命中垫圈 `495765-0000`，绑定 `issue-B`、BOM 第 481 页、图纸第 480 页 | [evidence.py](backend/partresolver/evidence.py) |
| 3 | 证据身份门禁：缺 occurrence / 缺版本 ID / SHA 不符一律零候选 | [bom.py](backend/partresolver/bom.py) |
| 4 | 技师确认 1 件（BOM 用量是 4，两个数分开存） | [request.py](backend/partresolver/request.py) |
| 5 | 未审批时投递数为 0；批准后 1 工单 / 1 回执 / 1 复核任务 | [dispatch.py](backend/partresolver/dispatch.py) |

想看**失败例**：`F01`（标牌 `359241-0228`）口述配置与实配冲突、且缺位号 → 停在待补证、零草稿；
只补 `A022.1` 后在同一维修单恢复出单。

### 五分钟演示验收

阶段 5 已从 Git 归档建立全新离线虚拟环境。严格自检为 16 项通过、0 项失败，六步 CLI 演示和真实浏览器操作均通过。W3 仍由 `doctor` 检查旁文件，干净检出只复制核对过的数据库本体。

---

## 四、入口地图

| 你想 | 去哪里 |
|---|---|
| 按阶段理解项目（0–5） | [docs/PROJECT-STAGES.md](docs/PROJECT-STAGES.md) |
| 按轮次查研发与验收（R01–R10） | [reports/MAINTENANCE-ROUNDS.md](reports/MAINTENANCE-ROUNDS.md) |
| 每个目录是什么 | [NAVIGATION.md](NAVIGATION.md) |
| 系统学习（导读） | [docs/stage-journey/README-从这里开始.md](docs/stage-journey/README-从这里开始.md) |
| 50 个实验阶段速查 | [experiments/README.md](experiments/README.md) |
| 面试技术栈与掌握标准 | [PARTRESOLVER-INTERVIEW-TECH-STACK.md](docs/career/PARTRESOLVER-INTERVIEW-TECH-STACK.md) |
| 本次结构整理的交接 | [reports/PR-STRUCTURE-02-DSH-HANDOFF.md](reports/PR-STRUCTURE-02-DSH-HANDOFF.md) |
| 产品基线 L2 返工 | [reports/PR-PRODUCT-BASELINE-L2-DSH-HANDOFF.md](reports/PR-PRODUCT-BASELINE-L2-DSH-HANDOFF.md) |
| 上一批导航整理 | [reports/PR-STRUCTURE-01-DSH-HANDOFF.md](reports/PR-STRUCTURE-01-DSH-HANDOFF.md) |
| 历史轮次报告（已迁入） | [reports/maintenance-rounds/](reports/maintenance-rounds/) |
| 任务与进度表 | [PARTRESOLVER-DSH-TASK.md](PARTRESOLVER-DSH-TASK.md) |

### 现行状态（一句话版）

R01–R07、R09、R10 已通过独立验收；**R08 仍是 `REWORK` 且保持离线**；支架正向场景仍 `BLOCKED`（缺授权图纸页与核验人）。
详见 [进度表](PARTRESOLVER-DSH-TASK.md#进度表)。

---

# 以下为历史内容（保留原文，状态已过时）

> 本节保留最早期的 README 原文，用于追溯项目起点。
> 其中“企业 PDF 未读取”等表述属于早期范围；当前真实状态以本文上半部分、
> [NAVIGATION.md](NAVIGATION.md) 和 [docs/PROJECT-STAGES.md](docs/PROJECT-STAGES.md) 为准。

## 历史：TETRA-001 任务B 与 TASK-002

TETRA-001任务B已新增本地 A1-SPC 抽样解析和现有 LexicalIndex 适配。企业数据、来源裁片及真实查询输出仅写入被忽略的 `data/private/tetra001/`。说明见 [docs/logs/TETRA-001.md](docs/logs/TETRA-001.md)。真人30条零件及10条装配关系抽查仍待签署；不提供正式准确率。下文“企业PDF未读取”属于早期公开数据任务的历史范围，本任务已获授权读取 A1-SPC。

TASK-002：已实现OpenFlexure beta5固定高分辨率机动版配置中13个定义的关键词/BM25检索。命令行同时显示两种排名、分数和固定来源。18条查询草案全部待人工审核，没有正式准确率。

```powershell
uv sync --locked
.venv/Scripts/python scripts/build_retrieval_corpus.py
.venv/Scripts/python scripts/search.py "M3 brass nut"
.venv/Scripts/python scripts/search.py "M3 brass nut" --json
.venv/Scripts/python scripts/run_baseline.py
.venv/Scripts/python -m unittest discover -s tests -v
```

`uv.lock`固定PyYAML解析依赖。首次安装需要网络；已有TASK-001C原始缓存时，构建、检索和实验均离线。默认最多返回5个正分候选，分数不代表规格兼容或置信度。完整说明见docs/retrieval_baseline.md；人工审核规则见experiments/baseline/README.md。不要重新抓取数据来代替复现实验。

## 历史：既有数据审计

独立于企业资料的公开工程数据审计。Python 3.9+；原审计脚本仅用标准库，TASK-002另需已锁定的PyYAML；数据采集需要Git。使用venv，不要求激活环境。

```powershell
python -m venv .venv
.venv/Scripts/python scripts/acquire.py
.venv/Scripts/python scripts/audit.py
.venv/Scripts/python -m unittest discover -s tests -v
```

首次 acquire 需联网，固定官方 v4.2.0 的提交。已有原始快照时，单条 `.venv/Scripts/python scripts/audit.py` 可离线重现全部审计输出。acquire 会重新获取可变的 OHAI 参考快照，可能改变其计数；原始快照应保留，不以重新采集替代离线复现。Linux/macOS 将 `.venv/Scripts/python` 改为 `.venv/bin/python`。

报告见 docs/data_audit.md、docs/source_inventory.md，追溯清单见 docs/source_manifest.json。data/raw 不提交，衍生数据的公开再分发许可仍待逐项确认。企业 PDF 未读取、未上传、未纳入项目。

TASK-001、001B、001C的报告与数据保留；TASK-002的语料放在独立子目录，没有覆盖原parts.jsonl。
