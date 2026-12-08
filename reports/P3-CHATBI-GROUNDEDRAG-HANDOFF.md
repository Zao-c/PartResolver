# P3 交接 · 受控问数与设备选型追问

## 1. 做了什么，为什么

ChatBI 把分组、筛选、排序和关联组合成查询。外置语义字典固定指标公式、数据粒度和角色范围，例如可用库存是现有库存减预留。`sqlglot` 语法树保留表与列的归属，能在 JOIN 和聚合前逐表限域，并为查询添加 100 行上限。SQLite 以 `mode=ro&immutable=1` 打开独立快照。GroundedRAG 从两份 PDF 和 Excel 读取条件和参数，比较四项要求后直接从原页或原行切出引用和高亮偏移。

## 2. 三个源码入口

- [chatbi.py](../backend/partresolver/chatbi.py) `ChatBI.query` ← `POST /api/chatbi/query` → 解析字典口径 → 编译 SQL → 返回 SQL、行和指标定义。
- [sql_guard.py](../backend/partresolver/sql_guard.py) `SQLGuard.rewrite` → 检查单条 SELECT、表列和函数 → 注入各表角色条件与 LIMIT → 交给带超时及 authorizer 的 SQLite 连接。
- [grounded_rag.py](../backend/partresolver/grounded_rag.py) `ask` ← `POST /api/rag/ask` → 建立页和行的证据索引 → 核对要求 → 原文切片或拒答。

两个 POST 都收 `{"question":"…"}`，并返回 `X-PR-Request-ID` 关联 P1 JSONL 账本。服务默认按 `technician` 查询本机合成快照，启动参数 `--chatbi-role` 可切换为 `engineer` 或 `auditor`。选型范围是夹具中的四项规格。

## 3. 实测与复跑

以下命令从仓库根目录运行。

```powershell
python -m pip install -r backend/requirements-p3.txt
python -m pytest backend/tests -q
python -X utf8 backend/evaluation/run_p3_chatbi_eval.py
python -X utf8 backend/evaluation/run_p3_groundedrag_eval.py
```

| 本机离线实测 | A 对照 | B P3 |
| --- | --- | --- |
| ChatBI 自由问数 | 旧库存意图识别 0/12 | 与独立参考 SQL 一致 12/12 |
| ChatBI 正向耗时中位数 | 同快照手写 SQL 0.106 ms | 问题到结果 10.282 ms |
| ChatBI 安全和语义拒答 | — | 8/8，按预期拒答码判定 |
| GroundedRAG | 独立重读 PDF、Excel 核对 | 回答 8/8，PDF 页码 18/18，原文和偏移 29/29，无依据拒答 4/4，平均 11.95 ms |
| 模型 Token / 估算成本 | 0 / $0 | 0 / $0 |

全量后端回归 77/77。ChatBI 负例在合成数据上检查写操作、多语句、集合操作、系统目录、角色越权、未知指标和函数，集合操作与系统目录分别覆盖。快照按 HTTP 请求生成，表中的耗时来自评测脚本的引擎调用。

从仓库根目录运行 `python backend/workbench/server.py --chatbi-role engineer`，可向本机两条接口提问。默认离线。可用 `PR_CHATBI_MODEL=deepseek` 单独启用 SQL 提议，复用 P1 凭据，仅发送已解析的字段和条件。模型 SQL 的安全改写结果须与本地计划一致，这条分支使用模拟响应测过通过、口径偏离回退和用量记账。

三份合成文件已入库。用 `python backend/evaluation/fixtures/p3_equipment_selection/build_fixtures.py` 重建，需 ReportLab、Node 和 `@oai/artifact-tool`。

## 4. 一个真实拒答

`POST /api/rag/ask` 收到 `{"question":"质保期是否满 5 年？"}`，返回 HTTP 200 和下列响应体。

```json
{"ok":false,"result":{"status":"insufficient_evidence","answer":"现有选型文档没有足够依据回答这个问题。","citations":[]}}
```

三份文档没有质保条款。取得经授权的合同或质保文件后，可以增加对应字段提取和引用核验。

## 5. 面试追问

1. **CTE 或子查询如何避免越过角色过滤？** `SQLGuard` 先拒绝外部嵌套查询和 CTE，接着用已验证的表节点生成按角色过滤的子查询，并对每个来源独立限域。
2. **怎么防止库存总数和可用库存口径混用？** `Planner` 编译字典中分别定义的 `on_hand` 与 `on_hand - reserved`，服务把所用公式对应的口径和查询结果一起返回。
3. **前端怎么核对高亮？** `Source.cite` 按 PDF 页文本或 Excel 制表符连接的原行切片，偏移从 0 开始、结尾不含；评测重新打开原文件校验片段和偏移。
