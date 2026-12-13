# 系统架构

本文件描述 `PartResolver` 现役代码的真实分层、依赖方向与请求数据流，并明确区分本地演示替代项与生产边界。

## 1. 模块分层与单向依赖

```text
frontend/ (React + TypeScript 精密工作台)
   │ HTTP JSON / SSE
   ▼
backend/workbench/
   ├── server.py                # HTTP 网关、/api/health & /api/ready、2 MiB 请求体限流、脱敏观测账本
   ├── adapters.py              # 118 行薄门面（仅 re-export，保持测试 monkeypatch 兼容）
   ├── adapter_retrieval.py     # 检索、位号消歧、跨版本比对组装
   ├── adapter_requests.py      # 备件申请草稿、确认落库、SoD 审批与撤回/驳回
   └── adapter_audit_assets.py  # 跨文档审表、ChatBI、GroundedRAG、资产导入
   │ 严格单向调用（AST 验证无环）
   ▼
backend/runtime/
   ├── routing.py               # 三级分级路由（Tier 0 规则 → Tier 1 轻量 → Tier 2 旗舰）
   ├── model_routing.py         # 统一出站门禁 check_egress_allowed()、远端调用与回退记账
   ├── graph.py                 # LangGraph 维护工作流（只读检索 / 澄清 / 建单确认边界）
   └── observability.py         # X-PR-Request-ID 贯穿延迟拆解、Token usage 与拒答原因账本
   │
   ▼
backend/partresolver/
   ├── retrieve.py              # 三段式确定性检索（normalize_query → recall_candidates → rerank_and_gate）
   ├── query_guard.py           # OOD 错字/空格/全角无损归一化 + 模型 JSON 有限修复
   ├── cross_doc_audit.py       # 采购 Excel vs BOM 审表（OSA 换位距离 + 11 类中英零件类别互斥）
   ├── vision_fallback.py       # 几何路由校准 + 源码台账门禁 + OCR/VLM 降级链
   ├── chatbi.py / grounded_rag.py  # sqlglot AST 只读沙箱 + 字符级原文偏移引文核验
   └── request.py / reservation.py  # SQLite BEGIN IMMEDIATE 持久化库存预留 + SoD 硬门禁
```

## 2. 关键请求数据流

1. **查件与跨版本比对**：`server.py` 生成 `X-PR-Request-ID` → `routing.classify()` 先拦截复杂特征（多版本/多位号/复合词 → Tier 2），再匹配精确料号（Tier 0，0 Token），其余归入 Tier 1 → `retrieve.search()` 执行确定性检索与跨装配 `(assembly, position, part_no, occurrence_id)` 行身份消歧 → 返回带页码/证据 ID 的结果或显式拒答。
2. **备件申请与审批闭环**：申请草稿在 `BEGIN IMMEDIATE` 单事务内同时写入 `part_request` 与 `inventory_reservation` 活跃行（按 `on_hand - SUM(active_reserved)` 防止并发超卖）；审批与驳回前在事务外先行执行 SoD（`PR_REQUIRE_SOD=1`）检查；撤回与驳回走统一终态出口释放预留。
3. **跨文档审表与多模态解析**：Excel 行经 `cross_doc_audit.py` 核对料号、版次、数量与规格（含 11 类零件类别互斥检查）；PDF 页面经 `vision_fallback.py` 几何路由筛选，仅在来源台账 `model_processing` 为 `authorized`/`approved` 且非离线时允许远端视觉调用。

## 3. 本地替代项与生产边界

| 组件 | 当前仓内实现 | 生产落地替换方向 |
| --- | --- | --- |
| 持久化与热备 | 本地 SQLite（`BEGIN IMMEDIATE` + `conn.backup()` 热备校验） | PostgreSQL / 企业 ERP 数据库 |
| 身份与权限 | 前端 `Synthetic Demo Principal` 演示角色切换 + 服务端权限映射 | 企业 OIDC / JWT 网关与服务端 Session |
| 库存与工单 | 合成库存快照 + 本地持久化预留表 + 模拟工单接收方 | 真实 ERP / CMMS 接口对接 |
| 授权图册语料 | 仓内仅含匿名合成夹具；私有语料测试由 `@authorized_data` 隔离 | 客户本地只读挂载授权手册与受控内网模型 |
