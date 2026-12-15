<h1 align="center">
  <img src="docs/assets/banner.svg" width="100%" alt="PartResolver · Industrial Document Intelligence &amp; Controlled ChatBI Agent">
</h1>

<p align="center"><strong>工业跨文档审查与受控 ChatBI Agent</strong><br>
把采购表中的一行，追溯到对应版次的装配图、BOM 位号和 PDF 原文。</p>

<p align="center">
  <a href="https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml"><img src="https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml/badge.svg?branch=main" alt="main 分支 CI 状态"></a>
  <img src="https://img.shields.io/badge/Python-3.11%20CI-28658B?logo=python&amp;logoColor=white" alt="Python 3.11 CI">
  <img src="https://img.shields.io/badge/React-TypeScript-20577B?logo=react&amp;logoColor=white" alt="React 与 TypeScript">
  <img src="https://img.shields.io/badge/Agent-LangGraph-173F5E" alt="LangGraph">
  <img src="https://img.shields.io/badge/QLoRA-4--bit-B95014" alt="4-bit QLoRA">
</p>

<p align="center">
  <a href="#快速体验"><b>Quick Start</b></a>　·　
  <a href="#features">Features</a>　·　
  <a href="#architecture">Architecture</a>　·　
  <a href="#benchmarks">Benchmarks</a>　·　
  <a href="#documentation">Documentation</a>
</p>

![审表演示：上传 400 行 Excel，查看 40 条异常，展开第 2 行并打开 B 版 PDF 第 1 页](docs/assets/demos/audit.gif)

<p align="center"><b>申请 5 件，标准装机量只有 2 件。差异从哪来？</b><br>
<a href="docs/assets/screenshots/audit.webp">查看审查明细</a> · <a href="docs/DEMO.md">复现这段 20 秒演示</a> · <a href="docs/assets/screenshots/workbench.webp">查看问数与选型工作台</a></p>

<table>
  <tr>
    <td align="center" width="33%"><strong>11,670</strong><br>两版授权手册的 BOM 记录</td>
    <td align="center" width="34%"><strong>38.27%</strong><br>千行审表耗时降幅</td>
    <td align="center" width="33%"><strong>99.5%</strong><br>拒答及拒答码准确率 · 199/200</td>
  </tr>
</table>

以上数字分别来自授权语料统计、同机性能对照和模型留出集。[查看实验口径](#benchmarks)

## Overview

同一个垫圈可能出现在三个装配位号上。采购员拿到料号后，仍要确认设备配置、手册版次和安装位置。即便料号完全正确，沿用旧版用量也可能多买或少买。

PartResolver 把这些核对步骤放进同一个工作台。采购员可以从 Excel 异常行回到原页，维修工程师可以从位号找到装配图，分析人员可以检查一条库存查询究竟读了哪些表。**有多个匹配时先澄清，缺少证据时留给人工复核，申请经明确确认才写入。**

## Features

### 01　跨文档采购审查

选择 `SYN-PUMP / B / PUMP-STD`，加载 400 行合成料表。系统检出 **40 条异常**，其中 30 条能同时定位 Excel 原行与 PDF 依据，另外 10 条在目录中没有对应项。

展开第 2 行，能看到采购数量为 5。打开右侧 PDF，核对同一装配、位号 1 的标准用量为 2。审查结果提示差异，留给采购员判断是否需要额外备货。

![审查结果包含用量超限、版次失效、规格不符和库内无对应项，Excel 第 2 行已展开](docs/assets/screenshots/audit.webp)

### 02　智能审图

左侧选择装配和位号，中央查看原厂图纸上的标注，右侧核对物料和用量。图中位号 **100** 对应垫圈，图纸在第 480 页，BOM 在第 481 页。蓝线是候选引线，仍需对照原图确认。

![智能审图工作台，位号 100、候选引线及右侧 BOM 用量 4](docs/assets/screenshots/drawing.webp)

### 03　受控 ChatBI

> 列出装配、料号和用量，筛选版次为 R2 且可用库存低于 3。

先用“仅预检”查看执行计划和 SQL。系统校验允许关联的表，逐表加入站点条件，并限制返回行数。关闭预检后，示例返回 3 行。再请求访问未授权的维修历史表，系统返回 `UNAUTHORIZED_TABLE`。

![ChatBI 演示：提出库存问题、预检、对照 SQL、执行查询，最后拦截越权请求](docs/assets/demos/chatbi.gif)

[原始 SQL 与 AST 改写对照](docs/assets/screenshots/chatbi.webp) · [完整查询结果](docs/assets/screenshots/workbench.webp) · [越权拒答详情](docs/assets/screenshots/refusal.webp)

### 04　GroundedRAG 设备选型

**型号 B 的功率足够，为什么仍不合规？** 规格书要求防护等级至少为 IP65，供应商目录只标明 IP54。右侧将两份 PDF 的原句和页码列在一起。系统逐条核验引文的字符偏移，证据不足时返回 `insufficient_evidence`。

![工作台右侧展示型号 B 的选型结论、规格书 IP65 要求与供应商目录 IP54 原文](docs/assets/screenshots/grounded-rag.webp)

### 05　AI 助手与备件申请

同一料号命中三个位置时，助手列出装配和位号供选择。选定 `A022.1` 后追问“看 BOM”，助手沿用已选位置，返回第 469 页。进入申请时，工程师单独填写本次申请数量。

![助手先澄清装配位号，追问后继续使用相同的 BOM 证据](docs/assets/screenshots/assistant.webp)

[查看申请确认界面](docs/assets/screenshots/request.webp) · [查看授权演示条件](tools/release/CLEAN_START.md)

> 审表、问数和选型使用公开合成数据。审图、助手与申请截图来自获准公开展示的本地授权环境。仓库不分发原厂手册和私有索引。角色切换与工单投递用于本地模拟。

## Architecture

![React 工作台通过 HTTP 分发到审表、维修助手、受控问数与选型服务，各自读取相应证据或快照](docs/assets/architecture.svg)

| 设计问题 | 实现与代码入口 |
| --- | --- |
| 同料号跨装配时如何区分？ | [检索管线](backend/partresolver/retrieve.py)保留装配、位号、料号和出现记录 ID，经过归一化、召回、重排与门控。 |
| 哪些请求需要模型？ | [分级路由](backend/runtime/routing.py)对明确标识优先走规则，复杂请求再升级。[出站门禁](backend/runtime/model_routing.py)阻止未授权文档外发，离线模式禁用远程调用。 |
| 如何限制数据访问？ | [SQL 校验](backend/partresolver/sql_guard.py)检查只读语句、关联关系、站点范围和行数上限。[选型问答](backend/partresolver/grounded_rag.py)将结论绑定到原文片段。 |
| 确认时如何避免重复预留？ | [维修工作流](backend/runtime/graph.py)负责澄清和确认。[申请](backend/partresolver/request.py)与[库存预留](backend/partresolver/reservation.py)共享 SQLite 写事务，持锁期间不调用模型。 |

## Benchmarks

### 模型能否正确调用工具？

在 200 条留出样本上，两组都启用相同的输出校验。QLoRA V2 的 Schema 合法率和意图准确率均达到 100%，但工具参数严格匹配为 **167/200**。只看格式合法率会漏掉这 33 条参数错误。

![同为 Guarded 时，Schema 合法率从 46.5% 到 100%，意图从 74.5% 到 100%，严格参数从 54% 到 83.5%，拒答及拒答码从 50.5% 到 99.5%](docs/assets/benchmarks/qlora.svg)

拒答及拒答码在全部样本上为 **199/200**，仅看应当拒答的 20 条样本则为 **19/20**。[四臂消融报告](data/distill/c1_v2_results/c1_v2_report.md)

### 审完一千行需要多久？

![同机同工作簿，审表耗时从 28.523 秒下降至 17.607 秒，降幅 38.27%](docs/assets/benchmarks/audit-performance.svg)

同一份三工作表采购文件，V2 比 V1 少用 **10.916 秒**。盲测中的 180 条植入异常全部命中，误报为 0。更难的压力测试组精确分类 F1 为 0.875。[千行审表报告 §8](reports/bench/P2-AUDIT-1000ROW-BENCH.md) · [全部评测与局限](docs/BENCHMARKS.md)

## 快速体验

公开演示可离线运行，无需模型密钥或原厂文档。首次安装需要联网。推荐 Python 3.11 和 Node.js 20.19+。

**1. 获取代码并创建虚拟环境**

```bash
git clone https://github.com/Zao-c/PartResolver.git
cd PartResolver
python -m venv .venv
```

Linux / macOS 执行 `source .venv/bin/activate`，Windows PowerShell 执行 `.\.venv\Scripts\Activate.ps1`。

**2. 安装依赖、构建前端并生成合成目录**

```bash
python -m pip install -c constraints-ci-py311.txt -e ".[dev]"
npm --prefix frontend ci
npm --prefix frontend run build
python -m partresolver.synthetic_catalogue
python -c "from pathlib import Path; Path('.artifacts/runtime').mkdir(parents=True, exist_ok=True)"
```

合成目录只需生成一次。若目录已存在，直接使用现有资料。其他兼容 Python 环境可用 `python -m pip install -e ".[dev]"` 安装。

**3. 启动本地工作台**

Linux / macOS

```bash
PR_OFFLINE_ONLY=1 PR_AUDIT_CATALOGUE=synthetic python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/demo.sqlite --port 8765
```

Windows PowerShell

```powershell
$env:PR_OFFLINE_ONLY = "1"
$env:PR_AUDIT_CATALOGUE = "synthetic"
python backend/workbench/server.py --frontend frontend/dist --store .artifacts/runtime/demo.sqlite --port 8765
```

打开[跨文档审表](http://127.0.0.1:8765/cross-document-audit)，选择 `SYN-PUMP / B / PUMP-STD` 并点击“加载演示料表”。也可以进入[受控问数与选型](http://127.0.0.1:8765/controlled-questions)，试试“BOM 关联库存”和“越权拦截”。

<details>
<summary>运行公开测试与三项合成评测</summary>

```bash
python -m pytest backend/tests -m "not authorized_data" --basetemp=.pytest_tmp -q
python -X utf8 backend/evaluation/run_p3_chatbi_eval.py
python -X utf8 backend/evaluation/run_p3_groundedrag_eval.py
python -X utf8 backend/evaluation/run_p35_muddlebench_eval.py
```

</details>

## Documentation

| 想了解什么 | 入口 |
| --- | --- |
| 复现演示与获取 CI 截图 | [演示步骤](docs/DEMO.md) · [GitHub Actions](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml) |
| 阅读实现 | [架构与数据流](docs/ARCHITECTURE.md) · [后端](backend/partresolver) · [运行时](backend/runtime) · [前端](frontend) |
| 复核实验 | [评测说明](docs/BENCHMARKS.md) · [评测脚本](backend/evaluation) · [蒸馏与训练配置](data/distill) · [历史报告](reports) |
| 数据授权与部署边界 | [安全说明](docs/SECURITY.md) · [授权资料与离线演示](tools/release/CLEAN_START.md) |
| 后续开发 | [路线图](docs/ROADMAP.md) · [项目标识 SVG](docs/assets/logo.svg) |
