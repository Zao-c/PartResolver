# PartResolver · 3 分钟演示指南

本指南面向招聘方和技术面试。演示采用原创合成工业数据以及仓内选型和 ChatBI 样本，运行真实前后端。启动步骤见 [README](../README.md#快速体验)。

## 演示顺序

| 时间 | 操作 | 讲解重点 |
| --- | --- | --- |
| 0:00–0:45 | 打开 /cross-document-audit，选择 SYN-PUMP / B / PUMP-STD，加载演示料表 | 400 行采购记录、40 条植入异常；Excel 行与 PDF 依据关联 |
| 0:45–1:00 | 打开一条“打开合成 PDF 依据”链接 | 原文来源、页码与证据边界 |
| 1:00–1:45 | 进入 /controlled-questions，点击“BOM 关联库存”，展开 SQL 诊断，再点击“越权拦截” | AST 改写、范围过滤、JOIN、LIMIT、拒答码 |
| 1:45–2:15 | 点击“不合规原因”，查看原文引用，再点“无依据拒答” | PDF 页码、Excel 引用与证据不足的反馈 |
| 2:15–3:00 | 打开 [实验索引](BENCHMARKS.md) 与 QLoRA 四臂消融报告 | 基线、数据规模、工具参数、拒答指标以及实验边界 |

可选补充：有合法授权资料的本地环境，可展示查件、位号澄清、审图和模拟工单。公开录屏仅使用原创合成资料。

## 真实截图采集

公开 CI 的浏览器测试自动输出 `portfolio-screenshots` artifact（通过测试后上传），包括：

- `synthetic-audit.png`：原创合成采购审表结果及证据入口。
- `p4-chatbi.png`：受控问数及 AST 改写。
- `p4-chatbi-refusal.png`：越权拒答。
- `p4-rag.png`：带原文证据的设备选型。

从 [Actions](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml) 选择对应成功运行，下载 artifact。确认内容完整、可公开后，可将精选 PNG 提交到 `docs/screenshots/`，并在 README 开头引用。截图应来自对应提交的实际运行。

本地复现：先按 README 启动公开模式服务，另开终端执行（Linux/macOS）：

```bash
cd frontend
npx playwright install chromium
CI=1 PR_FRONTEND_URL=http://127.0.0.1:8765 PR_AUDIT_CATALOGUE=synthetic P4_SCREENSHOT_DIR="$PWD/../.artifacts/portfolio/screenshots" npm run test:e2e -- p4-audit-chatbi-rag.spec.ts synthetic-audit.spec.ts --grep "runs ChatBI examples|shows grounded PDF|audits original synthetic"
```

Windows PowerShell 设置相同四个环境变量后运行 npm 命令，截图目录使用绝对路径。CI=1 使 Playwright 使用其安装的 Chromium。

## 录屏与发布准备

按演示顺序录制真实浏览器，使用 1080p 或 1440p、100% 页面缩放；优先展示审表 → 原页、ChatBI → 拒答两个完整操作。将简短 GIF 与 2–3 分钟视频链接置于 README，明确合成数据与本地模拟身份。最终合并验收后再发布版本标签与 Release，记录实际 CI、启动步骤和对应截图。
