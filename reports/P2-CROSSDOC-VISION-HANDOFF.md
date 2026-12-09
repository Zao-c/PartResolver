# P2 交接 · Excel+PDF 跨文档审表与扫描件视觉兜底

分支 `feat/p2-crossdoc-vision`（从 `3772252` 切出，`main` 与 Tag `interview-demo-2026-12-09` 未动）。

复跑：`cd backend && python evaluation/run_p2_audit_eval.py`；`python evaluation/run_p2_vision_eval.py --pause 8`。
回归：`python -m pytest backend/tests` → **62 passed**（P1 基线 45 + P2 新增 17）；P2 单文件 20 passed。

## 1. 做了什么，为什么

采购现场拿到一份 Excel 备件清单，要逐行对原厂 PDF 手册核料号、版次、装机量、规格；一页几十行，漏一行就是错单。拆成两个互不依赖的模块：**审表**把 Excel 每个单元格当成一个「断言」，一次读证据库（`w3_versions.sqlite` 的 `bom_occurrence_v`/`bom_evidence_v`，11670 行）同时验证「料号存在吗 / 是当前版次吗 / 数量超装机吗 / 规格一致吗」，任一条不成立就返回**双向指针**（Excel 的 sheet+行号+原始键入值，PDF 的文件+页码+occurrence_id）；**视觉兜底**解决另一半问题——PyMuPDF 遇到纯图页或图内表格取不到字，所以先在页级做几何探测，只有判成「矢量拿不到」的页才渲染成图交给视觉模型，清晰矢量页保持零成本原路径。

三个关键取舍：

- **审表不自动改单**。只产出待人工复核清单（`requires_human_review=true`、`requires_approval=false`）。它读的是冻结证据库、判据是阈值，错了要人兜。
- **「没有对应」和「有对应」必须分开表达**。初版让库里不存在的料号也去引用「最相近记录」的页码，审单员点开会看到一条无关的电流表行——等于伪造证据，还把「溯源完整率」刷成 100%。现在 `trace_status` 分 `complete` / `no_counterpart`（显式 `absent_from_catalogue`，且 `nearest_candidate` 一律 `page=null`、`explicitly_not_evidence=true`），完整率分母只剩「真的声称有页码」的条目。
- **保留矢量主链，只按几何特征降级**。视觉调用约 5–20 s/页、约 $0.001–0.0025/页，矢量页是毫秒级零成本，所以路由只认页面几何（文本量、栅格占比、规则线密度、能否取到行 token），不认文件名。真实回归就来自这里：早期规则只看字符数，把确有 9–12 个料号的 BOM 页 p35 误降级（行数 21→9），改成「有规则线**且**取不到行 token」才降级后恢复。

## 2. 核心入口与数据流（3 个文件）

- [cross_doc_audit.py](../backend/partresolver/cross_doc_audit.py)
  `audit_workbook(source, db_path=None, policy=None)` → `AuditReport.to_dict()` / `.to_review_queue()`
  openpyxl 读 sheet → `map_columns` 归一化表头（中英别名表）→ 每行 `_Auditor` 四条规则 → `EvidenceIndex`（只读 SQLite，`guarded_uri` = `mode=ro&immutable=1`）给出 PDF 侧证据 → `describe_trace` 定 `trace_status` → 报告。
- [vision_fallback.py](../backend/partresolver/vision_fallback.py)
  `inspect_page_mode(target, page_number)` → `classify_page(metrics, policy)` → `analyze_page(page, page_number, policy, chain)`
  几何度量（chars / image_ratio / hlines / vlines / row_tokens）→ 六条有序规则首条命中 → `vector_fast` 直接返回 PyMuPDF 文本与行；`vision_fallback` 渲染 150 dpi（表格页先 `table_crop_rect` 裁到承载表格的内嵌位图）→ 可插拔引擎链（OpenRouter VLM → OCR 占位，不可用则显式 `unavailable`）→ 页级结果含 route_mode / engine / rows / tokens / cost / latency / fallback_reason。
- [workbench/server.py](../backend/workbench/server.py) `Handler._audit_upload` → `POST /api/audit/excel-bom`
  回环 + 同源校验 → 权限 `case:read`（只读权限，不等于审批权）→ JSON 路径或 multipart 上传 → `audit_api.handle_excel_bom_audit`（内部开 `observability.request` 账本，记录 `rows_scanned`/`issue_count`/耗时并回传 `request_id`）→ 人审清单。
## 3. 实测对照

### 3.1 Excel 跨文档审表（一键复跑）

```
cd backend && python evaluation/run_p2_audit_eval.py
```

料表 46 行 / 2 个工作表（中文「采购申请」+ 英文「Maintenance」，两套表头各自映射成功），标注 36 条正常 + 10 条埋雷：

| 指标 | 实测 |
| --- | --- |
| Recall | 10/10 = 100% |
| Precision | 10/10 = 100%（只上报 10 条） |
| 误报 / 漏报 / 错分类 | 0 / 0 / 0 |
| 干净行零误报 | 36/36 |
| 双向溯源完整率 | 8/8（分母=真的声称有 PDF 页的埋雷） |
| 诚实拒答 trace_absent | 2 条（PART_NOT_FOUND，显式 absent_from_catalogue，不计入完整率） |
| PDF 页码命中 | 8/8；occurrence_id 命中 8/8 |
| 耗时 | 1.4–2.4 s（含 11670 行证据库加载 + 46 行比对） |

**溯源真实性我单独验证过，不是只看脚本自报**：把 8 条 `complete` 异常的 `occurrence_id` 逐条回查 `bom_occurrence_v`，页码 8/8 与库中 `pdf_page` 一致，描述业务语义吻合（如 `PROXIMITY SWITCH`、`GAS SPRING NO. G23-100-800N-01`）。

### 3.2 扫描件 / 复杂表视觉兜底（一键复跑）

```
python backend/evaluation/run_p2_vision_eval.py --pause 8
```

15 页真实样本（`backend/evaluation/vision_samples/manifest.json`），覆盖清晰矢量 BOM、纯图扫描、矢量文本残缺+图内大表、图页反例。

**先说要紧的**：本机 OpenRouter key 是 free tier，对单请求做最坏成本预授权（`402 weight_exceeds_budget`），同一张表图 + 同一 prompt 下 1100/1200/1300/1400/1500 全部被拒，1000 偶通偶拒，700 时 1/2 通、600 时 0/2 通——**是浮动配额，不是可调参数**。所以批量复跑里相当一部分页拿不到模型结果，评测脚本把它们如实记为 `fallback_unavailable`（`degraded=true`、`outcome≠ok`、`rows=[]`），既不算 `rescue` 也不算 `correct_refusal`。

正向能力证据（单页实测，可复跑）：

| 页 | 文件（1-based 页码） | A 纯 PyMuPDF | B 路由+视觉 | 结论 |
| --- | --- | ---: | ---: | --- |
| 12 | TP-TBA19-EM-81569-0105.pdf | 0 行（矢量层仅 66 字符表头） | **31 行**，token 1224，$0.0009 | 真实救回 |

首行还原为 `[62:01, K206, 08:02]`，与页面 POSITION SUMMARY 原表逐格一致；该页被路由为 `vision_fallback`，理由是通用几何特征 `no_text_layer: 66 chars under a raster covering 60%`，无任何文件名特例。

矢量侧零成本对照（同一批跑数）：矢量 BOM 页 3 页 A=86 行、B=86 行，耗时 A 约 4 ms / B 约 6–12 ms，Tokens 0、成本 0——证明「保留矢量主链」确实没有为清晰页付任何模型成本。

#### 补充：Colab T4 自部署 `qwen3-vl:8b` 15 页全量批量实测（2026-12-09）

通过 OpenAI 兼容环境变量（`PR_VISION_BASE_URL` / `PR_VISION_MODEL=qwen3-vl:8b` / `PR_VISION_MAX_TOKENS=2048`）完整跑通 15 页真实样本（原始输出见 [P2-VISION-REAL-COLAB.txt](P2-VISION-REAL-COLAB.txt)）：
- **路由分层**：4 页清晰矢量页全走 `vector_fast`（4.7–14.8 ms，**0 Token / \$0**，86/86 行零损失）；11 页光栅/图内表进入 `vision_fallback`，其中 10 页由模型真实读取（31,569 tokens）。
- **拒答与边界验证**：3 页无表扫描/图纸页（p1、p69、p100，纯 PyMuPDF 0 字符）全部输出 **`correct_refusal`**（读取到 257 字符说明文字且未编造任何假 BOM 行）。
- **模型选型实证（8B-Q4 vs 72B 旗舰）**：同一页高密度图内表（`TP-TBA19` p12），72B 旗舰（`qwen2.5-vl-72b`）一次救回 **31 行**（1,224 tokens），而 T4 4-bit 量化的 `qwen3-vl:8b`（默认开 thinking）耗时 92s / 3,393 tokens 仍因思考耗尽预算截断。结论：**8B 量化视觉模型适合报警码抽取与无表拒答，高密度工业参数表需路由给大参数 VLM 或专用表格 OCR**。
## 4. 一个真实 Bad Case（且我保留它不是修掉它）

**输入**：本机 `python evaluation/run_p2_vision_eval.py --pause 8`，15 页真实样本。

**系统实际输出**：`fallback_unavailable` 11 页、`pages actually read by model: 0/15`、tokens total 0、wall B 约 400 s。每一页的 `fallback_reason` 都写着 `provider returned 402: ... weight_exceeds_budget`。

**为什么必须这样输出，而不是想办法凑数字**：`402` 的语义是「该请求的最坏成本预估超过可用额度」。实测该 key `limit_remaining ≈ 49.8`、`is_free_tier=true`，同一张裁切表图 + 同一 prompt 下 `max_tokens` 从 1500 到 1100 全部被拒、1000 偶通偶拒、700 两试一中、600 两试全拒、500 还混入 429——**这是账户档位的浮动配额，不是能靠调参消掉的 bug**。此时如果把「没读到」写成 `rows=[]` 的 `correct_refusal`，就等于把环境故障伪装成业务结论，审单员会以为「这页本来就没有表」。所以 `degraded=true` 时 `outcome` 必须非 `ok`、`rows=[]`、且单独计为 `fallback_unavailable`，`rescue` 只在 `degraded=false` 之后才可能命中。顺带把 402 纳入可重试集合，并在 `max_tokens` 注释里写明实测门槛——但重试只是缓解，不是解释。

**能力本身是否成立**：成立，单页有硬证据。同一天同一账户下，`TP-TBA19-EM-81569-0105.pdf` 第 12 页矢量层只有 66 字符表头，模型读出 **31 行** POSITION SUMMARY（首行 `[62:01, K206, 08:02]`，token 1224，$0.0009），与渲染图逐格一致。所以这条 Bad Case 的定性是「**账户档位限制了批量可复现性，不是能力缺失**」，交接时按这个说法讲，不要含糊成「视觉兜底没用」。

**后续改进方向**（按性价比排序）：1) 换有正余额/高单请求上限的 key（`PR_VISION_MAX_TOKENS` 已可覆盖）；2) 批量跑按页做预算预检，超限直接标 unavailable 而不是重试三次消耗 wall time；3) 表格页用更紧的 `table_crop_rect` pad 降低图 token；4) OCR 引擎（pytesseract/docling）本机未装，是零成本兜底缺口，装上后 402 时能退化到本地 OCR 而不是直接放弃。

## 5. 三个面试高频追问 + 源码级答法

1. **「32 字的长度差异能判成拼写错误吗？Excel 列名五花八门怎么不崩？」**
   → `cross_doc_audit.map_columns` 不是 if-else 猜列名：`COLUMN_ALIASES` 是「字段 → 别名集合」的表，`normalize_header` 先做 NFKC 全半角、去空白、大小写折叠再查表，查不到就记进 `diagnostics.unmapped_headers` 而不是抛错；料号侧 `normalize_part` 保留连字符但剥掉 `A` 前缀（库里 `part_number_raw='A1515495-0100'` 是真实脏数据），相似度用可配置的编辑距离 + token 相似度，阈值在 `policy` 里注入，所以同一份表在 `typo_min_similarity=0.995` 与 `0.10` 下会给出不同结论——这是测试里锁住的契约，不是巧合。

2. **「怎么判断一页 PDF 该走 PyMuPDF 还是 VLM？」**
   → 不靠文件名，靠 `inspect_page_mode` 的几何量：可提取字符数、内嵌图像覆盖面积比、轴对齐规则线数量、以及矢量层能否取到行 token。然后 `ROUTING_RULES` 是六条**有序**规则的首条命中（`raster_scan` → `flattened_vector` → `heavy_raster` → `complex_table` → `sparse_text` → 兜底 `vector_text`），每条返回 `(page_kind, route, reason_template)`，`reason` 会写进结果供事后审计；最后一条必须无条件命中，测试 `test_routing_rules_always_end_unconditionally` 守着这条。阈值全在 `PagePolicy` dataclass，可用 `PR_VISION_*` 环境变量覆盖。

3. **「跨页表格断行 / 表格缩在页面一角怎么办？」**
   → 两件事分开处理。**判定**上，`looks_like_table_grid` 要求「有规则线 **且** 矢量行 token 为 0」才算表格页——只看字符数会把 p35 那种只有 9–12 个料号的正常 BOM 页误降级（实测行数 21→9）。**送图上**，`table_crop_rect` 会选「承载表格的那个内嵌位图区域」而不是用全页 min/max 规则线，因为后者会把旁边的电路图也框进来、整页送入时模型反而判成 `drawing` 返回 0 行；实测裁到 `[48.5, 430.4, 206.2, 757.6]` 后同一 dpi 下从 0 行变 26–31 行。断行本身交给模型的 `rows` 逐行输出，再用 `normalize_table_rows` + `_column_roles`（`COLUMN_SYNONYMS` 列名同义词）映射成统一字段，未匹配的列保留原始 `cells`/`text`，不丢信息。

## 附：本轮实测中被抓出并修掉的真实缺陷（不是补丁凑绿）

1. **伪造证据**：`PART_NOT_FOUND` 把低于阈值的「最相近记录」当 PDF 证据，两个不相干料号指向同一页电流表 → 改为结构化 `absent_from_catalogue`，`page=null`，完整率口径同步拆分。
2. **语义自相矛盾**：所有引擎不可用时 `degraded=true` 但 `outcome` 仍是初始值 `ok`，下游会读成「读成功但零行」→ 改为 `outcome='unavailable'`。
3. **document 入口整条路是坏的**：`analyze_page` 漏传 `page_number`，且 `Document` 在渲染时 `AttributeError`；评测脚本一直传 page 对象所以从未触发 → 入口统一 `_as_page` 解析，并补上回归测试 `test_analyze_page_accepts_a_document_and_forwards_the_page_number`。
4. **截断修复是空转**：`repair_truncated_json` 只从右往左找最后一个 `}`，而截断几乎总发生在 `rows` 的 `[` 之后 `]` 之前，`rfind('}')` 会退到前面字段导致拼出来仍非法 → 改为「记括号栈深度安全边界，从后往前补平衡，首次 `json.loads` 成功即返回」，4 种截断形态离线实测由全 LOST 变为救回 2/2/1/0 行。
5. **双重记账**：`/api/audit/excel-bom` 既进 `_OBSERVED_PATHS` 又由 `audit_api` 自己开账本，一条请求会写两条遥测 → 从观测路径集合里移除并注明原因。

## 附：本次没做到 / 明确留给下一轮

- 视觉批量对照表在本账户下只能给出 `fallback_unavailable` 的诚实结果，**没有**一份「15 页全部可跑」的完整对照表。要给出它，需要换 key 或装本地 OCR，不建议用调参或改判定来「做」出来。
- `SPEC_MISMATCH` 目前基于 token 重叠与度量 token 差异，对「同义不同词」（如 `HEXAGON BOLT` vs `HEX BOLT M16`）仍会误判，需要术语表或向量相似度，属下一轮。
- 审表只支持 `.xlsx/.xlsm`；`.xls` 老格式与多级合并表头未覆盖。
