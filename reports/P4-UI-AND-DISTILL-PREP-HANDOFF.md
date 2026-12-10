# P4 收官交接 · 2026-12-10

## 1. 做了什么，为什么

工作台新增「跨文档审表」和「受控问数与选型」，分别读真实审表、ChatBI、GroundedRAG 回包。把限域、拒答和引用继续留在后端，浏览器只负责提交输入和呈现证据。蒸馏数据把工具结果移入 LLaMA-Factory 的 observation 轮，`train_on_prompt: false` 屏蔽其中的哈希，两个 assistant 轮仍参与训练。现有 270 条实录保留真实工具调用，另外 230 条用 `recorded_context` 标记离线上下文，明确没有原始调用实录。

## 2. 三个源码入口

- [main.tsx](../frontend/src/main.tsx) 的 `App` 挂接两个页签。浏览器上传或提问 → 三个 HTTP API → 页面同屏展示 Excel/PDF 证据、SQL 和结果，或选型引文。
- [prepare_p4_distill.py](../scripts/prepare_p4_distill.py) 的 `split_rows → convert` 按规范化问题、查询料号或检索对象归组，六类分别取 10% 留出。 `restore` 可回拼原始字段，拒答探针只作为样本元数据保留。
- [run_p4_distill_eval.py](../backend/evaluation/run_p4_distill_eval.py) 的 `evaluate` 先独立评意图和工具参数，再给三个端点相同的已记录观察，评答案格式与拒答。两轮分开计分，全程复用离线观察。

## 3. A/B 实测与复跑

| 对照项 | A · `fe06c5f` / 输入 | B · P4 |
| --- | --- | --- |
| 本地工作台可操作的 P2/P3 专项 API | 0/3 个入口 | Chrome 3/3 场景，13.6 秒，覆盖全部 3 个真实 API |
| 同一采购样例 | 直接后端 46 行、10 项异常、8 项完整、2 项无依据，约 4,003 ms | 浏览器读回同样的 46 / 10 / 8 / 2，服务端计时约 2,068 ms |
| 蒸馏数据 | 500 条三段轨迹 | 450 训练 / 50 留出，500/500 回拼，分组键交集 0 |
| 本机验证 | 演示后端使用本地快照和文档 | 构建通过，后端 96/96（含 P4 4 条），本轮浏览器请求的模型 Token 为 0 |

耗时是各一次实测。项目依赖就绪后，在根目录复跑：

```powershell
npm --prefix frontend run build
python -B -m pytest backend/tests -q
python scripts/prepare_p4_distill.py
# 终端一，浏览器验收。W3 冻结库沿用本机授权路径。
$store = Join-Path $env:TEMP ('p4-repro-' + [guid]::NewGuid() + '.sqlite')
python -B backend/workbench/server.py --frontend frontend/dist --store $store --port 8765 --chatbi-role technician
# 终端二
$env:PR_FRONTEND_URL='http://127.0.0.1:8765'
npm --prefix frontend run test:e2e -- p4-audit-chatbi-rag.spec.ts
```

默认输入是本地 `data/distill/sft_trajectories.jsonl`，提交已含转换产物。Colab T4 的 [4-bit / fp16 YAML](../data/distill/qwen25_7b_qlora_t4.yaml) 与训练 JSONL、`dataset_info.json` 一起放到 LLaMA-Factory 的 `data/distill/`。本地未训练，T4 峰值显存和三模型准确率、成本待实测。评测执行 `python backend/evaluation/run_p4_distill_eval.py --endpoints endpoints.json --output p4-eval.md`，配置写 `base`、`lora`、`cloud` 三项，各填 `base_url`、`model` 和可选的 `api_key_env`、`input_usd_per_million`、`output_usd_per_million`。 [SFT 掩码实现](https://github.com/hiyouga/LLaMA-Factory/blob/main/src/llamafactory/data/processor/supervised.py)

## 4. 一次真实拒答

技师问「按装配统计高频更换备件 Top 5」。后端返回 `UNAUTHORIZED_TABLE`，原始 SQL 可见，改写 SQL 和结果行为空，`repair_hint` 给出可用表和指标。可以改问「按装配统计装机总量 Top 2」，用已开放的 BOM 指标继续核对。

## 5. 三个面试追问

- **如何防止伪造 PDF 依据？** `PdfEvidence` 对 `no_counterpart` 直接渲染灰态，页码和 occurrence 只取后端实际字段。
- **JOIN 怎么防跨站？** `SQLGuard` 给每张表各自包一层站点范围，最终统一钳住 `LIMIT`，预检只返回执行计划。
- **如何兼顾防背哈希和训练工具调用？** `function_call` 是可学习目标，`tool` 映射到 observation 并屏蔽损失，留出组在导出前整体划分。
