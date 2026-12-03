# PartResolver · 维修与备件决策 Agent

把维修描述转成带原厂 BOM 依据的待审核备件单。工程师确认料号、版次、位号和数量后，模拟接收端生成工单和回执。维修单、需求单、证据与审计可以回放。

## 五分钟演示

在 Windows PowerShell 中，从项目根目录运行。演示使用本机的已授权资料和临时 SQLite。

~~~powershell
Set-Location 'D:/work/Tetra Pak Project'
$env:PYTHONIOENCODING = 'utf-8'
python -B experiments/maintenance_agent/demo/five_minutes.py
~~~

| 步骤 | 屏幕上会看到什么 |
|---|---|
| 1–2 | 环境自检与两个证据锚点。P01 的 BOM 与图纸分别在 481、480 页，F01 分别在 469、468 页。 |
| 3 | P01 垫圈从描述到草稿。BOM 行用量 4，本次需求 1 件。未审批时零投递，批准后对账为 1 工单、1 回执、1 复核任务。 |
| 4–5 | F01 标牌缺位号时停在待补证。只补 A022.1，原维修单进入修订 2 并生成一张草稿。 |
| 6 | 对照草稿与核验证据身份，回放审批及工单回执。F01 的阻断和恢复保留在同一维修单。 |

所有步骤符合预期时，最后一行是 All six steps behaved as documented. 命令失败、结果缺失或写入不符时，脚本会报步骤并非零退出。运行结束后自动移除临时业务库。

## 常用入口

~~~powershell
$runner = 'experiments/maintenance_agent/run.py'
python -B $runner --help
python -B $runner doctor --strict
python -B $runner anchors
python -B $runner trace "359241-0228" --version 2003
python -B $runner negative
~~~

要保存业务库并亲自重放 F01，运行 [操作手册的恢复演练](docs/OPERATIONS.md#恢复演练)。它给出每条命令、应看到的状态，以及回执丢失后的对账操作。

## 浏览器查件工作台（R09）

一个命令启动本机服务。默认只监听回环地址，并使用**独立**的模拟业务库，不碰 R01–R07 的历史库。

~~~powershell
cd experiments/maintenance_agent
python -B -m workbench.server
# 浏览器打开 http://127.0.0.1:8765/
~~~

指定库与端口（验收用）：

~~~powershell
python -B -m workbench.server --store "D:/work/Tetra Pak Project/experiments/pr_maintenance_r09/workbench/acceptance.sqlite" --port 8765
~~~

界面分三栏：左栏装配路径与候选，中栏上部装配图、下部 BOM 清单（可切换检索追踪），右栏证据与确认。
BOM 用量（来自 BOM 行）与本次申请量（来自工程师确认）分开显示。

**身份由服务端判定。** 页面上的身份选择只提交一个 id，权限由 `partresolver/policy.py` 解析：
技师可以查件；生成草稿需要工程师确认人；审批与提报需要工程师；审计回放需要审计员。
伪造确认人、未知身份、越权审批都会被拒绝，并给出实际原因。

**图纸用真实原厂页。** 2026-11-23 负责人授权公开演示手册图纸（`public_demo: authorized`，
记录见 [授权台账](fixtures/source_registry.synthetic.json)，`redistribution` 仍为 denied）。
中栏直接渲染原厂装配图与 BOM 页，可一键切换，页脚显示「原厂资料 · 已授权」与 PDF 字节核验。
渲染前仍强制经过 `sources.require_path(..., "public_demo")` 闸门；若权限回退或渲染失败，
界面自动降级为合成示意图并说明原因，不会静默假装。

**热点标号仍待核对。** 原厂图的气球数字是矢量路径而非文本（第 480 页文本层仅 6 个 span），
坐标级高亮需人工标定，界面标为「热点标号待核对」。

浏览器一键验收（需要能启动 Chromium 的机器）：

~~~powershell
node experiments/pr_maintenance_r09/tools/browser_acceptance.js
~~~

## 资产级选件与改装记录（R10）

R10 在同一工作台增加**合成资产选择器**与**装机/改装履历**校验（`fixtures/asset_bindings.synthetic.json` + `partresolver/asset_context.py`）：

- **双资产对照**：同一句维修描述（如「摆动滚轮磨损，申请更换滚轮」），选 `A1-SYN-01`（原装 `0150S`）返回 `2523928-0000`，选 `A1-SYN-02`（改装记录 `RF-2026-0200S` -> `0200S`）返回 `2543086-0000`，均锚定原厂 `issue-B` 第 183 页位号 `130` 与第 182 页装配图。
- **待补证阻断与恢复**：缺少资产编号、未知资产或改装记录缺依据/未生效/冲突时，阻断至 `NEEDS_EVIDENCE` 且零草稿零投递；工程师补证激活后可恢复同一 Case（修订+1）。
- **审批后资产事实复核**：即使 PDF 版次不变（仍为 `issue-B`），只要资产装机/改装事实发生变更，入队（`dispatch.enqueue`）与投递（`dispatch.deliver`）都会重新校验 `asset_fact_digest` 并阻断旧审批单。

R10 定向与浏览器验收命令：

~~~powershell
python -B -m pytest experiments/maintenance_agent/tests/test_r10_asset_context.py -v
node experiments/pr_maintenance_r10/tools/browser_acceptance.js
~~~

## 从哪里读源码

| 读什么 | 入口 |
|---|---|
| 用户命令和业务链 | [run.py](run.py) · [partresolver/cli.py](partresolver/cli.py) |
| 工具白名单、Case 修订和工程核验 | [runtime/graph.py](runtime/graph.py) · [partresolver/case.py](partresolver/case.py) |
| 检索候选、原厂依据和写入前复核 | [partresolver/retrieve.py](partresolver/retrieve.py) · [partresolver/request.py](partresolver/request.py) |
| 人工审批、发件箱与接收回执 | [partresolver/approval.py](partresolver/approval.py) · [partresolver/dispatch.py](partresolver/dispatch.py) |
| 浏览器工作台（R09） | [workbench/server.py](workbench/server.py) · [workbench/adapters.py](workbench/adapters.py) · [workbench/static/index.html](workbench/static/index.html) |
| 冻结评分与纠错复验 | [evaluation/contract.py](evaluation/contract.py) · [evaluation/runner.py](evaluation/runner.py) · [evaluation/correction.py](evaluation/correction.py) |
| 复跑与面试讲法 | [验收报告](../pr_maintenance_r07_acceptance/ACCEPTANCE.md) · [岗位证据卡](docs/EVIDENCE-CARDS.md) · [面试技术栈](../../docs/career/PARTRESOLVER-INTERVIEW-TECH-STACK.md) |

公开测试从仓库根目录执行。测试入口附带历史库只读保护。

~~~powershell
python -B archive/local-experiments/pr_maintenance_r04_acceptance2/run_suite.py
~~~

R07 独立终验实测全量回归 453/453，已注册命令 22/22。 [终验记录](../pr_maintenance_r07_acceptance/ACCEPTANCE.md)

## 数据、评测和展示边界

- 本机证据读取使用只读 W3 版本库，含 2003 和 issue-B 两版、合计 11,670 条 BOM 行。公开展示与截图按来源授权台账执行。工业 PDF 和 W3 并未批准公开演示。 [授权台账](fixtures/source_registry.synthetic.json)
- 人员身份、库存和工单接收端是模拟数据。模型建议来自 scripted provider，经 schema 校验与规则约束。当前验证覆盖本机 SQLite。
- R06 在独立合成集上完成核心 30/30、闭环 14/14、补充负例 10/10。明确目标的排序子集 8 条，Top-1 和 Recall@5 均 8/8。排名和业务闭环分别统计。 [R06 公开汇总](../../reports/maintenance-rounds/R06/pr_maintenance_r06_acceptance/PUBLIC-SUMMARY.json)
- 支架场景等待独立图纸和授权。离线人机对比、客户现场成效和真实 LLM 效果尚未测量。本机 PostgreSQL 未验证。
