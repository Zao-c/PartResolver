# mcp_spare_parts — 阶段 3 业务链（本地 MCP，只读 + 待审草稿）

本目录是 PR-MCP-SPARE-PARTS 阶段 3 的最小可复现入口，从**项目根目录**运行。

## 它做什么

一条完整业务链：自然语言查备件 → 走真实本地 MCP stdio 工具 → 回看 BOM 行证据 →
查模拟库存 → 生成**待审核**需求草稿。

## 核心约束：一条 BOM 行

工程确认、库存判定与草稿写入必须指向**同一版次的同一条 BOM 行**。工具在写库前后各校验一次：

| 校验 | 不一致时 |
|---|---|
| `occurrence_id` 与 `evidence_id` 指向同一行 | `citation_identity_mismatch` |
| 该行属于声明版次 | `citation_not_in_claimed_version` |
| 该行位号/配置与提交一致 | `citation_position_mismatch` |
| 库存按**该行料号**判定 | `mock_inventory_insufficient` |
| 写库后回读的行仍是该行 | `server_citation_diverged`（草稿已撤回） |

任一项失败：返回明确原因、**零草稿、零外部投递**。

## 独立申请 = 独立维修单

每次独立调用 `draft_part_request` 都会新建自己的维修单（新 `thread`，`THR:<uuid>`）。
同一库里连续提交 1 件、2 件，得到**两个 Case、两个草稿**，两单都停在 `DRAFT`，
第二单创建后第一单仍通过审批前核验。

需要**续办同一单**时才显式传 `thread`（上一单返回里带该值）。

> 早先固定 `thread='MCP'`，导致每次申请都变成同一 Case 的新修订：第二单把 Case 推到 revision 2，
> 第一单随即核验失败（`revision_superseded_at_write`）。

## 边界（写进代码，不只是文档）

| 项 | 约束 |
|---|---|
| 库存 | 只来自 `fixtures/mock_inventory.json`，每条返回带 `synthetic: true`，绝不称真实库存 |
| 草稿 | 停在 `DRAFT`，不审批、不提报、不对外投递 |
| 资料 | 只读已冻结版次；跨版次不外泄 |
| 演示 | `--store` 指向已存在文件时**拒绝并以退出码 3 退出**，原文件字节不变 |
| 外部系统 | 不依赖 ERP/MES/在线模型 |

## 入口

先按照[根 README](../../README.md#run-it)准备发布目录。在发布目录根执行以下命令。MCP 客户端若支持仓库的 `.mcp.json`，将工作目录设为同一个发布目录。

```powershell
$PY = ".venv/Scripts/python.exe"
$run = New-Item -ItemType Directory -Force ".artifacts/mcp"
$store = Join-Path $run.FullName ("demo-" + [guid]::NewGuid().ToString("N") + ".sqlite")

# 1) MCP stdio 服务（真实 JSON-RPC：initialize / tools/list / tools/call）
& $PY -I -B -X utf8 backend/mcp_spare_parts/server.py --store $store

# 2) 业务链演示（默认自建临时库）
& $PY -I -B -X utf8 backend/mcp_spare_parts/demo.py
```

## 工具

| 工具 | 作用 | 写？ |
|---|---|---|
| `search_spare_parts` | 自然语言查件，返回候选 + 证据（occurrence 由 evidence 反查，同源） | 否 |
| `get_bom_evidence` | 某装配的完整 BOM 行 + 证据 | 否 |
| `check_mock_inventory` | 模拟库存判定（显式 synthetic） | 否 |
| `draft_part_request` | 生成**待审核**需求草稿，严格绑定一条 BOM 行；每次独立申请自成一单 | 是（仅本地库，停在待审） |

草稿工具的 `annotations.readOnlyHint` 为 false，`destructiveHint` 为 false，
并在返回体里带 `external_delivery: false`。
