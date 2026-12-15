# 安全与合规边界

本文件只记录 `PartResolver` 代码中**实际生效**的安全控制与明确尚未闭环的边界。

## 1. 模型出站 Fail-Closed 门禁

文本规划、ChatBI、视觉解析三通道统一经过 `backend/runtime/model_routing.py::check_egress_allowed(channel, source_status=None)`：

| 优先级 | 条件 | 行为 |
| --- | --- | --- |
| 1 | `PR_OFFLINE_ONLY=1` 或 `PR_MODEL_PROVIDER=local` | 一律拒绝（`offline_mode`），零网络传输 |
| 2 | 文档通道（`vision` / `chatbi`）未显式传状态 | 默认按 `"pending"` 拒绝（Fail-Closed） |
| 3 | `source_status` 不在 `{"approved", "authorized"}` | 拒绝（`source_not_approved`）并记入观测账本 |
| 4 | 视觉模块无法导入统一门禁 | `vision_fallback.py` 返回 `(False, "runtime_unavailable")`（Fail-Closed） |

- `analyze_document()` 与 `run_p2_vision_eval.py` 从 `backend/fixtures/source_registry.synthetic.json` 读取文档级 `permissions.model_processing`（缺失/损坏均返回 `"unknown"` 拒绝）；评测脚本额外要求显式传入 `--allow-remote-vision` 才允许远端调用。

ChatBI 构造函数的来源状态缺省为 `None`，远端模型调用需要显式批准。公开演示从 `SYN:CHATBI:P3@1` 登记项读取 `model_processing` 权限；当前登记未批准该权限，故使用确定性本地计划。`/api/health` 与审表范围元数据使用逻辑标识，目录文件可用性单独列于 `/api/ready`，与来源授权检查分离。

## 2. 受控 ChatBI SQL 沙箱

`backend/partresolver/chatbi.py` 对所有生成 SQL 执行五道确定性检查：

1. `sqlglot` AST 解析，仅允许单条只读 `SELECT`（拒绝 `INSERT`/`UPDATE`/`DELETE`/`DROP`/`PRAGMA`/`ATTACH` 等）；
2. 仅允许访问语义层白名单表与允许的 `JOIN` 关系；
3. 逐表注入行级/范围过滤条件，并强制钳制 `LIMIT <= 100`；
4. SQLite 只读 URI（`mode=ro`）打开连接，并在执行前运行 `EXPLAIN QUERY PLAN` 干跑预检；
5. 越权或超范围问题直接返回结构化拒答码，不执行查询。

## 3. GroundedRAG 引文与证据门禁

- `backend/partresolver/grounded_rag.py` 强制核验每条结论对应的字符级原文偏移与片段；无真实依据时直接返回 `insufficient_evidence`，禁止模型自由发挥。
- **确认落库持锁路径严格零模型调用**：LLM 仅输出可枚举意图（action），落库参数、数量校验与审批状态机全部由确定性后端执行。

## 4. 交易一致性与双人职责分离（SoD）

- **防并发超卖**：`backend/partresolver/reservation.py` 在 `BEGIN IMMEDIATE` 事务内校验可用库存并写入持久化预留行；撤回与驳回通过共用终态出口释放预留。
- **防自申自批**：设置 `PR_REQUIRE_SOD=1` 时，`request.py` 在打开写事务与证据校验**之前**拦截申请人自审/自驳回（返回 `self_approval_forbidden`），避免通过错误信息探测证据状态。

## 5. HTTP 传输与监听安全

- `backend/workbench/server.py::_body()` 强制全局 JSON 请求体上限 `MAX_JSON_BODY_BYTES = 2 MiB`：非法/负 `Content-Length` 返回 `400`，超限返回 `413` 并关闭连接防止请求走私。
- CLI `--host` 默认仅绑定回环地址（`127.0.0.1`）；绑定非回环地址必须显式传递 `--allow-non-loopback`，否则拒绝启动。

## 6. 数据合规与尚未闭环项

- **已落实**：本公开仓库不含任何第三方原厂 PDF 手册、专有 BOM 索引或真实 API 密钥；蒸馏轨迹料号已匿名化至 `900xxxx-xxxx` 合成号段，视觉实测报告文档名已匿名化为 `OEM-DOC-001..005.pdf`。
- **尚未闭环（演示定位边界）**：工作台当前采用前端 `Synthetic Demo Principal` 模拟角色切换，无公网登录、服务端 Session 与速率限制；对外网络部署前需在反向代理/网关层补齐真实认证与限流。


## 7. 采购审表输入与完整性

审表 API 使用服务端默认规则，浏览器 policy 覆盖返回 `policy_managed`；离线 CLI/评测保留严格校验的策略注入。工作簿先检查压缩包条目、20 MiB 文件上限、128 MiB 解压上限、32 MiB 单条目上限、32 个工作表、256 列、50,000 物理行和 500,000 单元格。规则执行最多 5,000 条业务记录，逐行消费并统计覆盖范围。缺少有效数据、遗漏表头、跳过行、无效数量及缺少缓存的公式通过 coverage 返回 COMPLETE / PARTIAL / INVALID；仅 COMPLETE 标记 review_ready。该字段表示输入覆盖完整性，业务异常仍须人工复核。进程级解析超时、内存隔离与企业策略审批属于后续治理。


## 8. 采购审表范围隔离

`GET /api/audit/scopes` 枚举已授权证据库中的有效目录、当前版次、设备配置组合。单一组合可自动确定；多个组合要求显式选择。JSON 与 multipart 审表请求均可携带 scope。证据索引通过参数化 SQL 限定文档及配置，指定版次的引用不得回退到历史版次。报告记录 source_id、document_id、document_version_id、configuration_id 与查阅的历史版次标识。历史独有料号进入部分审查提示。本接口仍是本地模拟业务范围，企业租户授权及不可变内容摘要另行实现。

## 9. 原创合成审表资料

显式 `PR_AUDIT_CATALOGUE=synthetic` 将审表固定到已登记的生成目录；请求级 db_path 覆盖被拒绝，浏览器仅通过对应样本或上传料表审查。PDF 预览限定生成器的六个版本标识，读取前检查 read_local/public_demo、synthetic 标签及数据库记录的 PDF SHA-256。原 W3 路径保持独立；该功能不改变旧备件检索及维修申请的数据来源。
