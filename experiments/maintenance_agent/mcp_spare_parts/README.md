# mcp_spare_parts — 阶段 3 业务链（本地 MCP，只读 + 待审草稿）

本目录是 PR-MCP-SPARE-PARTS 阶段 3 的最小可复现入口，从**项目根目录**运行。

## 它做什么

一条完整业务链：自然语言查备件 → 走真实本地 MCP stdio 工具 → 回看 BOM 行证据 →
查模拟库存 → 生成**待审核**需求草稿。

## 边界（写进代码，不只是文档）

| 项 | 约束 |
|---|---|
| 库存 | 只来自 `fixtures/mock_inventory.json`，每条返回带 `synthetic: true`，绝不称真实库存 |
| 草稿 | 停在 `REVIEW_PENDING`，不审批、不提报、不对外投递 |
| 资料 | 只读已冻结版次；跨版次不外泄 |
| 外部系统 | 不依赖 ERP/MES/在线模型 |

## 入口

```powershell
$PY = ".artifacts\pr-mainline-candidate\r5-install\venv\Scripts\python.exe"

# 1) MCP stdio 服务（真实 JSON-RPC：initialize / tools/list / tools/call）
& $PY -B experiments/maintenance_agent/mcp_spare_parts/server.py

# 2) 业务链演示（默认 P01：495765-0000 / 位号 100 / BOM 481）
& $PY -B experiments/maintenance_agent/mcp_spare_parts/demo.py
```

## 工具

| 工具 | 作用 | 写？ |
|---|---|---|
| `search_spare_parts` | 自然语言查件，返回候选 + 证据 | 否 |
| `get_bom_evidence` | 某装配的完整 BOM 行 + 证据 | 否 |
| `check_mock_inventory` | 模拟库存判定（显式 synthetic） | 否 |
| `draft_part_request` | 生成**待审核**需求草稿 | 是（仅本地库，停在待审） |

草稿工具的 `annotations.readOnlyHint` 为 false，`destructiveHint` 为 false，
并在返回体里带 `external_delivery: false`。