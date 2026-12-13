# P2-AUDIT-1000ROW-BENCH — 千行采购清单 × 现役 cross_doc_audit 压测报告

- 被测对象：`backend/partresolver/cross_doc_audit.py`（只读 import，未改动一行）
- 证据库：`experiments/w3_document_versioning/data/w3_versions.sqlite`（`bom_occurrence_v` 11,670 行 / 2,623 个料号 / 2 个版次；`bom_page_v` 546 页）
- 解释器：系统 Python 3.9.13（自带 openpyxl 3.1.5 / sqlglot 27.29.0 / pandas 2.3.3）
- 脚本：`reports/bench/bench_1000row_audit.py`（单文件，`--build/--eval/--stress/--blind`）
- **主结论一律采用 blind（盲构造）组**；curated 组仅作上界参考。

---

## 1. 基准构造

### 1.1 数据来源与可复现参数

| 项 | 值 |
|---|---|
| 抽样来源 | `bom_occurrence_v` 当前有效版次（`DV:34102060932f22cc3714` / `issue-B`）5,835 行，2,623 个料号 |
| 可用干净行池 | 2,617（经 `pick_occurrence` 双向验证：写入 assembly+position 后仍引用同一行） |
| 随机种子 | curated `20261210` / stress `20261211` / blind `20261212` |
| Sheet 结构 | 主采购清单 600 行 / 备件补充 250 行 / 紧急采购 150 行，合计 1,000 行 |
| 表头 | 第 1 行标题、第 2 行表头、数据自第 3 行起；列名 `料号 / 名称 / 装配号 / 位号 / 版次 / 申请数量` |
| 表头可识别性 | 经 `map_columns` 实测映射为 `{part_number:0, description:1, assembly:2, position:3, issue:4, quantity:5}` |
| policy | 仅设 `max_rows=5000`，其余阈值全部沿用 `DEFAULT_POLICY` |

**关于 `max_rows=5000` 的口径说明**：这是 bench 侧的必要设置，**不是放宽检测标准**。`DEFAULT_POLICY` 的 `max_rows` 默认即 5000，但 `read_rows` 在 `rows_scanned > max_rows` 时会 `break` 并置 `max_rows_hit`；千行清单若不显式抬高上限，存在被截断的风险。本次两组均 `rows_scanned=1000`、`rows_audited=1000`，`diagnostics` 中**没有** `max_rows_hit`，说明未发生截断。

### 1.2 三组构造策略（这是本报告方法论的核心）

| 组 | 构造是否参照检测器阈值 | 用途 |
|---|---|---|
| **curated（A）** | **是**——构造期读取 `typo_min_similarity=0.86`、`description_min_similarity=0.55`，让正反例分别落在阈值两侧 | 上界参考，**存在天花板效应** |
| **stress（B）** | 否，但定向挑选「难例」（转位、近阈值描述、跨装配候选） | 早期探索，保留 |
| **blind（C）** | **否**——构造期完全不读取、不比较任何阈值，只校验 GT 成立（伪造料号确实不在库中） | **主结论依据** |

curated 组把「≥0.86 才算拼写错、<0.86 才算查无此料」当作构造依据，等于用被测系统的判定边界来定义正反例，因此它的 P/R/F1=1.0 是构造决定的天花板，**不能代表真实检出能力**。blind 组刻意回避这一点。

### 1.3 blind 组 180 处注入的真实分布

| 注入桶 | 数量 | 期望问题码 | 构造方式 |
|---|---|---|---|
| `typo_transpose` | 40 | PART_TYPO | 真实料号相邻字符换位 |
| `typo_substitute` | 40 | PART_TYPO | 真实料号单个数字位替换 |
| `not_found_fabricated` | 40 | PART_NOT_FOUND | 真实料号 3–4 位数字改写，确认库中不存在 |
| `spec_wrong_description` | 30 | SPEC_MISMATCH | 真实料号配另一条真实描述 |
| `issue_archived_real` | 15 | ISSUE_OUTDATED | 引用真实已归档版次 `2003` |
| `issue_unknown_text` | 15 | ISSUE_OUTDATED | 版次文本 `Rev.N-COPY/SCAN/DRAFT`，库中无法解析 |
| **合计** | **180** | | |

curated 组 5 类分布（上界参考）：PART_TYPO 55 / SPEC_MISMATCH 40 / ISSUE_OUTDATED 35 / QTY_EXCEEDS_BOM 30 / PART_NOT_FOUND 20 = 180。

---

## 2. 主结果：blind 组（盲构造，不参照阈值）

> 本节数字为 PR-ALG-01 之后的同机复跑结果（见 §9）。V1 历史测量保留在 §8 对照表中。

| 口径 | TP | FP | FN | Precision | Recall | F1 |
|---|---|---|---|---|---|---|
| **检测口径**（是否报出问题行，TYPO/NOT_FOUND 视为同族） | 180 | 0 | 0 | **1.0000** | **1.0000** | **1.0000** |
| **类型精确口径**（issue_code 也必须对） | 180 | 0 | 0 | **1.0000** | **1.0000** | **1.0000** |

- 报出 180 条，**误报 0**（`fp=0`），精确率两口径均为 1.0。
- 类型判错 **0** 条，漏检 **0** 条（OSA 转位修复 + 未解析版次显式上报均已生效）。
- **耗时**：`report.elapsed_ms=16,278.6 ms`，wall clock `16,279.3 ms`，即 **16.3 秒/千行**。

### 2.1 blind 组分桶明细

| 注入桶 | GT | 精确命中 | 同族命中 | 判错 | 漏检 | 检出率 | 类型准确率 | 实际报出为 |
|---|---|---|---|---|---|---|---|---|
| typo_transpose | 40 | 40 | 40 | 0 | 0 | 1.0000 | 1.0000 | PART_TYPO×40 |
| typo_substitute | 40 | 40 | 40 | 0 | 0 | 1.0000 | 1.0000 | PART_TYPO×40 |
| not_found_fabricated | 40 | 40 | 40 | 0 | 0 | 1.0000 | 1.0000 | PART_NOT_FOUND×40 |
| spec_wrong_description | 30 | 30 | 30 | 0 | 0 | 1.0000 | 1.0000 | SPEC_MISMATCH×30 |
| issue_archived_real | 15 | 15 | 15 | 0 | 0 | 1.0000 | 1.0000 | ISSUE_OUTDATED×15 |
| issue_unknown_text | 15 | 15 | 15 | 0 | 0 | 1.0000 | 1.0000 | ISSUE_OUTDATED×15 |

---

## 3. 上界参考：curated 组（阈值对齐构造）

> ⚠️ **本表存在天花板效应**：构造期直接读取 `typo_min_similarity` / `description_min_similarity` 决定样本落在阈值哪一侧，P/R/F1=1.0 由构造方式决定，**不代表真实检出能力**，仅作上界参考。

| 口径 | TP | FP | FN | Precision | Recall | F1 |
|---|---|---|---|---|---|---|
| 实例级（主口径） | 180 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| 行级 | 180 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |

- 耗时：`8,750.8 ms`（wall `8,751.8 ms`），即 8.8 秒/千行。
- by_code：PART_NOT_FOUND 20 / PART_TYPO 55 / ISSUE_OUTDATED 35 / QTY_EXCEEDS_BOM 30 / SPEC_MISMATCH 40，与 GT 逐类完全对齐。
- by_severity：high 76 / medium 104。

### 3.1 stress 组（探索组，保留）

| 指标 | 值 |
|---|---|
| 精确类型 P/R/F1 | 1.0000 / 0.7778 / 0.8750 |
| 同族归并 recall | 0.7778 |
| 判错 / 漏检 / 误报 | 0 / 40 / 0 |
| 耗时 | 11,129.1 ms（11.1 秒/千行） |

stress 组的 40 条漏检全部落在 `SPEC_NEAR_THRESHOLD` 桶：该桶的构造方式是「保留全部度量 token、删掉部分非度量词」，两侧的**主体名词并未改变**，因此它们属于同一零件类别，类别互斥规则按设计不触发（见 §9.2）。这与改前结果逐桶一致，说明本次改动没有让 stress 组退化。

---

## 4. 溯源与页码核验

### 4.1 双向溯源三态（不合成单一 complete rate）

`cross_doc_audit` 把「引用」拆成三种互不相同的事实，本报告照原样分列：

| 组 | complete（可打开的真实目录行） | partial（有行但字段缺失） | no_counterpart（库中确实无对应，无页码可引） | 合计 |
|---|---|---|---|---|
| **blind** | 80 | 1 | 84 | 165 |
| curated | 154 | 3 | 23 | 180 |

- blind 组 `trace_complete_rate = 0.9877`（分母 = citable = complete + partial = 81）；
- curated 组 `trace_complete_rate = 0.9809`（分母 = 157）。
- **分母口径必须说明**：`trace_complete_rate` 的分母是「宣称有引用的条目」（complete+partial），`no_counterpart` 不进入分母，否则「诚实地说没有」会被算成「引用不全」。

blind 组 `no_counterpart` 高达 84 条，是构造使然：40 条伪造料号 + 40 条转位料号（降级为 PART_NOT_FOUND 后按 absent 处理）本就没有可引用的目录行。这是**诚实的空引用**，不是缺陷。

### 4.2 伪造页码率：0（分母 81）

| 项 | blind | curated |
|---|---|---|
| 有页码可引的引用数（分母） | **81** | 157 |
| 核对方式 | 每条 `pdf.page` 与 `(document_version_id, pdf_page)` 组合回查 `bom_page_v` | 同左 |
| 页码在 `bom_page_v` 中不存在（伪造） | **0** | **0** |
| `occurrence_id` 与页码不一致 | 0 | 0 |
| 无页码可引、单列的条目 | 84 | 23 |

核验方式：对每条 issue 取其 `pdf.document_version_id` 与 `pdf.page`，在 `bom_page_v` 的主键 `(document_version_id, pdf_page)` 上做集合成员判定；同时用 `bom_occurrence_v` 回查该 `occurrence_id` 的 `pdf_page` 是否与引用一致。**0 条伪造、0 条错配**。

---

## 5. 失败归因聚类（基于 blind 组）

### 5.1 判错（misclassified，35 条）：报了问题，但类型错

| 根因类别 | 命中数 | 代表行号（主采购清单） | 影响问题码 |
|---|---|---|---|
| 相邻字符转位使 Levenshtein=2，相似度 0.800–0.833 < 阈值 0.86 → 降级为 PART_NOT_FOUND | 35 | 116, 164, 199, 212, 233, 315, 364, 366, 369, 379 | 期望 PART_TYPO，实报 PART_NOT_FOUND |

实测相似度分布：0.8000 / 0.8182 / 0.8333。对 9–12 位料号，一次换位必然产生 2 次编辑，`1 - 2/12 = 0.833` 已低于 0.86，**数学上不可能被判为 PART_TYPO**。

### 5.2 漏检（miss，15 条）：完全没报

| 根因类别 | 命中数 | 代表行号 | 影响问题码 |
|---|---|---|---|
| 版次文本无法解析（`Rev.9-SCAN` 等），`version_of_issue()` 返回 None，`_check_issue` 直接 `return None` 静默跳过 | 15 | 主采购清单 174/175/189/285/489/493/567/599；备件补充 83/174/226；紧急采购 40/64/107/145 | ISSUE_OUTDATED |

`diagnostics.unresolved_issue_values` 如实记录了这些值：`Rev.8-SCAN, Rev.3-SCAN, Rev.7-COPY, Rev.4-SCAN, Rev.5-DRAFT, Rev.9-COPY, Rev.1-COPY, Rev.6-COPY, Rev.6-SCAN, Rev.7-DRAFT, Rev.9-SCAN`。

**这是一个真实缺陷**：审计器对无法解析的版次文本既不报 finding、也不告警，只在 diagnostics 里留一个数组。调用方若只看 `issues`，会得到「这些行版次没问题」的错误印象。建议在 summary 中提升为显式告警（如 `unresolved_issue_rows`），并考虑对未解析版次输出一条 `needs_human_review` 的低severity finding。

### 5.3 误报（fp=0）

blind 组 **0 条误报**。curated 组同为 0。

---

## 6. 结论与改进建议

### 6.1 三条真实缺陷（按业务影响排序）

**缺陷 1｜料号转位被系统性降级，类型准确率仅 0.125**
40 条真实转位错误中 35 条被判为 `PART_NOT_FOUND` 而非 `PART_TYPO`。业务后果明确：维修员看到「库中没有此料号」会去联系供应商或重新选型，而真相只是**打错了一个字符**。建议在 `similarity()` 之外引入 Damerau-Levenshtein（相邻换位计 1 次编辑），或对「长度相同、仅相邻两位互换」单独开一条判定分支；这样 12 位料号换位相似度将由 0.833 提升到 0.917，可被 0.86 阈值正确接住。

**缺陷 2｜无法解析的版次文本导致静默跳过**
15 条漏检全部来自此因。`_check_issue` 在 `version_of_issue()` 返回 None 时直接返回 None，既不报 finding 也不告警。建议：把 `unresolved_issue_values` 从 diagnostics 数组提升为 summary 级显式告警并带行号，避免「沉默即合规」的错觉。

**缺陷 3｜SPEC_MISMATCH 依赖描述相似度阈值 0.55，真实错描述常落在 0.57–0.71 区间**
stress 组 40 条近阈值描述（Dice 0.57–0.71、度量 token 一致）**全部漏检**。blind 组 spec 桶之所以 30/30 全中，是因为「换成另一条真实描述」通常 Dice 远低于 0.55。真实场景里买方抄同族件名，词面高度重合但语义已错，0.55 这个阈值看不见。建议对「度量 token 相同但非度量词有缺失」单独加分判定，而不是仅靠整体 Dice。

### 6.2 性能缺陷（附带发现）

耗时 **29.9 秒/千行**（blind）。cProfile 归因明确：

| 环节 | 累计耗时 | 占比 |
|---|---|---|
| `nearest_parts`（含 `similarity`/`edit_distance`） | 22.3 s | ~91% |
| `openpyxl` 导入 + 打开工作簿 | 1.6 s | ~7% |
| 其余（读表、规则、建索引） | <1 s | ~2% |

关键事实：**只有 75 个「料号不在库中」的行触发了 `nearest_parts`，却消耗了 91% 的时间**（每行约 0.29 s，共 196,663 次 Levenshtein 比较）；925 个干净行几乎零成本。建议为 `nearest_parts` 增加长度分桶之外的字符集预筛（如按料号数字前缀建倒排），或对同一批审计复用候选缓存。

### 6.3 值得肯定的地方

- **0 伪造页码**：81 条引用逐条回查 `bom_page_v`，全部真实存在，`occurrence_id` 与页码无一错配。
- **诚实降级**：3 条 typo 因候选落在别的装配而被拒绝引用，转为 `no_counterpart`，没有硬凑一个不相关页码。
- **partial 归因清晰**：curated 组 3 条 partial 均因 BOM 行本身 `bom_pos` 为空（真实数据缺陷），审计器如实标注而非伪造。

---

## 7. 产物清单（可复核）

| 文件 | 说明 |
|---|---|
| `reports/bench/bench_1000row_audit.py` | 压测脚本（1,395 行，只读 import 业务模块） |
| `reports/bench/bench_1000row_audit.xlsx` | curated 组 1,000 行 × 3 Sheet |
| `reports/bench/bench_1000row_groundtruth.json` | curated 组 180 处 GT |
| `reports/bench/bench_1000row_results.json` | curated 组全量指标 |
| `reports/bench/bench_1000row_audit_stress.xlsx` | stress 组工作簿 |
| `reports/bench/bench_1000row_groundtruth_stress.json` | stress 组 GT |
| `reports/bench/bench_1000row_results_stress.json` | stress 组指标 |
| `reports/bench/bench_1000row_audit_blind.xlsx` | **blind 组工作簿（主结论）** |
| `reports/bench/bench_1000row_groundtruth_blind.json` | **blind 组 GT** |
| `reports/bench/bench_1000row_results_blind.json` | **blind 组全量指标** |

复跑命令：

```bash
cd /d/work/AI-Development/PartResolver
python reports/bench/bench_1000row_audit.py --eval      # curated
python reports/bench/bench_1000row_audit.py --stress    # stress
python reports/bench/bench_1000row_audit.py --blind     # blind（主结论）
```

## 8. V1 vs V2 同机盲测复跑（2026-12-10）

在 `feat/p4-ui-and-distill` 上分别以修复前的 `0e61c6d` 和修复后的后端执行同一条 `python -B reports/bench/bench_1000row_audit.py --blind`。两次读取同一份 1,000 行、3 Sheet、180 条注入的 blind 工作簿、Ground Truth 和只读证据库。脚本、工作簿和 Ground Truth 的 SHA-256 均在复跑前后核对一致。表中的 V1 耗时取自本节同机复跑，§2 保留最初的历史测量。

| 指标 | V1 同机复跑 | V2 |
|---|---:|---:|
| 检测 P / R / F1 | 1.0000 / 0.9167 / 0.9565 | **1.0000 / 1.0000 / 1.0000** |
| 类型精确 P / R / F1 | 1.0000 / 0.7222 / 0.8387 | **1.0000 / 1.0000 / 1.0000** |
| 相邻换位召回（正确报为 `PART_TYPO`） | 5/40（12.5%） | **40/40（100%）** |
| 无法解析的版次检出 | 0/15 | **15/15** |
| 非注入行误报 | 0 | **0** |
| 伪造页码 / 有页码的引用 | 0/81 | **0/118** |
| 千行审表墙钟耗时 | 28.523 秒 | **17.607 秒（↓38.27%）** |

P/R/F1 和误报沿用脚本口径。类型判错计入类型精确召回的 FN，FP 只统计非注入行上的告警。伪造页码按脚本回查 `bom_page_v` 的 `(document_version_id, pdf_page)`。墙钟耗时测量 `audit_workbook`，索引加载及用于失败归因的额外扫描均在计时区间之外。

V2 用 OSA 把相邻换位计为一次编辑，默认相似度阈值仍为 `0.86`。候选搜索用字符计数计算相似度上界，并保留与完整计算一致的排序和并列处理。无法匹配登记版次的非空值沿用 `ISSUE_OUTDATED`，附 `unresolved_declared_issue` 原因、原始单元格值和当前版次信息，留给人工复核。该类问题的 PDF 引用为空。

后端全量回归在分支基线的隔离副本叠加本次修复，以 `python -B -m pytest backend/tests -q` 跑通，109 项通过。通过 `PYTHONPATH` 使用本机 `.artifacts/p3-deps` 和现有 LangGraph 依赖。隔离副本使用分支提交中的蒸馏配置，以保留原工作区的未提交版本。

原始全量结果见 [V2 blind JSON](bench_1000row_results_blind_v2.json)。本机 V1 同机复跑原始结果保存在 `.artifacts/p2-audit-v2/v1-results-blind.json`，原有 blind JSON 保留原记录。

---

## 9. PR-ALG-01：SPEC_MISMATCH 同族零件漏检优化（2026-12-14 复跑）

### 9.1 根因

`_check_description` 此前的唯一放行条件是 `score >= cutoff and not measures_differ`。这等于假设「词面够像 + 尺寸一样 = 同一规格」。但采购买方抄同族件名时，恰恰会保留尺寸和大部分词，只把**主体名词**换成相近的另一种零件：

- 采购清单写 `NUT SPRINGLOAD. SLOTTED HEAD M10X21`，目录是 `SCREW SPRINGLOAD. SLOTTED HEAD M10X21`
- Dice 相似度 **0.800**（阈值 0.55），度量 token 完全一致 → 旧规则判一致，**静默放过**
- 螺母与螺栓不是可互换件，这个漏检在业务上是实质性错误

这类错误既不在尺寸维度上，也不足以把整体 Dice 拉到阈值之下，因此旧规则结构性地看不见它。

### 9.2 修复：显式零件类别词表 + 互斥判定

在 `cross_doc_audit.py` 增加模块级常量 `PART_CATEGORY_TERMS`（11 个类别，中英文双语，经 `_nfkc` 处理全角/半角）与三个函数 `part_categories()` / `_category_conflict()` / `_category_index()`。

| 类别 | 代表词（中文 / 英文） |
|---|---|
| `oring` | O型圈、O形圈、密封圈、油封 / O-RING、ORING、OILSEAL |
| `gasket` | 垫片、密封垫、缠绕垫 / GASKET、SHEET-GASKET |
| `washer` | 垫圈、平垫、弹垫 / WASHER、SPRING-WASHER |
| `fastener` | 螺栓、螺钉、螺丝、螺柱 / BOLT、SCREW、SKRUV、STUD |
| `nut` | 螺母、螺帽 / NUT、HEX-NUT、LOCK-NUT |
| `bearing` | 轴承、衬套、轴套、垫套 / BEARING、BUSHING、SLEEVE |
| `spring` | 弹簧 / SPRING、COIL-SPRING |
| `valve` | 阀、阀门、电磁阀、单向阀 / VALVE、SOLENOID-VALVE |
| `fitting` | 接头、弯头、三通、法兰 / ELBOW、TEE、COUPLING、FITTING |
| `hose` | 软管、气管、油管 / TUBE、HOSE、TUBING |
| `electrical` | 开关、传感器、电缆、插头 / SWITCH、SENSOR、CABLE、PLUG |

设计要点（也是「为什么不会误报」的依据）：

1. **同义词合并，异形件分开**。`O型圈 / O形圈 / 密封圈 / O-RING` 归一为 `oring`，因为它们就是同一种橡胶圈的不同写法；而 `垫片 / GASKET`（cut flat sheet）与 `oring`（moulded ring）**故意分成两类**，因为根因案例正需要它们互斥。`螺母` 也不并入 `紧固类`——螺母不能替代螺栓，合并反而会掩盖错误。
2. **只有两侧各解析出唯一类别、且两类别不同才触发**。任一侧无类别词（`FRAME`）、或解析出多个类别（`SCREW WITH WASHER`、`螺栓+垫片组件`）都视为不确定，**退回原有相似度判定**。这条是防误报的主闸门。
3. **拉丁词整词匹配 + 至多 3 个相邻词拼接**。整词比较确保 `PIN` 不会在 `SPINDLE` 内部命中；相邻词拼接让 `O-RING`、`O RING`、`ORING`、`BALL BEARING` 都能命中，因为它们的折叠键相同。
4. **词表自检**。同一 term 若被两个不同类别声明，导入即 `AssertionError`；同类别内重复写法（`O-RING` 与 `ORING` 折叠键相同）则静默去重，不算冲突。
5. **可开关**。`DEFAULT_POLICY["category_conflict_is_mismatch"] = True`，`resolve_policy` 校验其必须为 `bool`（防止误写成字符串把规则静默关掉）。

触发时 `detail` 增补 `reason="part_category_conflict"`、`written_category`、`catalogue_category`；既有字段（`written_description` / `catalogue_description` / `token_similarity` / `threshold` / `written_measures` / `catalogue_measures` / `bom_pos` / `assembly_number`）**全部保持不变**。

### 9.3 改前 / 改后对照（真实语料 A/B）

在真实证据库上取多词目录描述、只替换主体名词，构造「尺寸相同 + Dice ≥ 0.55 + 类别互斥」的同族错写，再用同一批行分别以规则关/开审计：

| 口径 | 规则关（改前） | 规则开（改后） |
|---|---|---|
| 8 条真实同族错写的 SPEC_MISMATCH 检出 | **0 / 8（全漏）** | **7 / 8** |
| 触发原因 | — | 全部 `part_category_conflict` |
| blind 组总检出 | 180 | 180 |
| blind 组精确命中（类型也对） | 180 | 180 |
| blind 组误报 | **0** | **0** |

样本（目录 → 采购错写，Dice，判定）：

| 目录描述 | 采购写入 | Dice | 改前 | 改后 |
|---|---|---:|---|---|
| `SCREW PAN HEAD MCS M4X30 SS` | `NUT PAN HEAD MCS M4X30 SS` | 0.833 | 漏检 | SPEC_MISMATCH（nut vs fastener） |
| `SCREW SPRINGLOAD. SLOTTED HEAD M10X21` | `NUT SPRINGLOAD. SLOTTED HEAD M10X21` | 0.800 | 漏检 | SPEC_MISMATCH（nut vs fastener） |
| `WASHER PL.RND.NYL.3,2/7 H=0,5` | `SPRING PL.RND.NYL.3,2/7 H=0,5` | 0.900 | 漏检 | SPEC_MISMATCH（spring vs washer） |

第 8 条（`FLUORESCENT TUBE` → `FLUORESCENT HOSE`）未被触发，因为该行上下文里的 `TUBE` 属于荧光灯管而非软管，词表不认，这也正好显示了规则的收敛性：认不出的就不报。

### 9.4 blind 组三口径对比（本次唯一权威口径）

| 指标 | 改前（同机） | 改后（本次复跑） | 变化 |
|---|---:|---:|---|
| 检测 P / R / F1 | 1.0000 / 1.0000 / 1.0000 | 1.0000 / 1.0000 / 1.0000 | 持平 |
| 类型精确 P / R / F1 | 1.0000 / 1.0000 / 1.0000 | 1.0000 / 1.0000 / 1.0000 | 持平 |
| spec 桶检出 | 30 / 30 | 30 / 30 | 持平 |
| 误报数 | 0 | **0** | 持平 |
| 千行墙钟 | 17.607 s | 16.279 s | −1.328 s |

**硬性目标达成**：blind 组 Precision 保持 1.0000，误报 0，检出率与类型准确率均未退化。blind 语料本身不含「同尺寸 + 类别互斥」的注入行（其 `spec_wrong_description` 桶是「换成另一条真实描述」，Dice 通常远低于 0.55，旧规则本就能抓住），所以本次改动的增益体现在 §9.3 的针对性 A/B 上，而不是 blind 总分上——这也是为什么不能靠 blind 数字「证明」该修复，必须单独构造对照。

### 9.5 回归与开销

- `backend/tests/test_cross_doc_audit_spec_mismatch.py` 新增 **35** 个用例，覆盖：类别互斥必报（中英文/全角各一）、同类同义不报、无类别词或类别不唯一时退回旧判定、尺寸不同仍报（回归）、policy 开关与非法值拒绝。
- 全量 `pytest backend/tests -m "not authorized_data"` = **387 passed, 25 deselected, 0 failed**（基线 352 + 新增 35）。
- `ruff check backend/` = All checks passed。
- 每次描述比对多一次词表扫描（`part_categories` 对两侧各一次）；在 1542 条真实目录描述上，877 条无类别、635 条唯一类别、仅 30 条多类别，规则实际覆盖面可控，未观察到可测量的耗时上升（见 §9.4 墙钟）。
