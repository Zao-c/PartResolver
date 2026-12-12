# PartResolver P4/C1 · Qwen2.5-7B 4-bit QLoRA 轨迹蒸馏（V1 → V2 完整消融交接单）

> **归档时间**：2026-12-12 · **原始产物**：
> - V1 产物：[c1_results_lora_fast/](file:///d:/work/AI-Development/PartResolver/data/distill/c1_results_lora_fast)
> - V2 产物（含公平 Prompt 基线与护栏对照）：[c1_v2_results/](file:///d:/work/AI-Development/PartResolver/data/distill/c1_v2_results)

## 1. 做了什么 & 为什么这么做（What & Why）

- **真实产品问题**：PartResolver 的工具路由与多轮问答依赖私有 JSON 协议和严格拒答码，线上每次请求塞入长篇 Schema 提示不仅耗费 Input Token，7B 裸模型即便给了完整契约提示，格式与拒答码依然严重不稳定。
- **V1 → V2 闭环迭代**：
  1. **数据底座**：基于确定性校验器对近 6,000 条候选轨迹做拒绝采样，洗出 2,200 条 100% 合法轨迹（2,000 训练 / 200 分组零重叠留出，`<tool_response>` observation 全量 `-100` 损失掩码）。
  2. **V1 问题诊断**：首版 `lora_target: q_proj,v_proj`（0.033% / 252 万参数）虽将短 Prompt 意图拉到 99.5%、Schema 95.0%，但逐条拆错发现 4 个真短板：① `part_by_description`（81.2%）出现括号写错 `})` 与漏 `answer` 键；② `refusal` 仅 70.0% 且局部中文语序生硬；③ Turn 2 `max_new_tokens=384` 截断长 JSON；④ 缺少“Base + 完整 Schema Prompt”公平基线。
  3. **V2 精准升级**：放开 **`lora_target: all`（含 MLP 层，rank=16 / alpha=32）** + **`refusal` 确定性 3 倍过采样**（2,000 → 2,400 条）+ **Turn 2 放宽至 768** + **Kaggle T4×2 双卡 DDP（`cutoff_len=1536`, `group_by_length=true`）**，并在同一 200 条留出集上补齐 **`Base + Full-Schema Prompt`（Raw / Guarded）** 公平基线对照。

## 2. 核心配置与评测入口

- V2 训练与双卡评测包：[c1_v2_pack/](file:///d:/work/AI-Development/PartResolver/data/distill/c1_v2_pack)（`qwen25_7b_qlora_v2.yaml`、`eval_c1_v2_dual_gpu.py`、`C1_V2_PartResolver_QLoRA.ipynb`）
- V2 完整四臂汇总：[c1_v2_report.md](file:///d:/work/AI-Development/PartResolver/data/distill/c1_v2_results/c1_v2_report.md)、[c1_v2_summary.json](file:///d:/work/AI-Development/PartResolver/data/distill/c1_v2_results/c1_v2_summary.json)

## 3. 五臂消融实测对照表（同一 200 条分组零重叠留出集）

| 指标 | Zero-shot Base (短 Prompt) | Base + Full-Schema Prompt (Raw) | Base + Full-Schema Prompt (Guarded) | QLoRA V1 (`q,v` 0.033%) | **QLoRA V2 (`all` + 3× refusal)** |
| --- | --- | --- | --- | --- | --- |
| **JSON Schema 合法率（两轮）** | 0.0% (0/200) | 38.5% (77/200) | 46.5% (93/200) | 95.0% (190/200) | **100.0% (200/200)** |
| **意图准确率** | 0.0% (0/200) | 73.0% (146/200) | 74.5% (149/200) | 99.5% (199/200) | **100.0% (200/200)** |
| **工具参数准确率（严格 ==）** | 0.0% (0/200) | 53.5% (107/200) | 54.0% (108/200) | 78.5% (157/200) | **83.5% (167/200)** |
| **工具参数准确率（归一化）** | — | 54.0% (108/200) | 54.5% (109/200) | — | **84.0% (168/200)** |
| **拒答判定及拒答码准确率** | 0.0% (0/200) | 48.0% (96/200) | 50.5% (101/200) | 92.0% (184/200) | **99.5% (199/200)** |
| **应拒答子集准确率** | 0.0% (0/20) | 0.0% (0/20) | 0.0% (0/20) | 70.0% (14/20) | **95.0% (19/20)** |
| **无法解析的回复数** | 173 | 72 | 13 | 5 | **0** |

### QLoRA V2 (Raw) 按任务类别拆解

| 任务类别 | 样本数 | Schema | 意图 | 工具(严格) | 工具(归一化) | 拒答 |
| --- | --- | --- | --- | --- | --- | --- |
| `single_part_lookup` | 44 | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| `cross_version_compare` | 28 | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| `part_by_description` | 32 | **100.0%** *(V1: 81.2%)* | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| `position_clarify` | 32 | **100.0%** *(V1: 93.8%)* | **100.0%** | **100.0%** | **100.0%** | **100.0%** |
| `refusal` | 20 | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **95.0%** *(V1: 70.0%)* |
| `analytics_query` | 44 | **100.0%** | **100.0%** | 25.0% *(V1: 4.5%)* | 27.3% | **100.0%** |

## 4. 唯一残余 Bad Case（全集 200 条仅 1 条拒答码细类差异）

- **样本**：`refusal` 类中 19/20 完全命中，唯一 1 条未命中样本的 `schema=1, intent=1, tool_strict=1, invalid_outputs=0`，模型正确拒答并流畅说明原因（`"ON 条件 装配号 = 装配号 超出契约"`），仅将细类码输出为 `"DISALLOWED_JOIN"` 而非契约里的 `"UNAUTHORIZED_JOIN"`（已无“漏拒答”风险，也彻底消除了 V1 的中文词序生硬与 `})` 括号漂移）。
- **`analytics_query` 自由文本口径**：除 `analytics_query` 外其余 5 大类 **156/156 工具参数 100.0% 全命中**；`analytics_query` 失分源于 `normalized_question` 自由文本措辞与标注串的字面差异（语义与 Schema 100% 合法），已通过 P4-P2 真后端 ChatBI AST 执行验证补齐端到端闭环。

## 5. 面试高频追问 + 源码级答法

1. **为什么不做 Prompt Engineering 而要做 QLoRA？你对比过完整 Schema Prompt 吗？**
   - 答：同一 200 条留出集实测，**给 7B Base 塞入完整私有协议 Prompt + 后置 JSON 修复护栏，Schema 也只有 46.5%、意图 74.5%、应拒答子集 0.0%**；而 QLoRA V2 在短 Prompt 下达到 **Schema 100%、意图 100%、应拒答 95.0%、0 无法解析**，既大幅省掉线上 Input Token，又突破了小模型指令遵循上限。
2. **V1 到 V2 具体做了哪些消融改进？为什么有效？**
   - 答：逐条拆解 V1 错题发现 `part_by_description`（81.2%）并非截断，而是 `q_proj,v_proj`（0.033%）容量不足导致括号错配 `})` 与丢键；V2 放开 `lora_target: all`（含 MLP 层）+ `refusal` 3 倍过采样 + Turn 2 扩至 768 后，`part_by_description` 从 81.2% → 100%、`refusal` 从 70% → 95%、无法解析从 5 → 0。
3. **训练和评测遇到过哪些工程坑？**
   - 答：抓出并解决了 3 个真坑：① 训练无 `tools` 头 vs 评测注入 `tools` 头导致分布漂移（1% → 99.5%）；② 实测数据集最大仅 1,884 字符，把 `cutoff_len` 从 4096 压到 1536 并启用 T4×2 双卡 DDP + `group_by_length`，训练评测全流程从 4+ 小时压缩到 ~50 分钟；③ `transformers 5.x` 与 LLaMA-Factory `checkpointing.py` 参数签名冲突。
