# 实验成果与简历指标索引

本页区分公开可复跑评测、授权语料历史实验和待补充原始记录的指标。结果仅对应所列数据集、模型与版本。

## 有对应报告的研究结果

| 指标 | 实验口径与结果 | 证据 |
| --- | --- | --- |
| BOM 数据规模 | 授权 W3 的两版 bom_occurrence_v 共 11,670 行、2,623 个料号、546 页 BOM；料号去重口径按原报告 | [千行审表报告 §1](../reports/bench/P2-AUDIT-1000ROW-BENCH.md) |
| 千行审表耗时 | 同机同工作簿、3 Sheet、1,000 行、180 条植入异常；V1 28.523 s、V2 17.607 s，下降 38.27% | [报告 §8](../reports/bench/P2-AUDIT-1000ROW-BENCH.md) · [V2 JSON](../reports/bench/bench_1000row_results_blind_v2.json) |
| 千行异常检测 | V2 blind：TP 180、FP 0、FN 0、F1 1.0；构造期避开检测器阈值。stress 探索组 F1 0.875，覆盖不同难例 | [报告](../reports/bench/P2-AUDIT-1000ROW-BENCH.md) · [脚本](../reports/bench/bench_1000row_audit.py) |
| QLoRA Schema / 意图 | 200 条留出集，Base + Full-Schema Prompt (Guarded) 46.5% / 74.5%，QLoRA V2 (Guarded) 100% / 100% | [四臂消融报告](../data/distill/c1_v2_results/c1_v2_report.md) |
| QLoRA 工具参数 | 严格匹配 54% → 83.5%；归一化 54.5% → 84%；analytics_query 类别严格匹配 25%（44 条） | [四臂消融报告](../data/distill/c1_v2_results/c1_v2_report.md) |
| QLoRA 拒答 | 拒答及拒答码 199/200（99.5%）；应拒答子集 19/20（95%） | [汇总 JSON](../data/distill/c1_v2_results/c1_v2_summary.json) |
| QLoRA 训练方法 | Qwen2.5-7B、4-bit QLoRA，训练 Notebook 与评测脚本 | [Notebook](../data/distill/c1_v2_pack/C1_V2_PartResolver_QLoRA.ipynb) · [配置](../data/distill/c1_v2_pack/qwen25_7b_qlora_v2.yaml) · [评测](../data/distill/c1_v2_pack/eval_c1_v2_dual_gpu.py) |
| 多机型页面路由 | 9 册 6,799 页、2,819 页 VLM 候选；此表衡量分流，逐页准确率需独立真值 | [多机型路由账本](../reports/P2-MULTI-MACHINE-ROUTER.md) |
| OOD 口语与错字 | 授权真后端 20 题，raw 13/20、guarded 20/20 | [Raw JSON](../reports/bench/p4_ood_e2e_raw.json) · [Guarded JSON](../reports/bench/p4_ood_e2e_guarded.json) · [脚本](../backend/evaluation/run_p4_ood_e2e.py) |

千行报告同时保留多轮历史测量；38.27% 专指 §8 的同机 V1/V2 复跑。V1 原始文件保存在报告列明的本地 artifacts 路径，公开仓库提供 V2 JSON 与方法报告。

## 公开可复跑

在仓库根目录完成 [快速体验](../README.md#快速体验) 的依赖安装后运行：

```bash
python -m pytest backend/tests -m "not authorized_data" -q
python backend/evaluation/run_p3_chatbi_eval.py --json chatbi-eval.json
python backend/evaluation/run_p3_groundedrag_eval.py
python backend/evaluation/run_p35_muddlebench_eval.py
```

| 评测 | 固定公开测试口径 |
| --- | --- |
| [ChatBI](../backend/evaluation/run_p3_chatbi_eval.py) | 12 条正向、8 条负向；运行结果以 CI 和逐题 JSON 为准 |
| [GroundedRAG](../backend/evaluation/run_p3_groundedrag_eval.py) | 8 条可回答、4 条拒答样本；检查原文引用 |
| [MuddleBench](../backend/evaluation/run_p35_muddlebench_eval.py) | 配对澄清评测，检查过度澄清与提前写入 |
| [原创采购审表浏览器回归](../frontend/e2e/synthetic-audit.spec.ts) | SYN-PUMP / B / PUMP-STD 的 400 行与 40 条异常，真实 HTTP 与 PDF 响应 |

[CI 日志](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml) 是对应提交的自动化运行记录；测试计数随版本更新。

## 简历数字补证清单

以下为原简历或历史 README 中的数字，待本地核对原始统计与实验产物后纳入核心成果。避免把不同样本集的结果混用。

| 待核对的表述 | 需要补齐的材料 |
| --- | --- |
| 5,180+ 料号 / 1.24 万条证据 | 数据库表名、版次范围、去重规则、计数 SQL、脱敏统计输出；区分 2,623 个料号的 W3 报告口径 |
| 617 页工程图误判下降 95.7%（116 → 5） | 逐页标签、基线/新规则混淆矩阵与运行记录；[路由评测脚本](../backend/evaluation/compare_p2_router.py) 与全册分流账本 |
| 模型路由单次成本下降 50.5%、Token 下降 39.4% | 30 条 HTTP A/B 的脱敏原始账本、模型标识、定价与 Token 口径；[A/B 脚本](../backend/evaluation/run_routing_ab.py) |
| ChatBI 正向 93.3%、越权拦截 95% | 对应完整题集、分母、失败归因与运行版本；现有公开 12+8 题属于另一个口径 |
| 6,000 多候选 → 2,200 条轨迹 | 数据生成、拒绝采样记录、数据集行数与 train/holdout 去重检查 |
| 两轮 Schema 合法率 95% | 多轮定义、样本数、逐轮评测与原始结果；与 200 条留出集单项 Schema 指标区分 |

所有外部模型调用、授权数据统计及训练结果均需对应原始记录与运行条件。公开文档展示脱敏统计，授权原文留在许可范围内。
