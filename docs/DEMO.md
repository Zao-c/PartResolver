# 功能演示

使用 [README](../README.md#快速体验) 启动本地工作台，选择合成采购目录和内置问数、设备选型样本。

## 跨文档审表

1. 打开 `/cross-document-audit`，选择 SYN-PUMP / B / PUMP-STD。
2. 点击“加载演示料表”，查看 400 行采购记录与 40 条植入异常。
3. 点击“打开合成 PDF 依据”，核对 Excel 行号、PDF 页码和原文。

## 受控 ChatBI

1. 打开 `/controlled-questions`，点击“BOM 关联库存”。
2. 展开 SQL 诊断，查看原始 SQL、AST 改写后的 SQL、范围过滤与 LIMIT。
3. 点击“越权拦截”，查看拒答码；点击“预检执行计划”，查看执行计划。

## GroundedRAG 设备选型

1. 在受控问数与选型页面点击“不合规原因”，核对 PDF 原文引用。
2. 点击“合规型号”，查看 Excel 选型依据。
3. 点击“无依据拒答”，查看证据不足时的响应。

完整维修申请流程使用已登记的授权资料，参见 [本地授权演示](../tools/release/CLEAN_START.md)。实验方法与结果见 [基准评测](BENCHMARKS.md)。

## 浏览器截图

公开 CI 的浏览器测试自动输出 `demo-screenshots` artifact（通过测试后上传），包括：

- `synthetic-audit.png`：原创合成采购审表结果及证据入口。
- `p4-chatbi.png`：受控问数及 AST 改写。
- `p4-chatbi-refusal.png`：越权拒答。
- `p4-rag.png`：带原文证据的设备选型。

从 [Actions](https://github.com/Zao-c/PartResolver/actions/workflows/ci.yml) 选择对应成功运行，下载截图文件包。截图与该次运行的提交对应。

本地复现：先按 README 启动公开模式服务，另开终端执行（Linux/macOS）：

```bash
cd frontend
npx playwright install chromium
CI=1 PR_FRONTEND_URL=http://127.0.0.1:8765 PR_AUDIT_CATALOGUE=synthetic P4_SCREENSHOT_DIR="$PWD/../.artifacts/demo/screenshots" npm run test:e2e -- p4-audit-chatbi-rag.spec.ts synthetic-audit.spec.ts --grep "runs ChatBI examples|shows grounded PDF|audits original synthetic"
```

Windows PowerShell 设置相同四个环境变量后运行 npm 命令，截图目录使用绝对路径。CI=1 使 Playwright 使用其安装的 Chromium。
