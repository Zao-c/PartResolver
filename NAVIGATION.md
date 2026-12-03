# PartResolver 仓库导航

第一次使用，从[根 README](README.md#run-it)准备授权资料、安装依赖并启动服务。正式界面和旧调试台共用同一后端。

## 交付保留项

| 项目 | 用途 |
| --- | --- |
| [backend/](backend/) | 正式服务、查件 CLI、授权与证据校验、工程规则、审批、模拟投递和 MCP |
| [frontend/](frontend/) | 正式工作台源码、npm 锁文件和浏览器测试 |
| [tools/release/](tools/release/) | 从 Git 源码准备洁净发布目录、五分钟演示、浏览器 PDF 夹具 |
| [backend/tests/](backend/tests/) | 正式后端产品回归，覆盖导入、审图、库存、工单和发布演示 |
| [backend/evaluation/](backend/evaluation/) | 评测样本冻结、纠错复验和本机 HTTP 业务评测 |
| [experiments/maintenance_agent/tests/](experiments/maintenance_agent/tests/) | 历史回归。旧入口和 W6 兼容代码继续保留 |
| [reports/](reports/) | Git 已跟踪的专项验收报告。运行日志、原图和截图按授权在本机留存 |
| [pyproject.toml](pyproject.toml)、[uv.lock](uv.lock)、[requirements-tetra.txt](requirements-tetra.txt) | 早期工程基线复现入口使用。正式后端依赖说明在 [backend/pyproject.toml](backend/pyproject.toml) |
| [AGENTS.md](AGENTS.md)、[VS Code 工作区](tetrapak-code.code-workspace)、[MCP 配置](.mcp.json) | 仓库协作、源码导览和可选本机 MCP 启动 |

## 本机文件如何处置

| 处置 | 范围 |
| --- | --- |
| **保留并外置** | 授权 PDF、冻结 SQLite、评测输入、已核验的 wheel 集和 SHA 清单。按根 README 的目录约定准备，独立保管 |
| **单独保管** | 本机凭证、证书和嵌套 Git 仓库。按资料所有权和用途处理，免于随交付打包 |
| **归档** | 历史任务书、旧验收证据、早期源码和评测。`src/`、`scripts/`、`tests/` 按同一套早期工具链维护；`prcore/` 和 `w3_agent_workflow/` 需要独立核对旧入口后成组迁移 |
| **可删** | 已停止使用的 pip 解包、测试生成的临时库、pytest 和 Python 缓存、可重建的前端构建目录。删除前核对路径和占用。依赖安装缓存如果是唯一可用离线副本，先留作复现资产 |

开发和验收生成的临时库、测试证据及报告统一写到 `.artifacts/` 或工具声明的输出目录。交付从明确的 Git 版本和根 README 开始。本地归档和授权资料按需另行提供。

历史导航和旧命令可从前一版本的 Git 记录查阅。
