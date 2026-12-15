"""Scan the local nine-manual corpus with the production page router."""
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
import argparse
import re

import fitz

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import config, vision_fallback

KINDS = (
    "vector_text", "engineering_drawing", "raster_scan", "complex_table",
    "flattened_vector", "sparse_text", "heavy_raster",
)
CORPUS = config.manual_path("data/private/manuals")
MANUAL_NAME = re.compile(r"TP-(A1-TCA65|A1|A3FLEX|TBA19)-(EM|SPC)-[\d-]+\.pdf")
EXPECTED = Counter({
    ("A1", "EM"): 2, ("A1", "SPC"): 2, ("A1-TCA65", "SPC"): 1,
    ("A3FLEX", "EM"): 1, ("A3FLEX", "SPC"): 1,
    ("TBA19", "EM"): 1, ("TBA19", "SPC"): 1,
})


@dataclass
class Totals:
    pages: int = 0
    kinds: Counter = field(default_factory=Counter)
    fallback: int = 0
    seconds: float = 0

    def add(self, other):
        self.pages += other.pages
        self.kinds.update(other.kinds)
        self.fallback += other.fallback
        self.seconds += other.seconds

    def row(self, label):
        counts = " | ".join(str(self.kinds[kind]) for kind in KINDS)
        return (f"| {label} | {self.pages} | {counts} | {self.fallback} | "
                f"{self.fallback / self.pages:.2%} | {self.seconds:.2f} |")


def scan(path, policy):
    started = perf_counter()
    result = Totals()
    with fitz.open(path) as document:
        result.pages = document.page_count
        for page in document:
            metrics = vision_fallback.inspect_page_mode(page, policy=policy)
            kind, route = metrics["page_kind"], metrics["route_mode"]
            if kind not in KINDS or route not in ("vector_fast", "vision_fallback"):
                raise ValueError("unexpected page kind or route")
            result.kinds[kind] += 1
            result.fallback += route == "vision_fallback"
    if not result.pages or sum(result.kinds.values()) != result.pages:
        raise ValueError("incomplete page scan")
    result.seconds = perf_counter() - started
    return result


def build_report():
    # The audit's input scope is the user-authorized local raw corpus. Keep
    # resolved files within that directory, including when links are present.
    root = CORPUS.resolve()
    files = []
    for path in sorted(CORPUS.glob("*.pdf")):
        name = MANUAL_NAME.fullmatch(path.name)
        if name is None or path.resolve().parent != root:
            raise ValueError("unexpected input in the local manual corpus")
        files.append((name.groups(), path.resolve()))
    if Counter(group for group, _ in files) != EXPECTED or len({p for _, p in files}) != len(files):
        raise ValueError("the local corpus must contain all nine distinct manuals")

    header = "| 范围 | 页数 | " + " | ".join(KINDS) + " | VLM 候选页 | VLM 候选率 | 耗时（秒） |"
    alignment = "| :--- |" + " ---: |" * (len(KINDS) + 4)
    per_manual, machines, issues = [], {}, Counter()
    total = Totals()
    policy = vision_fallback.PagePolicy()
    for (machine, kind), path in files:
        issues[machine, kind] += 1
        label = f"{machine} {kind}-{issues[machine, kind]:02}"
        result = scan(path, policy)
        per_manual.append(result.row(label))
        machines.setdefault(machine, Totals()).add(result)
        total.add(result)
        print(f"{label} | {result.pages} pages | {result.seconds:.2f}s", flush=True)
    return "\n".join([
        "# P2 多机型全册路由账本", "",
        f"PyMuPDF {fitz.VersionBind}。使用现役 `inspect_page_mode` 与默认校准版 `PagePolicy()` "
        "逐页串行扫描。VLM 候选指路由返回 `vision_fallback` 的页面。远程 VLM 实际调用 0 次。"
        "耗时包含打开 PDF 和逐页探测。", "",
        "## 分册统计", "",
        "同机型、同类型分册按本地文件名排序编号。", "",
        header, alignment, *per_manual, "",
        "## 跨机型汇总", "",
        header, alignment, *(result.row(machine) for machine, result in machines.items()),
        total.row("合计"), "",
        "候选率按总页数加权。全册扫描衡量路由分流与耗时。准确率需要逐页真值。", "",
        "复跑命令", "", "```powershell",
        "python -B backend/evaluation/eval_multi_machine_router.py", "```", "",
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=config.ROOT / "reports/P2-MULTI-MACHINE-ROUTER.md")
    args = parser.parse_args()
    args.output.write_text(build_report(), encoding="utf-8")


if __name__ == "__main__":
    main()
