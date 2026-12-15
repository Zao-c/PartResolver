# PartResolver

**工业跨文档审查与受控 ChatBI Agent · 校企合作研究 / 可运行 MVP**

[![CI](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%20CI-3776AB?logo=python&logoColor=white)
![React](https://img.shields.io/badge/React-TypeScript-61DAFB?logo=react&logoColor=black)

PyMuPDF · sqlglot · Hybrid RAG · LangGraph · Qwen2.5-7B QLoRA · React

面向工业维修与备件采购，将采购 Excel、不同版次的 BOM 与 PDF 原文关联，自动发现料号、规格及版次异常，并提供带原文证据的问答和受控 SQL 查询。设计重点是证据身份、权限范围、模型路由与可复现评测。

[快速体验](#快速体验) · [3 分钟演示指南](docs/DEMO.md) · [实验成果与复现](docs/BENCHMARKS.md) · [技术架构](docs/ARCHITECTURE.md)

## 核心成果

| 研究与工程能力 | 实验结果（指定测试集） |
| --- | --- |
| 千行跨文档采购审表 | 1,000 行 / 3 Sheet / 180 条植入异常；同机墙钟 28.523 s → 17.607 s（下降 38.27%） |
| QLoRA 四臂消融 | 200 条留出集，Schema 46.5% → 100%；意图 74.5% → 100%；严格工具参数 54% → 83.5% |
| 拒答及拒答码 | QLoRA V2 199/200；应拒答子集 19/20 |
| 公开 ChatBI 安全评测 | 12 条正向聚合 / 8 条越权与攻击样本，CI 验证 |
| 原创公开演示资料 | 三种设备目录、30 页 PDF、1,000 条采购记录、100 条植入异常 |

实验口径、历史结果、复现条件及局限见 [BENCHMARKS.md](docs/BENCHMARKS.md)。上述结果对应具体样本和实验版本；授权语料研究与公开合成演示分别验收。

## 可以体验什么？

| 场景 | 操作与可见结果 |
| --- | --- |
| 跨文档审表 | 选择 SYN-PUMP / B / PUMP-STD → 加载 400 行演示 Excel → 查看 40 条异常 → 打开原创 PDF 依据 |
| 受控 ChatBI | 点击 BOM 关联库存 → 查看结果及 AST 改写 SQL → 点击越权拦截 → 查看拒答码 |
| GroundedRAG | 查询设备选型 → 展示 PDF 页码、Excel 行号和原文引用 → 无依据场景展示拒答 |
| 资料导入 | 上传自有 PDF → 异步解析 → 核对候选 BOM 与原页 |
| 维修申请（授权资料模式） | 查件、位号澄清、审图、申请、审批与模拟工单回执 |

**运行截图：** [GitHub Actions](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml) 中通过公开浏览器测试的运行提供 `portfolio-screenshots` artifact。其内容为原创合成审表、ChatBI 查询与拒答、GroundedRAG 的真实浏览器截图。采集和演示步骤见 [DEMO.md](docs/DEMO.md)。

## 快速体验

推荐 Python 3.11、Node.js 20，以下使用 Linux/macOS shell。公开演示使用本地合成数据与离线规则，适合在新检出中体验。

```bash
git clone https://github.com/Zao-c/PartResolver.git
cd PartResolver
python -m venv .venv
source .venv/bin/activate
python -m pip install -c constraints-ci-py311.txt -e ".[dev]"
npm --prefix frontend ci
npm --prefix frontend run build
python -m partresolver.synthetic_catalogue
python -c "from pathlib import Path; Path('.artifacts/runtime').mkdir(parents=True, exist_ok=True)"
PR_OFFLINE_ONLY=1 PR_AUDIT_CATALOGUE=synthetic python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/portfolio.sqlite --port 8765
```

打开 **http://127.0.0.1:8765/cross-document-audit**，或访问 [受控问数与选型](http://127.0.0.1:8765/controlled-questions)。

Windows PowerShell 使用 `.\.venv\Scripts\Activate.ps1` 激活环境，设置 `$env:PR_OFFLINE_ONLY = "1"` 与 `$env:PR_AUDIT_CATALOGUE = "synthetic"` 后执行同一条 Python 服务启动命令。其他平台可使用 `python -m pip install -e ".[dev]"` 选择兼容依赖。

公开评测（独立于运行中的工作台）：

```bash
python -m pytest backend/tests -m "not authorized_data" -q
python backend/evaluation/run_p3_chatbi_eval.py
python backend/evaluation/run_p3_groundedrag_eval.py
python backend/evaluation/run_p35_muddlebench_eval.py
```

## 技术架构

```mermaid
flowchart LR
    UI[React 工程工作台] --> API[HTTP API]
    API --> A[采购审表与证据检索]
    API --> B[受控 ChatBI / GroundedRAG]
    API --> C[维修 Agent 工作流]
    A --> DB[(SQLite 证据与业务库)]
    B --> DB
    C --> R[规则 / 轻量模型 / 旗舰模型]
    C --> DB
    R --> G[Schema 校验与出站门禁]
```

- 文档解析：PyMuPDF 几何特征与页面路由、Excel 多 Sheet 解析、版本与原页证据绑定。
- Agent：确定性检索、位号澄清、分级模型路由、显式确认和事务写入。
- ChatBI：语义层、sqlglot AST 只读校验、逐表范围过滤、JOIN 白名单、LIMIT 与 EXPLAIN 预检。
- GroundedRAG：字符偏移引文核验，证据不足时返回明确拒答。
- 模型实验：Qwen2.5-7B 4-bit QLoRA，训练配置、留出集消融、工具参数与拒答指标。

| 代码入口 | 内容 |
| --- | --- |
| [backend/partresolver](backend/partresolver) | 检索、审表、ChatBI、证据、业务事务 |
| [backend/runtime](backend/runtime) | Agent 工作流、模型路由与观测 |
| [backend/evaluation](backend/evaluation) | 评测与公开样本 |
| [frontend](frontend) | React + TypeScript 工程工作台与浏览器测试 |
| [data/distill](data/distill) | 匿名化蒸馏轨迹、训练配置与评测报告 |
| [reports](reports) | 历史实验与基准报告 |

## 数据与演示边界

公开仓库使用原创合成资料、匿名化训练样本和公开评测；授权原厂 PDF、专有 W3 索引、模型密钥及本地研究产物由持有授权者保管。合成审表、受控问数与选型可独立运行；完整备件检索及维修申请使用另行登记的授权资料。角色切换属于本地权限模拟，工单为模拟投递，真实 ERP 与生产身份系统属于其他交付范围。

完整工作台使用源码 checkout 与 editable install；CI 另验收独立 wheel 中的 ChatBI 核心。模型端点、授权资料及安全配置见 [架构说明](docs/ARCHITECTURE.md)、[安全边界](docs/SECURITY.md) 和 [授权演示流程](tools/release/CLEAN_START.md)。产品后续计划见 [ROADMAP.md](docs/ROADMAP.md)。
