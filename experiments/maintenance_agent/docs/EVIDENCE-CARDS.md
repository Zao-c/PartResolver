# 四类岗位的 PartResolver 面试证据卡

先从仓库根目录执行五分钟演示。对外可以用合成描述和匿名示例解释机制，原厂资料的展示授权查 [来源台账](../fixtures/source_registry.synthetic.json)。

~~~powershell
$runner = 'experiments/maintenance_agent/run.py'
$tests = 'archive/local-experiments/pr_maintenance_r04_acceptance2/run_suite.py'
python -B experiments/maintenance_agent/demo/five_minutes.py
~~~

## AI 应用工程

**可以讲。** 我把备件查询拆成检索、证据校验、人工确认和审批。LangGraph 管理每次观察的状态，四个只读工具供编排调用。工具异常、预算耗尽和权限不足在进入业务写入前处理。

**拿证据。** 五分钟演示的 F01 两次观察能回放。下面的测试覆盖工具白名单、失败、预算和跨进程恢复。

~~~powershell
python -B $tests experiments/maintenance_agent/tests/test_r03_runtime.py
~~~

**讲到这个程度。** 能画出一条状态迁移，说明版本与确认分别存在哪里，再指认 Trace 里的实际工具和返回状态。模型层使用 scripted provider，真实 LLM 效果待测。 [图与工具入口](../runtime/graph.py)

## 搜索、NLP 与 RAG 算法

**可以讲。** 中文归一化帮助召回英文 BOM。料号、装配和位号随后被解释为独立约束。即使检索结果包含正确料号，只要位置未确定或原厂依据不够，业务仍进入待补证。

**拿证据。** R06 有 8 条明确目标的排序查询，Top-1 与 Recall@5 各为 8/8。业务另计核心 30/30、闭环 14/14、补充负例 10/10。排序子集范围很窄，可讲设计和口径，领域重排优势与更广泛查询的效果待测。 [R06 公开汇总](../../../reports/maintenance-rounds/R06/pr_maintenance_r06_acceptance/PUBLIC-SUMMARY.json)

~~~powershell
python -B $runner trace '359241-0228' --version 2003
python -B $runner order
~~~

**讲到这个程度。** 能解释为什么排名、证据命中和可出单属于三件事；能说清楚同料号跨位号时用什么字段判断真正的命中。 [检索与门禁源码](../partresolver/retrieve.py)

## FDE 交付工程

**可以讲。** 我用研判中的真实故障来验收。版本换了就挡住旧审批，复核任务失败时以后重试原事件，回执丢了先确认原工单，再补回执。每一步核对实际表和原 ID。

**拿证据。** 模拟回执丢失的恢复演练提供完整命令。公开测试同时覆盖换版、任务失败、幂等与串单。 [恢复演练](OPERATIONS.md#恢复演练)

~~~powershell
python -B $tests experiments/maintenance_agent/tests/test_r05_acceptance.py
~~~

**讲到这个程度。** 能独立启动，演示一次错误和恢复，解释为什么 HTTP 或命令返回失败时仍可能已经创建工单。客户现场成效和工时收益尚未测量。

## 工业垂类 AI

**可以讲。** 同一标签料号能对应三个安装位号，人员必须选本次对应的 BOM 行。原厂资料中的 BOM 量与本次工程师确认的采购量分字段保存。审批绑定当前证据版次、位号和确认数据。

**拿证据。** 五分钟演示的 P01 BOM 用量 4、本次需求 1 件；F01 同一 Case 先缺位号、后补证。版次、位号、原始页和回执都能按记录关联。

~~~powershell
python -B $runner anchors
python -B $runner bracket
python -B $tests experiments/maintenance_agent/tests/test_r04_rework11.py::TestUnitCannotBeOmitted::test_omitted_unit_is_refused
~~~

**讲到这个程度。** 能从工程师输入解释配置、装配、位号、文档版本和料号为什么各自必需，再演示缺失字段如何拦截写入。验证范围是 A1 演示配置、两版本地资料、模拟库存和模拟身份，支架等待正式图纸与授权。 [验收报告](../../pr_maintenance_r07_acceptance/ACCEPTANCE.md)
