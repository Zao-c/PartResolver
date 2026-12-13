"""Replay the same real-BOM Zipf workload with sheet caching off and on."""
from __future__ import annotations

import argparse
import math
import random
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import fitz

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import config, evidence
from partresolver.drawing_cache import DrawingCache

PDFS = {
    evidence.V2003: config.ROOT / "data/private/tetrapak/raw/TP-A1-SPC-85603-0106.pdf",
    evidence.VISSUEB: config.W3_PDF_ISSUE_B,
}


def bom_population():
    with closing(evidence._connect()) as conn:
        rows = conn.execute("""
            SELECT o.document_version_id AS version, o.assembly_number, COUNT(*) AS rows
            FROM bom_occurrence_v o
            WHERE EXISTS (
                SELECT 1 FROM bom_page_v p
                WHERE p.document_version_id = o.document_version_id
                  AND p.assembly_number = o.assembly_number AND p.pdf_page = o.pdf_page
            )
            GROUP BY version, o.assembly_number
            ORDER BY rows DESC, version, o.assembly_number
        """).fetchall()
    population = [(row["version"], row["assembly_number"]) for row in rows]
    count = sum(row["rows"] for row in rows)
    if count != 11670 or set(version for version, _ in population) != PDFS.keys():
        raise ValueError("the benchmark requires the complete two-version BOM corpus")
    return population, count


def zipf_trace(population, count, seed):
    top = math.ceil(len(population) * 0.2)
    lo, hi = 0.0, 4.0
    # Find the exponent for a theoretical 80% of requests in the top 20%.
    for _ in range(40):
        exponent = (lo + hi) / 2
        weights = [rank ** -exponent for rank in range(1, len(population) + 1)]
        if sum(weights[:top]) < 0.8 * sum(weights):
            lo = exponent
        else:
            hi = exponent
    trace = random.Random(seed).choices(population, weights=weights, k=count)
    hot_set = set(population[:top])
    head_share = sum(request in hot_set for request in trace) / count
    return trace, exponent, head_share


def locate(request):
    version, assembly = request
    result = evidence.locate_drawing_page(assembly, version, pdf_path=PDFS[version])
    if not result.get("pdf_sha256") or result["pdf_sha256"] != result["expected_pdf_sha256"]:
        raise ValueError("a verified PDF snapshot is required for every query")
    return result


def hits(stats):
    return stats.memory_hits + stats.disk_hits


def replay(trace, cache, sqlite_path):
    latencies = {"A": defaultdict(list), "B": defaultdict(list)}
    verdicts = Counter()
    persisted_probe = None
    for index, request in enumerate(trace, 1):
        before = cache.stats()
        times, results = {}, {}
        # Alternate AB/BA for each query to balance host and file cache effects.
        for arm in ("AB" if index % 2 else "BA"):
            with patch.object(evidence, "drawing_match_cache", return_value=cache if arm == "B" else None):
                started = perf_counter()
                results[arm] = locate(request)
                times[arm] = perf_counter() - started
        if results["A"] != results["B"]:
            raise AssertionError(f"cache changed the drawing locator result at request {index}")
        after = cache.stats()
        if after.misses > before.misses:
            cohort = "冷"
            persisted_probe = (request, results["A"])
        elif hits(after) > hits(before):
            cohort = "热"
        else:
            cohort = "无需比对"
        verdicts[results["A"]["found"]] += 1
        for arm in ("A", "B"):
            latencies[arm][cohort].append(times[arm])
        if index % 25 == 0 or index == len(trace):
            print(f"{index}/{len(trace)} paired queries", flush=True)

    if persisted_probe is None:
        raise ValueError("the workload did not exercise sheet comparisons")
    request, expected = persisted_probe
    reopened = DrawingCache(sqlite_path=sqlite_path)
    with patch.object(evidence, "drawing_match_cache", return_value=reopened):
        actual = locate(request)
    probe_stats = reopened.stats()
    if actual != expected or not probe_stats.disk_hits or probe_stats.misses:
        raise AssertionError("a fresh cache did not reuse the persisted comparisons")
    return latencies, cache.stats(), verdicts, probe_stats.disk_hits


def ms_percentiles(values):
    if not values:
        return "— | —"
    ordered = sorted(values)
    return " | ".join(f"{ordered[math.ceil(len(ordered) * p) - 1] * 1000:.2f}"
                      for p in (0.50, 0.95))


def report(count, seed):
    population, bom_rows = bom_population()
    trace, exponent, head_share = zipf_trace(population, count, seed)
    with TemporaryDirectory(prefix="partresolver-drawing-bench-") as directory:
        sqlite_path = Path(directory) / "drawing.sqlite"
        latencies, stats, verdicts, disk_probe = replay(trace, DrawingCache(sqlite_path=sqlite_path), sqlite_path)
    rows, throughput = [], []
    for arm, values in latencies.items():
        all_times = [value for cohort in values.values() for value in cohort]
        elapsed = sum(all_times)
        rows.append(f"| {arm} | 全部 | {count} | {ms_percentiles(all_times)} |")
        for name in ("冷", "热", "无需比对"):
            times = values[name]
            rows.append(f"| {arm} | {name} | {len(times)} | {ms_percentiles(times)} |")
        throughput.append(f"| {arm} | {count / elapsed:.2f} | {elapsed:.2f} |")
    compare_count = hits(stats) + stats.misses
    compared_queries = count - len(latencies["B"]["无需比对"])
    return "\n".join([
        "# P1 图纸比对缓存 Zipf 压测", "",
        f"输入为 {bom_rows:,} 条真实 BOM 记录，按版次与 PDF 页关联 BOM 页表，"
        f"归并为 {len(population)} 个版次 × 装配定位键。以关联行数降序定排名，同数按版次和装配键排序。"
        f"Zipf 指数 {exponent:.4f}，理论前 20% 权重 80%，实测占 {head_share:.1%}。"
        f"种子 {seed}，每组 {count} 次，覆盖 {len(set(trace))} 个定位键。", "",
        "A 组关闭缓存，B 组从空的 1,024 项内存 LRU 与临时 SQLite 启动。"
        f"同一请求逐对交替按 AB／BA 顺序调用现役 `locate_drawing_page`。PyMuPDF {fitz.VersionBind}。"
        "计时含 BOM 元数据读取、PDF 读取与 SHA 校验、邻页搜索和必要的图面比对。", "",
        f"B 组比对缓存命中 **{hits(stats)}/{compare_count}（{hits(stats) / compare_count:.2%}）**，"
        f"内存 {stats.memory_hits}，SQLite {stats.disk_hits}，未命中 {stats.misses}。"
        f"共 {compared_queries}/{count} 个请求进入图面比对。"
        f"另用空内存实例重开同一 SQLite，复用 {disk_probe} 个比对结果。", "",
        f"**结果一致 {count}/{count}**。每组已定位 {verdicts[True]} 次，待校验 {verdicts[False]} 次。"
        "队列按 B 组状态配对统计。有任一比对未命中为冷，所需比对全部命中为热，没有比对调用单列。"
        "P50/P95 取最近秩，吞吐按组内请求计时之和计算。", "",
        "| 组别 | 查询分组 | 请求数 | P50（ms） | P95（ms） |",
        "| :--- | :--- | ---: | ---: | ---: |",
        *rows, "",
        "| 组别 | 吞吐（请求/秒） | 累计查询耗时（秒） |",
        "| :--- | ---: | ---: |",
        *throughput, "",
        "生产默认启用内存 LRU。设置 `PARTRESOLVER_DRAWING_CACHE=0` 可关闭，"
        "设置 `PARTRESOLVER_DRAWING_CACHE_SQLITE` 为专用本地 SQLite 文件可跨进程重用比较结果。"
        "键绑定已校验的 PDF SHA-256、有序页码对、校验版本及渲染参数。", "",
        "复跑命令", "", "```powershell",
        f"python -B backend/evaluation/bench_cache_zipf.py --requests {count} --seed {seed}",
        "```", "",
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--seed", type=int, default=20261210)
    parser.add_argument("--output", type=Path,
                        default=config.ROOT / "reports/P1-CACHE-ZIPF-BENCH.md")
    args = parser.parse_args()
    if args.requests < 1:
        parser.error("--requests must be positive")
    args.output.write_text(report(args.requests, args.seed), encoding="utf-8")


if __name__ == "__main__":
    main()
