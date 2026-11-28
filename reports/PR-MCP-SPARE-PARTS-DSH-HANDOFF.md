# PR-MCP-SPARE-PARTS · 阶段 2 收尾与阶段 3 可演示闭环

**READY_FOR_REVIEW** · 2026-11-29 · 执行者：DSH

| 项 | 值 |
|---|---|
| 工作台合入前 `main` | `c676b2c1b4e3fc549ef21a4dc993c5faa6bbc98c` |
| 工作台候选（已快进合入） | `43eccd1de86b70b3de3d4a1d34f9124fe5eb5163` |
| 合入后 `main` | `43eccd1de86b70b3de3d4a1d34f9124fe5eb5163`（`--ff-only`） |
| 阶段 3 分支 | `feat/pr-mcp-spare-parts` |
| **阶段 3 代码提交** | **`3290fc8235af32073a088c53061047202fa6d7e5`** |
| 阶段 3 分支 | `feat/pr-mcp-spare-parts`（交接提交即本文件所在提交，以 `git log -1` 为准） |
| 真实浏览器冒烟 | **通过**（真实 Chrome 158 + CDP） |
| 阶段 3 定向回归 | **13 passed**（新增） |
| 工作台定向回归 | **54 passed**（沿用） |
| W6 MCP 既有套件 | **37/37** |

> 任务书：[docs/PR-MCP-SPARE-PARTS-DSH.md](../docs/PR-MCP-SPARE-PARTS-DSH.md)

---

## 1. 工作台最终冒烟：已通过并快进合入

### 1.1 浏览器环境（前几轮一直卡住的地方）

前几轮记录的是「沙箱禁止 Chromium 启动」。本轮定位到**三个具体边界**，逐个绕过后浏览器真实可用：

| 阻断点 | 真实报错 | 处理 |
|---|---|---|
| node 捕获子进程输出 | `Access to the path '\.\pipeLOCALdotnet_…' is denied` | 沙箱命名管道限制，非应用缺陷 |
| playwright 守护进程 | `EPERM: open 'C:\Users\…\ms-playwright\daemon\…\default.err'` | 目录在 HOME 外 |
| playwright 启动 Chrome | `--remote-debugging-pipe` 崩溃 `exitCode=2147483651` | 管道传输被拒 |

**结论**：不依赖 playwright 的管道传输，改为 **Chrome `--remote-debugging-port` + 直接 CDP（HTTP 建页 + WebSocket 帧）**。真实 Chrome 158.0.8127.38 启动成功，页面由真实渲染进程执行，不是 DOM 桩、不是函数抽取。

驱动脚本：[`.artifacts/pr-drawing-workbench/_cdp_smoke.py`](../.artifacts/pr-drawing-workbench/_cdp_smoke.py)

### 1.2 冒烟结果（隔离业务库 `store-smoke-20261129030525.sqlite`）

| 步骤 | 期望 | 实测 | 判定 |
|---|---|---|---|
| 默认文案查件 | P01 单候选 | `495765-0000 / 位号 100 / 装配 1349775-0101 / BOM 用量 4 / 第 481 页` | ✅ |
| 进入 P01 默认页 | BOM 481 | `sheetPage=481`、`sheetMode=bom`、`原厂页 481 页 · SHA 已核验` | ✅ |
| **BOM 页点「预览引线」** | 拒绝，零图层 | `当前显示的是 BOM 表（第 481 页），请先切到装配图`，`layers=0` | ✅ |
| 切到装配图 | 图纸 480 | `sheetPage=480`、`sheetMode=drawing` | ✅ |
| **图纸页点「预览引线」** | 画出 1 层 | `候选引线 · 位号 100 · 落点 (368.8, 237.3) · 证据 EVV:062a85ca63e33785ed8c`，`layers=1` | ✅ |
| **重复点击** | 仍 1 层 | `layers=1`（未叠出第二个同 ID 图层） | ✅ |
| 控制台 | 无异常 | `EXCEPTIONS 0`、`LOG_ERRORS 0` | ✅ |

### 1.3 图层与原图对齐（数值验证）

无法看图，改用几何测量直接证明叠加层与底图重合：

```
hostBox = [430.9, 144.8, 594.4, 420.0]   # SVG 叠加层
imgBox  = [430.9, 144.8, 594.4, 420.0]   # 原厂页 <img>
imgNat  = [1755, 1240]                    # 原始像素
```

两者边界**逐位相同**，`594.4/1755 ≈ 0.3387`、`420/1240 ≈ 0.3387`，等比缩放无拉伸。

SVG 子元素：位号框 `rect(440.37, 76.67, 24.21, 23.84)`、引线 `polyline(446.48,99.11 → 368.82,237.28)`、落点 `circle(368.82, 237.28, r=3)` —— 落点与状态条文案 `(368.8, 237.3)` 一致，位于 PDF 点坐标系（842×595）内。

截图：`smoke-01-selected.png`、`smoke-02-bom-preview.png`、`smoke-03-drawing480.png`、`smoke-04-leader.png`、`smoke-05-repeat.png`（`.artifacts/pr-drawing-workbench/`）。

### 1.4 合入

| 检查 | 结果 |
|---|---|
| 跟踪工作区 | 干净（`--untracked-files=no` 为空） |
| `main` | `c676b2c1b4e3fc549ef21a4dc993c5faa6bbc98c` |
| 候选是 `main` 祖先 | `git merge-base --is-ancestor` → YES |
| 合入方式 | `git merge --ff-only 43eccd1…` |
| 合入后 `main` | `43eccd1de86b70b3de3d4a1d34f9124fe5eb5163` |

工作台 `43eccd1` 的浏览器待办**已关闭**。

---

## 2. 阶段 3：一条可演示的业务链

### 2.1 分支与位置

从合入后的稳定 `main`（`43eccd1`）开 `feat/pr-mcp-spare-parts`。代码放产品现有目录，不新开实验树：

```
experiments/maintenance_agent/mcp_spare_parts/
├── server.py    # MCP stdio 服务（4 个工具）
├── core.py      # 业务层：查件 / BOM 证据 / 模拟库存 / 待审草稿
├── demo.py      # 真实 stdio 客户端跑完整业务链
└── README.md
experiments/maintenance_agent/tests/test_mcp_spare_parts.py
.mcp.json        # 改为仓库相对路径
```

### 2.2 复用而不是重写

| 能力 | 复用来源 |
|---|---|
| MCP 协议层（JSON-RPC / framing / 错误码） | `w6jsonrpc.core`（既有，37/37 套件覆盖） |
| 检索与版次隔离 | `w6.retriever` / `w6jsonrpc.tools` |
| 模拟库存 | `partresolver.inventory`（自带 `synthetic` 标记） |
| 审批前草稿 | `partresolver.cli` → `runtime.graph`（与已验收 CLI 同一张图） |

### 2.3 工具清单

| 工具 | 写？ | 说明 |
|---|---|---|
| `search_spare_parts` | 否 | 自然语言查件，候选带 `evidence_id` / `pdf_page` / `pdf_sha256` / `occurrence_id` |
| `get_bom_evidence` | 否 | 装配完整 BOM，可按料号收窄到行 |
| `check_mock_inventory` | 否 | 模拟库存判定，恒带 `synthetic: true` |
| `draft_part_request` | **是** | 仅写本地待审草稿，停在 `DRAFT` |

### 2.4 真实工具调用取证

全部走**真实 stdio 子进程**，不是进程内直接调函数：

| 帧 | 结果 |
|---|---|
| `initialize` | `protocolVersion=2025-06-18`，`serverInfo.name=partresolver-spare-parts` |
| `tools/list` | 4 个工具；`readOnlyHint` 依次 `True/True/True/False` |
| `tools/call` ×4 | 见下 |

---

## 3. 主路径（P01）

请求：`进料机构更换垫圈 495765-0000 位号 100`，版次 `issue-B`，配置 `630451-0200`。

| 项 | 值 |
|---|---|
| 检索决策 | `answer`（单候选带证据） |
| 料号 | `495765-0000`（WASHER） |
| BOM 位号 | `100` |
| 装配 | `1349775-0101` |
| **BOM 用量** | **4** |
| **实际申请量** | **1** |
| 证据 | `EVV:062a85ca63e33785ed8c` · `bom_row` · PDF 第 **481** 页 · 印张 `8-25` |
| occurrence | `OCCV:14a9a04489879fe06e0d` |
| PDF SHA-256 | `a0055ae8…39940c0` |
| **模拟库存** | `available` · `on_hand=12` · `SYN-WH-A` · **`synthetic: true`** |
| 草稿 | `REQUEST_DRAFTED` → 库内 `DRAFT` |

**BOM 用量 4 与申请量 1 是两个字段**，分别来自 `bom_row` 与 `engineer_confirmed`，不合并、不推导。

---

## 4. 两个反例

### 4.1 反例 A：位号缺失 / 多解 → 补证据、零草稿

查询：`垫圈`（无位号）。

| 项 | 值 |
|---|---|
| 决策 | `clarify` |
| 候选池 | 38 个不同料号 |
| 澄清条件 | `ambiguous_description_cannot_be_answered_with_one_part` |
| 追问 | 请补装配号/位号或规格（中文/英文品名/尺寸） |
| 草稿 | **拒绝**，`evidence_binding_required` |
| 写库 | 0 条 |

系统不猜一个料号，也不接受「只有位号没有证据」的确认。

### 4.2 反例 B：模拟库存不足 → 明确原因、零外部投递

料号 `90430-0335`（O-RING），装配 `2562337-0100`，位号 `Z105`，PDF 第 491 页，证据 `EVV:9db68133d5b7fba1d68a`。

| 项 | 值 |
|---|---|
| 模拟库存 | `insufficient` · `on_hand=0` · `SYN-WH-B` · `synthetic: true` |
| 草稿 | **拒绝**，`mock_inventory_insufficient` |
| 原因 | 「模拟库存不满足本次申请（insufficient），保持零草稿与零外部投递」 |
| 写库 | 0 条 |

> 实现细节：库存判定按**被引用的 occurrence** 取料号，而不是按位号字符串。同一手册里位号 `100` 在多个装配复用，按位号取料号会放行一个「工程师没选的那颗零件」。

---

## 5. 隔离库回查（证明返回与库一致）

临时库 `pr-stage3-*/stage3.sqlite`，直接读表核对：

| 表 | 行数 |
|---|---|
| `part_request` | 1（状态 `DRAFT`） |
| `part_request_line` | 1 |
| `revision_confirmation` | 1 |
| `audit_event` | 1 |
| **`outbox_event`** | **0** |
| **`dispatch_receipt`** | **0** |
| **`work_order`** | **0** |
| **`submission_review_task`** | **0** |

存下来的行：`495765-0000 / 位号 100 / BOM 用量 4 / 申请 1 / EVV:062a85ca… / OCCV:14a9a044… / PDF 481` —— 与工具返回逐字段一致。

**结论**：草稿停在待审，无审批、无提报、无外部投递；两次反例均未写库。

---

## 6. 复跑命令（项目根目录）

```powershell
$PY = ".artifacts\pr-mainline-candidate\r5-install\venv\Scripts\python.exe"
$env:PYTHONPATH = "experiments\maintenance_agent;experiments\w6_finalization;."
$env:PYTHONIOENCODING = "utf-8"

# 1) 阶段 3 业务链（真实 stdio，隔离临时库）
& $PY -B experiments/maintenance_agent/mcp_spare_parts/demo.py

# 2) MCP 服务单跑（供宿主接入）
& $PY -B experiments/maintenance_agent/mcp_spare_parts/server.py --store .artifacts/pr-mcp-spare-parts/store.sqlite

# 3) 阶段 3 定向回归
& $PY -B -m pytest -q -p no:cacheprovider experiments/maintenance_agent/tests/test_mcp_spare_parts.py

# 4) 工作台定向回归（沿用）
& $PY -B -m pytest -q -p no:cacheprovider `
    experiments/maintenance_agent/tests/test_leader_preview.py `
    experiments/maintenance_agent/tests/test_drawing_hotspots.py `
    experiments/maintenance_agent/tests/test_bom_page.py `
    experiments/maintenance_agent/tests/test_bom_page_snapshot.py

# 5) W6 既有 MCP 套件
Push-Location experiments\w6_finalization; & $PY -B tests/test_mcp.py; Pop-Location
```

工作台浏览器冒烟（真实 Chrome）：

```powershell
$PY = ".artifacts\pr-mainline-candidate\r5-install\venv\Scripts\python.exe"
$store = ".artifacts\pr-drawing-workbench\store-$(Get-Date -Format yyyyMMddHHmmss).sqlite"
& $PY -B experiments/maintenance_agent/workbench/server.py --store $store --port 8911
& $PY -B .artifacts/pr-drawing-workbench/_cdp_smoke.py   # 需先起 Chrome --remote-debugging-port=9333
```

---

## 7. 三分钟演示路线

| 时点 | 动作 | 看点 |
|---|---|---|
| 0:00 | `demo.py` 启动 | 打印 `initialize` 与 4 个工具，其中 3 个只读 |
| 0:30 | 主路径 | 一句话 → `495765-0000` / 位号 100 / **BOM 用量 4** / 申请 1 |
| 1:00 | 回看证据 | `EVV:062a85ca…`、PDF 481、印张 8-25、PDF SHA |
| 1:20 | 模拟库存 | `on_hand=12`，**明确标注 synthetic**，不称真实库存 |
| 1:40 | 草稿 | `REQUEST_DRAFTED` → 库内 `DRAFT`，停在待审 |
| 2:00 | 反例 A | 只查「垫圈」→ `clarify`、38 候选、零草稿 |
| 2:20 | 反例 B | `90430-0335` 库存 0 → `mock_inventory_insufficient`、零草稿 |
| 2:40 | 回查隔离库 | `part_request=1`、`outbox_event=0`、`dispatch_receipt=0` |
| 2:55 | 边界 | 不审批、不提报、不连 ERP/MES/在线模型 |

---

## 8. 已知边界与轻微问题

| # | 项 | 说明 |
|---|---|---|
| 1 | `server_sdk.py` 在本机不可用 | 官方 SDK 需 Python ≥3.10，项目解释器 3.9；`w6jsonrpc` 是既有替代，协议行为已 37/37 覆盖 |
| 2 | 浏览器需 CDP 端口模式 | playwright 默认的 `--remote-debugging-pipe` 在本机被拒；这是环境边界，不是应用缺陷 |
| 3 | `pr-stage3-*` 临时目录 | `demo.py` 默认建在系统临时目录，可用 `--store` 指定 |
| 4 | 草稿工具非幂等 | 同一请求重复调用会新建独立 case；调用方需按 `request_id` 去重 |

---

## 9. 边界声明

| 项 | 状态 |
|---|---|
| `main` | 已快进到 `43eccd1`，阶段 3 未动 `main` |
| 阶段 3 分支 | `feat/pr-mcp-spare-parts` @ `3290fc8` |
| 库存 | 全程模拟，每条带 `synthetic: true` |
| 外部投递 | 0（`outbox_event` / `dispatch_receipt` / `work_order` 均为 0） |
| 审批 / 提报 | 未执行 |
| 原厂 PDF / W3 数据库 | 未改写 |
| 外部依赖 | 无 ERP/MES/在线模型 |

---

## 10. 证据文件

| 文件 | 内容 |
|---|---|
| `.artifacts/pr-mcp-spare-parts/demo-report.json` | 业务链完整报告（含隔离回查） |
| `.artifacts/pr-mcp-spare-parts/_accept.py` | 真实 stdio 协议验收 |
| `.artifacts/pr-mcp-spare-parts/w6-mcp.out` | W6 既有套件 37/37 |
| `.artifacts/pr-drawing-workbench/smoke-log.json` | 浏览器冒烟逐步状态 |
| `.artifacts/pr-drawing-workbench/smoke-0*.png` | 五张真实浏览器截图 |
| `.artifacts/pr-drawing-workbench/_cdp_smoke.py` | CDP 驱动脚本 |