# P1 交接 · 查件分级路由与耗时账本

## 1. 做了什么，为什么

原有查件和审图走本地检索，慢处靠整段浏览器用时判断。现在每次核心 HTTP 请求用同一个请求 ID 关联响应头和 JSONL，拆开检索、模型、渲染及后端总耗时，Token 直接取模型 API 的 usage。能用明确料号或唯一装配位号回答的走本地规则，常规口语意图交给 Flash，跨版次、多位号及小模型计划校验失败交给 Pro。模型只输出可枚举的意图，SQL 参数、证据和澄清仍由原服务决定。这样可以复用原有写入和授权护栏，并对比 A 组为同一业务强制经过旗舰意图规划的成本。

## 2. 三个入口

- [workbench/server.py](../backend/workbench/server.py) `Handler._observe` → 权限与业务入口 → 会话级计时 → 响应头 → JSONL。
- [runtime/routing.py](../backend/runtime/routing.py) `classify / business_route` → 明确标识、单意图、复合请求三个层级。
- [runtime/model_routing.py](../backend/runtime/model_routing.py) `plan / execute_business` → 远端 JSON 动作校验 → 现有工具或本地回退 → usage 记账。日常默认本地，设置 `PR_MODEL_PROVIDER=deepseek` 启用在线规划。

## 3. 实测对照

根目录复跑 `python -B -X utf8 backend/evaluation/run_routing_ab.py`。脚本使用 `DEEPSEEK_API_KEY` 或本机 `API_KEY/credentials.json`。库存、工单、跨版次各 10 条，两个模式均含 5 条在调用前拦截的无权限请求。模型为 `deepseek-v4-pro` 和 `deepseek-flash`，按返回的缓存命中、未命中、输出 Token 以统一峰时价估算，每百万 Token 分别为 Pro $0.044 / $1.32 / $3.96，Flash $0.006 / $0.30 / $1.20。[计价文档](https://api-docs.deepseek.com/quick_start/pricing/) · [A/B 原始结果](../.artifacts/telemetry/p1-ab-delivery.json)

| 30 条 HTTP | A 旗舰模式 | B 分级模式 |
| --- | ---: | ---: |
| 断言通过 | 30/30 | 30/30 |
| Tier 0 / 1 / 2 请求占比 | 5 / 0 / 25（17% / 0% / 83%） | 16 / 4 / 10（53% / 13% / 33%） |
| 检索 P50 / P95，ms | 3.6 / 17.6 | 5.9 / 22.2 |
| 模型 P50 / P95，ms | 1,268.6 / 1,712.2 | 0 / 1,481.7 |
| 渲染 P50 / P95，ms | 0 / 0 | 0 / 0 |
| 后端总耗时 P50 / P95，ms | 1,274.8 / 1,717.6 | 8.5 / 1,501.2（P95 ↓12.6%） |
| 输入 + 输出 Token | 4,094 + 185 | 2,491 + 102（总量 ↓39.4%） |
| 估算 USD / 请求 | $0.00007389 | $0.00003656（↓50.5%） |

加 `--reverse` 逆序复跑仍为 30/30 对 30/30，Token、单次成本、总 P95 分别下降 43.4%、50.1%、25.9%。首次逆序有一笔模型调用缺 usage，业务回退通过，脚本将该轮用量对照标为无效。[逆序复跑](../.artifacts/telemetry/p1-ab-reverse-retry.json)

**审图瓶颈另测。** 用账本复跑历史 25.3 秒 / 14.0 秒两条 Chrome 用例，测试本体分别为 23.2 秒 / 9.8 秒。第一条中等效图面定位 7.29 秒、批量核对 7.70 秒，第二条的实际找页 6.73 秒。浏览器看到这三个 HTTP 请求各比后端多 2–44 ms。单页渲染 0.09–0.33 秒，普通查件示例的检索为 0.17–0.58 秒，模型均为 0 ms。issue-B 第 462、464 页的等效核验另做函数采样，`_sheet_matches` 占 9.77/10.31 秒，主要花在提取和比较向量图元。历史用例缺少请求追踪，阶段数值取自本次复跑。[审图账本](../.artifacts/telemetry/p1-before-browser.jsonl) · [Chrome 记录](../.artifacts/telemetry/p1-before-browser-results.json) · [等效图面实拍](../output/playwright/pr3-duplicate-sheets.png) · [函数采样](../.artifacts/telemetry/p1-drawing-profile.log)

## 4. 一个真实 Bad Case

`INV-08` 问「SYN-WH-Z 仓库哪些备件库存低于 5 件？」Flash 的输出未通过动作校验，升级 Pro 后按同一参数执行，系统实际返回 `no_scope_data`，`checked=0`，空明细。查询语义成立，当前模拟快照没有该仓库；模型动作和数据覆盖是两次独立判定。后续可把仓库范围缺失作为本地预检，省去此类请求的升级成本。

## 5. 面试追问

1. **怎么避免料号规则误伤复杂请求？** `routing.classify` 先检查复合语义、多个标识和版次，再对整句匹配精确格式，原检索护栏继续核验唯一位号和证据。
2. **审图最慢在哪？** `adapters.drawing_page` 和批量核对都进入 `evidence.locate_drawing_pages`；请求 ID 串上 Chrome trace 后，单次找页的秒级开销明显高于后续 PNG 渲染。
3. **如何看路由漂移？** 用 `observability.Ledger` 按接口聚合计划层级、实际层级、升级和回退率，再用固定 30 条 HTTP 套件复核业务通过率及 P95。

后端回归 45/45，查件和审图 Chrome 回归 4/4。附加真实 HTTP 冒烟覆盖两条零 Token 查件、口语 Flash 和多位号 Pro 澄清。[查件冒烟记录](../.artifacts/telemetry/p1-lookup-live.json)
