# PartResolver

[![CI](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![React + TypeScript](https://img.shields.io/badge/Frontend-React%20%2B%20TypeScript-61DAFB?logo=react&logoColor=black)
![Ruff](https://img.shields.io/badge/Lint-Ruff-261230?logo=ruff&logoColor=white)

[架构说明](docs/ARCHITECTURE.md) · [安全与边界](docs/SECURITY.md)

**面向工业设备维修与备件采购的企业级跨文档审查、多模态解析与受控 ChatBI 平台**。
系统围绕「**确定性证据优先、宁可拒答也不错指或越权写入**」设计，打通口语化查件、多版本 BOM 与图纸核对、Excel 料表跨文档审表、受控 SQL 问数，以及带并发防超卖与双人职责分离（SoD）的申请审批闭环。

---

## 系统架构

```mermaid
flowchart LR
    UI[工业 CAD 工作台<br/>React + TypeScript] --> GW[HTTP Gateway<br/>/api/health · /api/ready · 脱敏观测账本]
    GW --> RT[三级分级模型路由<br/>Tier 0 规则 → Tier 1 Flash → Tier 2 Pro]
    GW --> AD[薄门面业务适配层<br/>Retrieval · Requests · Audit/Assets]
    AD --> RET[七阶段确定性检索管线<br/>OOD 归一化 · 跨装配行身份 · 证据门禁]
    AD --> BI[受控 ChatBI & GroundedRAG<br/>sqlglot AST 改写 · 原文偏移引文核验]
    AD --> TX[(SQLite 持久化事务底座<br/>BEGIN IMMEDIATE 库存预留 · SoD · 热备)]
```

---

## 核心工程能力

- **三级分级模型路由与控本账本**：明确料号/唯一装配位号走本地确定性规则（Tier 0，0 Token），单意图口语走轻量模型（Tier 1），跨版次/多位号歧义或 Schema 失败自动升级旗舰模型（Tier 2）。模型仅输出可枚举意图，**确认落库持锁路径严格零模型调用**；文本、ChatBI、视觉三通道共用统一出站准入门禁。
- **多模态几何路由校准与跨文档审表**：针对 617 页混排工业手册，结合长正交线网格拓扑、Bézier 曲线面积与有界路径抽样消除高密度矢量装配图误判；支持采购 Excel 料表与原厂 BOM 证据库双向溯源比对，库外无依据料号显式标记拒答。
- **受控 ChatBI 沙箱与 GroundedRAG**：业务指标与允许 `JOIN` 关系外置为语义层，经 `sqlglot` AST 强制只读 `SELECT`、逐表注入范围过滤、钳制 `LIMIT ≤ 100` 并执行 `EXPLAIN QUERY PLAN` 干跑预检；技术文档问答强制核验字符级原文引文，无依据直接返回 `insufficient_evidence`。
- **QLoRA 轨迹蒸馏与 OOD 双护栏**：基于确定性校验器拒绝采样沉淀 2,200 条黄金多轮轨迹并完成 Qwen2.5-7B 4-bit QLoRA 消融；独立 `query_guard` 模块实现现场错字/空格/全角无损归一化与模型 JSON 有限修复。
- **交易一致性与准生产可靠性**：独立持久化库存预留表（`BEGIN IMMEDIATE` 同事务扣减、撤回/驳回统一终态释放防并发超卖）；后端硬门禁双人职责分离（`PR_REQUIRE_SOD=1` 禁自审/自驳回）；异步 PDF 解析支持锁冲突有限退避与孤儿任务自愈；提供 `sqlite3.Connection.backup()` 在线热备与空目录还原校验工具。

---

## 实测基准

| 评估维度 | 对照基线 | 最终实测结果 | 详细报告 |
| --- | --- | --- | --- |
| **三级路由控本（30 条 HTTP）** | 全量旗舰模型（30/30） | 30/30 通过；Token **↓39.4%**，单次成本 **↓50.5%**，P95 延迟 **↓12.6%** | [routing.py](backend/runtime/routing.py) |
| **617 页手册几何路由消歧** | 原始规则：116 页误判 | 工程图误判 **116 → 5 页（↓95.7%）**；VLM 降级候选 **↓36.9%** | [P2-MULTI-MACHINE-ROUTER.md](reports/P2-MULTI-MACHINE-ROUTER.md) |
| **受控 ChatBI & GroundedRAG** | 无沙箱自由 SQL / 无偏移核验 | ChatBI **12/12 聚合通过 + 8/8 攻击拦截**；GroundedRAG **8/8 命中（29 引文）+ 4/4 拒答** | [run_p3_chatbi_eval.py](backend/evaluation/run_p3_chatbi_eval.py) |
| **MuddleBench 配对多轮澄清** | 旧规则过度澄清 100% | 过度澄清率 **100% → 0%**，提前抢写率 **0%**（12/12 成对通过） | [run_p35_muddlebench_eval.py](backend/evaluation/run_p35_muddlebench_eval.py) |
| **Qwen2.5-7B QLoRA 蒸馏（200 条留出）** | Base + Full-Schema Prompt (Guarded)：Schema 46.5%、意图 74.5%、拒答 0% | QLoRA V2：Schema **100.0%**、意图 **100.0%**、应拒答 **95.0%**、无法解析 **0** | [c1_v2_report.md](data/distill/c1_v2_results/c1_v2_report.md) |
| **OOD 口语/错字端到端（20 题）** | Raw 直连真后端：13/20（65.0%） | Guarded 护栏 + 真后端：**20/20（100.0%）**，平均延迟 **39.48 ms** | [query_guard.py](backend/partresolver/query_guard.py) |
| **全栈工程质量与并发验证** | CI 仅覆盖 37 项；`adapters.py` 1,951 行 | 公开回归 **290/290 全绿**、`ruff` **0 报错**；并发防超卖 **1 成 1 拒**；`adapters.py` 精简为 **118 行薄门面** | [ci.yml](.github/workflows/ci.yml) |

---

## 快速启动

### 1. 安装依赖与运行公开评测（无需外部密钥或授权图册）

以下命令复现 CI 的 Python 3.11 / Linux x86_64 依赖版本。其他平台可从仓库根目录运行 `python -m pip install -e ".[dev]"`，由 pip 选择兼容版本。产品运行依赖与测试配置统一定义在根目录 `pyproject.toml`；可选 PostgreSQL 检查点使用 `.[postgres]`。历史 PDF 抽取实验继续使用独立的 `requirements-tetra.txt`。

```bash
git clone https://github.com/Zao-c/PartResolver.git
cd PartResolver
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: .\.venv\Scripts\activate
python -m pip install -c constraints-ci-py311.txt -e ".[dev]"

# 运行静态检查、全量公开回归与三大合成评测
python -m ruff check backend/
python -m pytest backend/tests -m "not authorized_data" -q
python backend/evaluation/run_p3_chatbi_eval.py
python backend/evaluation/run_p3_groundedrag_eval.py
python backend/evaluation/run_p35_muddlebench_eval.py
```

**安装交付范围：**完整工作台、公开演示数据、W6 兼容模块与授权资料路径使用源码仓库布局，请保留 checkout 并使用上述 editable install。CI 另外构建 wheel，在仓库外的独立虚拟环境安装并验证 ChatBI 核心（调用者提供 SQLite 快照），包括语义资源读取、角色范围过滤及拒绝越权查询。此 wheel 验收范围为 ChatBI 核心；完整工作台的独立安装包属于后续交付工作。

### 2. 启动本地工作台（前后端一体化）

```bash
npm --prefix frontend ci && npm --prefix frontend run build
python -c "from pathlib import Path; Path('.artifacts/runtime').mkdir(parents=True, exist_ok=True)"
python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/business.sqlite --port 8765
```

公开模式下，受控问数与选型、文档导入可使用仓内合成数据；采购审表另提供独立原创合成证据库，旧备件检索及维修申请仍需要已登记的 W3 证据库。`/api/ready` 的 `capabilities.catalogue_file_available` 单独提示目录文件可用性（文件存在且可读，授权与内容核验仍在实际业务入口执行）。

顶栏的「本地演示 / Synthetic Demo Principal」与身份切换器只模拟角色权限，**不替代生产登录与鉴权**；服务默认只监听 `127.0.0.1`，绑定非回环地址须显式加 `--allow-non-loopback`。

可选：设置环境变量 `PR_MODEL_PROVIDER=openai_compat` 并在本地已忽略的 `API_KEY/gemini_aistudio.json` 中配置 `api_key` / `base_url` / `model`，即可切换至任意 OpenAI 兼容模型端点（如 Google AI Studio `gemini-3.5-flash-lite`）。

演示默认 `PR_REQUIRE_SOD=0`，即单工程师可自审自批，便于本地跑通全流程。要看到真实的双人职责分离（禁自审、禁自驳回），推荐按下面方式启动：

```bash
# Linux / macOS
PR_REQUIRE_SOD=1 python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/business.sqlite --port 8765

# Windows PowerShell
$env:PR_REQUIRE_SOD = "1"; python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/business.sqlite --port 8765
```

---

## 项目结构

```text
PartResolver/
├── backend/
│   ├── partresolver/       # 七阶段检索、query_guard、SQL 沙箱、GroundedRAG、库存预留、审批与导入
│   ├── runtime/            # LangGraph 工作流、三级路由、模型适配与出站门禁、可观测性账本
│   ├── workbench/          # HTTP 服务、118 行薄门面 adapters.py 及 3 个平铺子模块
│   ├── mcp_spare_parts/    # 备件检索与审图 MCP 服务端
│   ├── evaluation/         # ChatBI、GroundedRAG、MuddleBench、OOD 与路由 A/B 评测集
│   └── tests/              # 290 项公开回归测试与 @authorized_data 分层隔离套件
├── frontend/               # React + TypeScript + Ant Design 工业 CAD 精密工作台
├── data/distill/           # 匿名化合成蒸馏轨迹（900xxxx-xxxx）、QLoRA 配置与消融结果
├── scripts/                # 蒸馏准备与 SQLite 在线热备还原演练工具
└── reports/                # 各核心模块 A/B 实测与架构交接报告
```

---

## 数据合规与边界声明

- 本公开仓库**不包含任何第三方原厂 PDF 手册、专有 BOM 索引或真实 API 密钥**；仓内仅提供脱敏合成业务数据、匿名化蒸馏样本（`900xxxx-xxxx` 合成号段）与可复现公开评测集。
- 涉及原厂授权图册的测试已通过 `@pytest.mark.authorized_data` 严格分层，在无私有语料环境下显式退出而不静默跳过。
- 工作台默认使用本地 SQLite、模拟库存快照（叠加本地事务级预留）与模拟工单接收方，未对接外部 ERP 系统。


### 原创合成采购审表（公开可运行）

完成上述依赖安装及前端构建后：

```bash
python -m partresolver.synthetic_catalogue
PR_AUDIT_CATALOGUE=synthetic python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/business.sqlite --port 8765
```

PowerShell 使用 `$env:PR_AUDIT_CATALOGUE = "synthetic"` 后执行启动命令。生成器在 `.artifacts/synthetic-audit-v1/` 新建完整资料包，已有目标目录将被保留。进入「跨文档审表」，选择 SYN-PUMP、SYN-VALVE 或 SYN-CONVEYOR，加载对应原创演示料表并打开 PDF 依据。三个目录各有 A/B 两版，共 30 页原创 BOM PDF，500 条当前 BOM、500 条历史 BOM、1,000 条采购记录与 100 条植入异常（`truth.json`）。另有 500 条库存、50 条计划工单样本，供后续领域接入。合成模式与授权 W3 模式显式分离，所有数据均为模拟，仅用于演示与测试。
