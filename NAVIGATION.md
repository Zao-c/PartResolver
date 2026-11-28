# PartResolver — 仓库导航

> **工作目录：`D:/work/AI-Development/PartResolver`。** 旧文档里的 `D:/work/Tetra Pak Project` 已失效，以本文为准。
> 这个文件只做一件事：**告诉你每个目录 / 文件是干什么的、要不要看**。

| 你想 | 去哪里 |
|---|---|
| 先把东西跑起来 | [README.md](README.md#run-it) |
| 按阶段理解项目（0–5） | [docs/PROJECT-STAGES.md](docs/PROJECT-STAGES.md) |
| 按轮次查研发与验收（R01–R10） | [reports/MAINTENANCE-ROUNDS.md](reports/MAINTENANCE-ROUNDS.md) |
| 系统学习 | [docs/stage-journey/README-从这里开始.md](docs/stage-journey/README-从这里开始.md) |
| 50 个实验阶段速查 | [experiments/README.md](experiments/README.md) |

---

## 1. 先说清四个同名 / 易混的东西

这是本仓库最容易走错的地方。**它们都叫 “partresolver”，但不是同一个东西。**

| 名字 | 位置 | 是什么 | 现在还用吗 |
|---|---|---|---|
| **维护 Agent 的 `partresolver`** | [experiments/maintenance_agent/partresolver/](experiments/maintenance_agent/partresolver/) | 当前主线的业务实现（17 个模块：检索、证据、BOM、出单、审批、投递） | **用。这是唯一现行主线** |
| **早期 `src/partresolver`** | [src/partresolver/](src/partresolver/) | 最早的公开数据审计与 BM25 基线库（`__init__.py` 只有一句 docstring） | 不用。历史用途 |
| **`prcore` 适配层** | [prcore/](prcore/) | 把 11 层实验继承链（D-003→…→T-21）收敛成显式 stage 的包；**不改 `experiments/`** | 半用。`prcore/http/api.py` 是 D-003 服务，`prcore/server/app.py` 是 T-4 服务 |
| **D-003 后端** | [experiments/d_003/](experiments/d_003/) | 统一联合库 + `d003/service.py`，被 `prcore` 导入使用 | 用（数据与规则） |
| **T-4.1 旧候选演示** | [experiments/t_004_1/](experiments/t_004_1/) | 上一代可运行演示（原生 JS 前端 + PowerShell 启停） | 可运行，但**已被 R09 工作台取代** |

**一句话**：想看现在的产品，去 `experiments/maintenance_agent/`；想看历史演进，去 `experiments/`；`src/` 和 `scripts/` 是更早的起点。

---

## 2. 根目录逐项说明

### 2.1 现行主线（值得关注）

| 项 | 是什么 | 要不要看 |
|---|---|---|
| [experiments/maintenance_agent/](experiments/maintenance_agent/README.md) | **维修 Agent 唯一工程目录**（CLI + 工作台 + 评测） | **从这里开始读代码** |
| [docs/PROJECT-STAGES.md](docs/PROJECT-STAGES.md) | 阶段 0–5 地图 | **建议** |
| [reports/MAINTENANCE-ROUNDS.md](reports/MAINTENANCE-ROUNDS.md) | R01–R10 轮次索引 | 查验收时看 |
| [docs/stage-journey/](docs/stage-journey/README-从这里开始.md) | 项目学习导读（20 份） | **强烈建议** |
| [docs/learning_notes/](docs/learning_notes/README-从这里开始学习.md) | 早期 11 篇算法学习手册 | 算法深挖时看 |
| [experiments/](experiments/) | 137 个条目：50 个阶段 + 维护轮次 + 评测 | 看 [索引](experiments/README.md) |

### 2.2 数据与源文件（不可移动）

| 项 | 是什么 | 能否移动 |
|---|---|---|
| [data/private/tetrapak/raw/](data/private/tetrapak/) | **工业源 PDF 原件**：`TP-A1-SPC-85603-0106.pdf`（26 MB / 617 页）、`TP-A1-EM-85602-0105.pdf`（16 MB） | **不能**，现役按路径读取 |
| `data/private/tetrapak/legacy-root-copies/` | 根目录旧副本（`A1-SPC.pdf` / `A1-EM.pdf`），SHA 与原件一致，仅作本地回退 | 本地保留，不参与运行 |
| [datatetra/](datatetra/)（约 277 MB） | 8 份工业 PDF（其他设备） | **不能**，未被当前索引使用 |
| [data/](data/) | 数据目录（raw / private / processed） | **不能**，gitignore 保护 |

> **根目录已不再放 PDF**（PR-STRUCTURE-03）。`A1-SPC.pdf` / `A1-EM.pdf` 两个旧路径已不存在，
> 所有现役入口改读 `data/private/tetrapak/raw/` 下的同哈希原件。历史报告里的根目录路径属记录，不据此运行。

### 2.3 配置与凭证（gitignore 保护）

| 项 | 是什么 |
|---|---|
| `apikey.txt` / `API_KEY/` | 本地测试凭证，**不入 git** |
| `pyproject.toml` / `uv.lock` / `requirements-tetra.txt` | 依赖声明 |
| `.mcp.json` | MCP 服务端配置，**仍指向旧绝对路径 `D:/work/Tetra Pak Project/...`，未在本轮重跑** |
| `tetrapak-code.code-workspace` | VSCode 工作区 |

### 2.4 规程与说明

| 项 | 是什么 |
|---|---|
| [AGENTS.md](AGENTS.md) | 本目录守门规则 |
| [PARTRESOLVER-DSH-TASK.md](PARTRESOLVER-DSH-TASK.md) | 任务与进度表（含 R01–R10 状态） |
| [PARTRESOLVER-DSH-STRUCTURE-TASK.md](PARTRESOLVER-DSH-STRUCTURE-TASK.md) | 本次结构整理任务书 |
| [PARTRESOLVER-INTERVIEW-TECH-STACK.md](docs/career/PARTRESOLVER-INTERVIEW-TECH-STACK.md) | 面试技术栈与掌握标准 |

### 2.5 历史遗留（可忽略，但别删）

| 项 | 是什么 | 建议 |
|---|---|---|
| `src/` `scripts/` `tests/` `tests_w1/` | 早期审计与 BM25 代码 | 历史用途，有代码引用，别动 |
| [docs/logs/](docs/logs/) | 早期阶段日志 | 学完 stage-journey 再看 |
| [docs/reports/](docs/reports/) [docs/learning/](docs/learning/) | 零散报告与 walkthrough | 低优先 |
| [docs/private/](docs/private/) | 私有数据说明 | 勿动 |
| `reports/w1/` | W1 阶段材料（基线审计、坏例、版本矩阵、证据卡） | 历史 |
| [reports/PARTRESOLVER-PROJECT-DOSSIER.md](reports/PARTRESOLVER-PROJECT-DOSSIER.md) | 项目档案汇总 | 需要全貌时看 |

> 旧导航提到的 `PartResolver 两周启动包/` 目录 **已不存在**（实测 MISSING），只剩历史说明。

---

## 3. `experiments/` 内部结构

实际 **111 个条目**（PR-STRUCTURE-02 后 115；先归档 7 个，L2 又把其中 3 个恢复原位）。**历史轮次报告与部分早期纯文档已迁出到 `reports/`**，`experiments/` 只留仍在用的实验与现役源码。

```text
experiments/                       111 项
├── README.md                  ← 50 个历史阶段速查
│
├──【第一类】历史阶段（多数只读）
│   ├── baseline/ spec_constraints/ spec_constraints_v2/   ← L2 恢复原位（测试依赖）
│   ├── r1_* r2_* app_* prex                      排序实验
│   ├── b_001 ~ b_006/                         图纸解析（b_002/b_005/b_006 冻结）
│   ├── d_001 ~ d_009/                         数据地基与决策（d_003/d_004 冻结）
│   ├── t_001 ~ t_004_1/                       集成与产品化
│   ├── eval_001 ~ eval_005/                   评测实验
│   └── sys_001/ w1_probes/                    旁支
│
├──【第二类】维护 Agent（现行主线 · 只留可执行部分）
│   ├── maintenance_agent/                     ← 唯一工程目录（可运行）
│   ├── maintenance_agent_phase1/              第 1 阶段审计（只读）
│   ├── pr_maintenance_r01/ r02 后的原始交付   仍在原位的可执行入口
│   └── pr_maintenance_r08_*/ r09*/ r10*/      未迁的验收工具与冻结输入
│
└──【第三类】旁支业务线
    ├── w2_partrequest/ w3_document_versioning/
    ├── w4_change_impact/ w5_business_evaluation/
    ├── w6_finalization/ w7_llm_agent/
    └── pr_pdf_leader/ pr_pdf_hotspot_integration/
```

### 本轮（PR-PRODUCT-BASELINE）追加归档

| 原位置 | 新位置 | 性质 |
|---|---|---|
| `experiments/code_review_2026_11_21/` | `reports/archive/experiments/code_review_2026_11_21/` | 纯证据 |
| `experiments/pr_maintenance_r08_rework6/` | `reports/maintenance-rounds/R08/` | 纯证据 |
| `experiments/pr_maintenance_r10_rework/` | `reports/maintenance-rounds/R10/` | 纯证据 |
| `experiments/pr_maintenance_r10_rework2/` | `reports/maintenance-rounds/R10/` | 纯证据 |

**L2 恢复说明**：`baseline`、`spec_constraints`、`spec_constraints_v2` 三组曾被归档，但
`tests/test_retrieval.py`、`tests/test_specifications.py`、`tests/test_specifications_v2.py`
仍按 `experiments/<name>/` 读取，归档后 7 条定向测试报 `FileNotFoundError`。
L2 已恢复原位（21 个文件字节一致），复跑 75 passed。**其余 4 组归档保留。**

`experiments/pr_maintenance_r01/` **保留原位**：`partresolver/config.py:31` 把它作为 `ROUND_DIR` 常量引用（环境输出）。

### 已迁出的历史轮次报告

22 个纯文档目录已移到 [reports/maintenance-rounds/](reports/maintenance-rounds/)，按轮次分组：

```text
reports/maintenance-rounds/
├── R01-R02/  4 个目录（acceptance5、rework3/4/5）
├── R02/      2 个目录（原交付、rework）
├── R03/      3 个目录（acceptance3、rework、rework2）
├── R04/      10 个目录（acceptance9、rework2~7/9/10/11）
├── R05/      1 个目录（acceptance）
├── R06/      1 个目录（acceptance）
└── R07/      1 个目录（原交付 R07-REPORT 等）
```

迁出的都是**只含 Markdown / JSON / TXT** 的证据目录。**带可执行脚本、冻结输入或 SQLite 的轮次目录按原运行路径保留在 `experiments/`**，因为脚本里有相对路径依赖。
完整迁移清单与回滚方式见 [PR-STRUCTURE-02 交接](reports/PR-STRUCTURE-02-DSH-HANDOFF.md)。

### 冻结区（不得修改）

[experiments/eval_005/verify_freeze.py](experiments/eval_005/verify_freeze.py) 会校验以下目录的文件 mtime：

| 目录 | 说明 |
|---|---|
| `experiments/b_002/` | 图纸标号对齐与引线定位 |
| `experiments/b_005/` | 旧引线算法回放基准 |
| `experiments/b_006/` | 算法工程收口 |
| `experiments/d_003/` | 统一联合库（数据地基） |
| `experiments/d_004/` | 本地 Web 前端起点 |

**⚠ 执行注意**：这个校验器默认把结果写回 `experiments/eval_005/artifacts/eval005_freeze.json`，会覆盖历史 JSON。
复跑时必须把 `ART` 重定向到临时目录（本次做法见 [HANDOFF](reports/PR-STRUCTURE-01-DSH-HANDOFF.md#4-受保护资产与校验范围)）。

---

## 4. 想跑起来（5 分钟）

见 [README.md 第一节](README.md#run-it)。两句话版：

```powershell
# CLI
cd 'D:/work/AI-Development/PartResolver'
python -B experiments/maintenance_agent/run.py anchors

# 工作台（必须显式给 --store，用新临时库）
cd 'D:/work/AI-Development/PartResolver/experiments/maintenance_agent'
python -B -m workbench.server --store "D:/work/AI-Development/PartResolver/.tmp-workbench.sqlite" --port 8765
```

### 旧演示（T-4.1）的已知前提与阻断

`experiments/t_004_1/` 的 PowerShell 一键启停仍然存在（[start-demo.ps1](experiments/t_004_1/scripts/start-demo.ps1) / [stop-demo.ps1](experiments/t_004_1/scripts/stop-demo.ps1)），但：

| 项 | 状态 |
|---|---|
| 端口 | 旧文档用 `18990`，需自行确认未被占用 |
| 健康检查 | 旧文档写 `/health`；**现行工作台是 `/api/health`，旧演示需实跑确认**（本次未重跑旧演示） |
| 绝对路径 | 脚本与 `prcore/server/app.py` 默认根目录取自 `ROOT`，旧文档写的 `D:/work/Tetra Pak Project` 已失效 |
| 结论 | 保留可用，但**产品主线已迁到 `experiments/maintenance_agent/`** |

---

## 5. 根目录职责边界

| 位置 | 职责 | 谁维护 |
|---|---|---|
| 根目录 | 任务书、导航、阶段与轮次索引 | 本稳定线 |
| `experiments/maintenance_agent/` | 产品代码（唯一） | 本稳定线 |
| `prcore/` | 11 层收敛适配层 | 历史，只读参考 |
| `experiments/pr_maintenance_*/` | 各轮报告与证据 | 按轮追加，不改旧内容 |
| `reports/` | 跨轮索引与项目档案 | 本稳定线 |
| `docs/` | 阶段地图、学习导读、历史报告 | 本稳定线 |

> 研发线 `PartResolver-codex/` 由 Codex 负责，稳定线不越过它（见 [AGENTS.md](AGENTS.md)）。

---

## 6. 为什么这个仓库看起来还是乱（诚实回答）

| 现状 | 数量 | 评价 |
|---|---|---|
| `experiments/` 条目 | 137 | 三类混放，靠 `experiments/README.md` + 本文件 + 轮次索引导航 |
| Markdown 文档 | 700+ | 多，但已有面向读者的入口层 |
| 重复 README | 37+ | 流程要求（每阶段四项交付）产生的 |

**根本原因不是文件多，是缺“面向读者”的入口层。** 本次结构整理补的就是这层：

1. 根目录 → [README.md](README.md)（能跑的命令）
2. 阶段 → [docs/PROJECT-STAGES.md](docs/PROJECT-STAGES.md)
3. 轮次 → [reports/MAINTENANCE-ROUNDS.md](reports/MAINTENANCE-ROUNDS.md)
4. 目录 → 本文件

**文件本身没有大搬家**：冻结区 + 代码引用 + 服务路径依赖，移动风险大于收益。
若要物理调整（例如把早期 TASK 系列整体移到 `archive/`），需同步改代码引用并重跑校验，另立一轮并先获批准。
