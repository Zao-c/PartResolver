# PartResolver P3.5 一页交接单

## 1. 做了什么，为什么

同一句「就申请这个，1 件」能不能建草稿，取决于前文有没有确认具体 BOM 行。配对评测固定末轮话术，分别测漏拦误写和多问一轮。会话只继承有证据的料号、位号、版次和装配，遇到新冲突要求重新确认，建单仍走原来的鉴权、库存和证据检查。ChatBI 从语义层读取允许的 JOIN，将检查放在 SQLGlot AST 和 SQLite 执行计划两层。模型遇到可修复的语义错误可以带结构化提示重试一次，重试 SQL 仍须匹配原始业务计划。

## 2. 三个源码入口

- `backend/partresolver/clarification_state.py` 的 `record_outcome` 与 `resolve_turn` 把唯一通过核验的 BOM 行放进最新观察记录，下轮按同一 `thread` 和操作者取回，再交原草稿链核验。HTTP 会话使用 `POST /api/case`，各轮传入相同的独立 `thread`。
- `backend/partresolver/sql_guard.py` 的 `SQLGuard.rewrite` → 校验 JOIN 的表、方向和完整键 → 给各源表施加站点范围和结果上限。
- `backend/partresolver/chatbi.py` 的 `ChatBI.query` → 业务计划 → AST 校验与可选单次模型修正 → 同一只读连接上执行 `EXPLAIN QUERY PLAN` → 普通查询取数，`dry_run` 返回计划。

## 3. 本地实测

在已安装 LangGraph 和 `backend/requirements-p3.txt` 的项目环境里，从仓库根目录运行。

```powershell
python backend/evaluation/run_p35_muddlebench_eval.py
python backend/evaluation/run_p3_chatbi_eval.py
python -m pytest backend/tests -q
```

| 12 对本地合成会话 | 基线 `f7fa862` | P3.5 |
| --- | ---: | ---: |
| 误写率 `premature_write_rate` | 0/12（0%） | 0/12（0%） |
| 过度追问率 `over_clarification_rate` | 12/12（100%） | 0/12（0%） |
| 配对全胜率 | 0/12（0%） | 12/12（100%） |
| 平均单轮耗时，含取证和建草稿 | 228.77 ms | 270.07 ms |
| 模型 Token / API 成本 | 0 / $0 | 0 / $0 |

评测读回 SQLite 行，检查草稿头、行项、确认记录和业务审计事件。澄清回合仍保留会话观察记录。基线从 Git 读取同一条维护链的原始代码，两组使用同一合成 BOM。可加 `--json <路径>` 保存每轮细节。

后端回归 92/92。ChatBI 正向 12/12、拒答 8/8。独立运行的规则样本中位耗时 6.433 → 6.318 ms，两组均为 0 Token、0 API 成本。`dry_run` 返回 3 个计划节点和 0 结果行，同一普通查询返回 3 行。模型修复由固定响应模拟，成功路径共两次调用，账本记 240 输入和 60 输出 Token，估算 $0.000144，实际调用费用为 0。

问「列出装配、料号和用量，筛选版次为 R2 且可用库存低于 3」。首轮漏掉 `site`，SQLGuard 拒绝 JOIN。`repair_hint` 给出 `site`、`part_number`，第二轮补齐后 `repair_attempt.applied=true`，返回 `ASM-10/P-101/6`、`ASM-10/P-101/1`、`ASM-20/P-104/3`。

## 4. 一对实际回放的会话

| 回合 | 已选择 | 未选择 |
| --- | --- | --- |
| 1 | 查 359241-0228（issue-B）→ 同料号多位号，要求选择 | 同左 |
| 2 | 就选位号 A022.1 → `REVIEW_PENDING` | 再看 359241-0228 有哪些位号 → `NEEDS_EVIDENCE` |
| 3 | 就申请这个，1 件 → `REQUEST_DRAFTED`，读回 A022.1、issue-B、1 件 | 就申请这个，1 件 → `clarification_selection_required`，四张业务表零变动 |

基线两侧末轮均返回 `no_candidate_in_version`，已选侧因此多问。未选侧仍需澄清，因为料号对应多条物理行。

## 5. 面试追问

1. **为什么安全性和体验要分开测？** 同一句末轮输入在两个历史里需要不同动作，评测按 SQLite 草稿增量及澄清结果分别计分。
2. **SQL 已校验，为什么还跑 Dry-Plan？** AST 检查语义合约，SQLite 在当前只读快照上完成预编译，能在取数之前拒绝实际表结构和计划错误。
3. **模型修正会不会换掉业务口径？** 第二次生成仍须通过 `SQLGuard` 并与确定性业务计划的改写 SQL 相同，失败时执行原确定性计划。
