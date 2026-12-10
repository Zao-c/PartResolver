# P2 页面路由校准

## What & Why

旧规则在横线、竖线各至少 12 条、文本少于 600 字符且没有 BOM 行 token 时判为 `complex_table`。1 pt 的绝对容差会把短斜线算作横竖线，装配轮廓和引线也会推高计数。规则没有检查正交线能否形成多行多列的网格。

新规则只复核旧复杂表候选。按斜率和绝对容差统计方向，计入 Bézier 曲线，并用非正交路径的包围盒面积排除局部厂标。独立短编号只作为引线标注的辅助信号，因为很多真实位号已经路径化。多条长线重复交会、位图覆盖偏高或几何超预算时保留兜底。扫描和路径化文字的优先级沿用原规则，所有新增阈值集中在 `PagePolicy`。

**源码入口**　[策略与特征](../backend/partresolver/vision_fallback.py) · [确定性测试](../backend/tests/test_p2_crossdoc_vision.py) · [离线对比脚本](../backend/evaluation/compare_p2_router.py)

## 617 页离线 A/B

原版 `TP-A1-SPC-85603-0106.pdf`，SHA-256 前缀 `5360c5c1f26c`，PyMuPDF 1.26.5。同一 PDF 分别跑关闭和开启消歧的策略。用缩略图核对了旧策略的 145 张复杂表候选。

| 指标 | 优化前 | 优化后 |
| --- | ---: | ---: |
| `vector_text` | 316 | 316 |
| `raster_scan` | 1 | 1 |
| `complex_table` | 145 | 35 |
| `engineering_drawing` | 0 | 110 |
| `flattened_vector` | 141 | 141 |
| `sparse_text` | 14 | 14 |
| `heavy_raster` | 0 | 0 |
| 工程图误判复杂表（人工核对） | 116 | 6 |
| 全部 VLM 兜底候选 | 301 | 191 |
| 全册路由扫描耗时（单次） | 60.724 s | 59.862 s |

工程图误触发少了 **110 页（94.8%）**，全部兜底候选少了 **36.5%**。耗时为本机单次路由测量，模型调用为 0。15 页评测集的真扫描兜底召回 **2/2 → 2/2**，内嵌复杂表兜底召回 **1/1 → 1/1**。唯一切换的是无表装配图 PDF 第 20 页，`complex_table → engineering_drawing`。后端全量 **99 passed**。

```powershell
python -B backend/evaluation/compare_p2_router.py data/private/tetrapak/raw/TP-A1-SPC-85603-0106.pdf --json .artifacts/p2-router-ab.json
python -B backend/evaluation/run_p2_vision_eval.py --no-vision
python -B -m pytest backend/tests -q
```

## 真实边界 Bad Case

PDF 第 **2 页**，中央机器总装图，装机位号 **040** 的引线指向中部平台。该页有 56,419 个矢量对象，超出 20,000 个对象的几何检查上限，旧判定仍送入 `complex_table`。剩余 6 张工程图中还有端子网格与小幅扫描图。原厂截图仅保留在本机。

## 面试追问

1. **为什么轴对齐线够多仍不足以判表？** 工程轮廓同样包含正交线，表格的额外证据是长横竖线在不同坐标反复交会。
2. **为什么短位号只做辅助？** 曲线气泡内的编号可能已转成轮廓，矢量文本提取为空。图形方向和覆盖范围仍可提供证据。
3. **如何证明节省候选且不漏真表？** 同源逐页 A/B 统计路由变化，人工核对改判页，并用冻结清单分别量扫描与复杂表的兜底召回。
