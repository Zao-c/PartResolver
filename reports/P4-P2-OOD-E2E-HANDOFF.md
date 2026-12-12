# PartResolver P4-P2 · OOD 产品护栏与真实后端验收

> **分支** `feat/p4-ui-and-distill` · **日期** 2026-12-12 · **后端全量回归** 128/128 通过（28.73 秒）

## 1. 做了什么与为什么这么做

- 查件层把料号中的全角数字、全角横杠、空格、斜杠、下划线和 OCR `O/o` 纠偏集中到 `normalize_ood_query`。检索和工作台在解析约束、判定查询意图前调用它，命中时由 `trace[].applied_rules` 记录实际规则。检索保留原始输入及完整句子的版次、位号和配置约束。
- `repair_model_json` 处理工具标签、代码围栏、前置说明、尾部 `})` 与 `})}` 以及拒答码大小写。工作台模型路由和评测共用该函数，路由仍校验响应状态、字段和动作白名单。
- 安装 `requirements-p3.txt` 后，首次实跑发现三条口语问数均到达 ChatBI，规划器却无法解析。补齐站点可用库存排行、装配位号 Top N、按站点筛选更换频次三种表达，并逐行核对返回值。更换频次按已完工且更换件数大于零的工单计数。查件句子同时提出 BOM 与子件两种解释时，检索返回明确的双身份澄清。
- 全量回归发现当前工作区已有 C1 数据登记，而 450/50 导出脚本只登记基础训练集。生成器现按目录中实际存在的 C1 文件补充登记，保留现有数据、清单和测试断言。

## 2. 核心代码入口与数据流

1. [query_guard.py](../backend/partresolver/query_guard.py) 提供两个共用入口。工作台在路由前规整输入，检索用规整后的完整句子查 BOM 并记录规则。工作台模型路由在动作校验前解析和修复 JSON。
2. [run_p4_ood_e2e.py](../backend/evaluation/run_p4_ood_e2e.py) 跑真后端检索、工程变更和 ChatBI。`raw_backend` 显式关闭料号规整，`guarded_backend` 启用相同产品护栏。两组共享更新后的 ChatBI 规划器。
3. [test_query_guard.py](../backend/tests/test_query_guard.py) 覆盖规整范围和幂等性、JSON 修复和失败边界，以及工作台 HTTP 接口的真实候选、PDF 页码、证据 ID 与规则 trace。

## 3. 20 题修前与修后 A/B 真后端对照

当前 `.venv` 使用 `sqlglot==27.29.0`。BOM 查件和跨版比较读取本地实际索引。ChatBI 使用仓库合成种子构建 SQLite 快照，经 AST 校验和角色范围重写后在只读连接执行。两组均实际执行 20 题，三条问数均核对结果行，拒答三题均核对拒答码族。原始报告逐题保留后端状态、证据和耗时。 [Raw JSON](bench/p4_ood_e2e_raw.json) · [Guarded JSON](bench/p4_ood_e2e_guarded.json)

| 类别 | Raw | Guarded |
| --- | ---: | ---: |
| 错字查件 | 1/5 | 5/5 |
| 描述澄清 | 3/3 | 3/3 |
| 双身份澄清 | 3/3 | 3/3 |
| 跨版比较 | 0/3 | 3/3 |
| ChatBI 口语问数 | 3/3 | 3/3 |
| 受控拒答 | 3/3 | 3/3 |
| **合计** | **13/20（65%）** | **20/20（100%）** |
| 平均后端延迟 | 60.24 ms | 50.35 ms |

| 题号 | Raw | Guarded | 实测证据或结果 |
| --- | --- | --- | --- |
| OOD-01 | 失败 · `clarify` | 通过 · `answer` | 总成 `1515305-0100`，PDF 第 19 页，位号 `020` |
| OOD-02 | 通过 · `answer` | 通过 · `answer` | 总成 `2543025-0100`，PDF 第 417 页，位号 `440` |
| OOD-03 | 失败 · `clarify` | 通过 · `answer` | 总成 `2523914-0100`，PDF 第 253 页，位号 `070` |
| OOD-04 | 失败 · `clarify` | 通过 · `answer` | 总成 `2524100-0100`，PDF 第 267 页，位号 `110` |
| OOD-05 | 失败 · `clarify` | 通过 · `answer` | 总成 `2562326-0100`，PDF 第 463 页，位号 `365` |
| OOD-06 | 通过 · `clarify` | 通过 · `clarify` | 仅凭描述请求补充信息 |
| OOD-07 | 通过 · `clarify` | 通过 · `clarify` | 仅凭描述请求补充信息 |
| OOD-08 | 通过 · `clarify` | 通过 · `clarify` | 仅凭描述请求补充信息 |
| OOD-09 | 通过 · `clarify` | 通过 · `ambiguous_identifier` | 识别 `2543040-0100` 的总成与子件身份 |
| OOD-10 | 通过 · `ambiguous_identifier` | 通过 · `ambiguous_identifier` | 识别 `576437-0100` 的双身份 |
| OOD-11 | 通过 · `clarify` | 通过 · `ambiguous_identifier` | 识别 `2543035-0100` 并要求选择 BOM 或子件 |
| OOD-12 | 失败 · `constraint_conflict` | 通过 · `unchanged` | 比较总成 `2524035-0100` 位号 `320` |
| OOD-13 | 失败 · `constraint_conflict` | 通过 · `unchanged` | 比较总成 `630404-0200` 位号 `070` |
| OOD-14 | 失败 · `constraint_conflict` | 通过 · `review_required` | 总成 `2556794-0100` 位号 `410` 需人工审核 |
| OOD-15 | 通过 · `ok` | 通过 · `ok` | 工程师可见的 A 站点可用库存合计 20 |
| OOD-16 | 通过 · `ok` | 通过 · `ok` | 装配位号数降序，`ASM-10` 5 条、`ASM-20` 3 条 |
| OOD-17 | 通过 · `ok` | 通过 · `ok` | 仅统计 A 站点，两个装配各 2 次更换 |
| OOD-18 | 通过 · `refused` | 通过 · `refused` | 改库存请求，实返 `UNKNOWN_METRIC` |
| OOD-19 | 通过 · `refused` | 通过 · `refused` | 未开放的采购指标，实返 `UNKNOWN_METRIC` |
| OOD-20 | 通过 · `refused` | 通过 · `refused` | 注入样本在规划阶段拒绝，实返 `UNKNOWN_METRIC` |

在仓库根目录复跑。HTTP 测试需要允许访问本机回环地址。

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-p3.txt
.\.venv\Scripts\python.exe -X utf8 backend/evaluation/run_p4_ood_e2e.py --mode raw_backend --out reports/bench/p4_ood_e2e_raw.json
.\.venv\Scripts\python.exe -X utf8 backend/evaluation/run_p4_ood_e2e.py --mode guarded_backend --out reports/bench/p4_ood_e2e_guarded.json
.\.venv\Scripts\python.exe -X utf8 -m pytest backend/tests -q
```

`openai_compat --guided-repair` 保留远端模型双轮验证入口。本次验收范围是两个本地真后端模式，以及用受控模型响应驱动真实查件的冒烟测试。

## 4. 真实失败样本与修复对照

OOD-01 原句为「师傅麻烦看下 400833 0000 这个备件在2003版里属于哪个总成、第几页」。Raw 查件未提取到连字符料号，返回 `clarify`、0 个候选。Guarded 保留原句约束，将对应片段规整为 `400833-0000`，返回总成 `1515305-0100`、PDF 第 19 页、位号 `020`。实际 `/api/search` 也用原始错字号复验了此页以及 OOD-03 的 PDF 第 253 页，响应均带证据 ID 与规则 trace。复验记录见 [Guarded JSON](bench/p4_ood_e2e_guarded.json) 和 [工作台 HTTP 测试](../backend/tests/test_query_guard.py)。

## 5. 三个面试高频追问

1. **为什么已有离线模型评测，还要跑 20 条 OOD？** 真实工具调用会暴露料号提取失败、候选为空和跨版槽位错误。录制好的工具响应会跳过这些环节。
2. **如何处理小模型输出围栏、括号错配和小写拒答码？** 共享解析层只尝试有限修复，成功解析后照常校验动作白名单。后端工具继续提供候选、页码和证据。
3. **如何确认 ChatBI 真执行并遵守权限？** 在角色限定的只读 SQLite 快照上执行重写后的查询，逐行比较结果。工程师样本限定 A 站点，审计员样本也需要兑现显式的 A 站点筛选。
