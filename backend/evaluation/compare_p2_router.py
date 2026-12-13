"""Offline router-only A/B on a local manual and the frozen P2 manifest."""
import argparse
import hashlib
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter

import fitz

from run_p2_vision_eval import load_manifest, resolve_pdf, vision_fallback


def scan(document, policy):
    started = perf_counter()
    pages = []
    for index, page in enumerate(document, 1):
        metrics = vision_fallback.inspect_page_mode(page, policy=policy)
        metrics.pop("text_preview", None)
        pages.append(dict(page=index, **metrics))
    return pages, perf_counter() - started


def manifest_routes(before, after):
    routes = []
    with ExitStack() as stack:
        documents = {}
        for sample in load_manifest():
            path = resolve_pdf(sample)
            if path not in documents:
                documents[path] = stack.enter_context(fitz.open(path))
            page = documents[path][sample["page"] - 1]
            record = {key: sample[key] for key in ("page", "class", "expected", "route_hint")}
            record["pdf"] = path.name
            for label, policy in (("before", before), ("after", after)):
                metrics = vision_fallback.inspect_page_mode(page, policy=policy)
                record[label] = {key: metrics[key] for key in ("page_kind", "route_mode")}
            routes.append(record)
    return routes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--baseline", choices=("original", "first-calibration"), default="original")
    parser.add_argument("--json", type=Path, help="write the page-level measurements")
    args = parser.parse_args()
    old_policy = vision_fallback.PagePolicy(
        drawing_disambiguation=args.baseline == "first-calibration", oversized_sample_paths=0)
    new_policy = vision_fallback.PagePolicy()
    with fitz.open(args.pdf) as document:
        before, before_s = scan(document, old_policy)
    with fitz.open(args.pdf) as document:
        after, after_s = scan(document, new_policy)
    old_counts = Counter(row["page_kind"] for row in before)
    new_counts = Counter(row["page_kind"] for row in after)
    kinds = sorted(old_counts.keys() | new_counts.keys() | {"raster_scan", "complex_table"})
    old_candidates = sum(row["route_mode"] == "vision_fallback" for row in before)
    new_candidates = sum(row["route_mode"] == "vision_fallback" for row in after)
    print(f"{args.pdf.name} | {len(before)} pages")
    print("| Page kind | Before | After |")
    print("| --- | ---: | ---: |")
    for kind in kinds:
        print(f"| {kind} | {old_counts[kind]} | {new_counts[kind]} |")
    print(f"| VLM fallback candidates | {old_candidates} | {new_candidates} |")
    print(f"| Scan seconds | {before_s:.3f} | {after_s:.3f} |")

    samples = manifest_routes(old_policy, new_policy)
    print(f"Manifest route matches: " + " / ".join(
        f"{sum(s[arm]['route_mode'] == s['route_hint'] for s in samples)}/{len(samples)}"
        for arm in ("before", "after")
    ))
    for group in ("raster_scan", "vector_partial_table"):
        selected = [sample for sample in samples if sample["class"] == group]
        print(f"{group} fallback recall: " + " -> ".join(
            f"{sum(s[arm]['route_mode'] == 'vision_fallback' for s in selected)}/{len(selected)}"
            for arm in ("before", "after")
        ))
    if args.json:
        digest = hashlib.sha256()
        with args.pdf.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        args.json.write_text(json.dumps({
            "pdf": args.pdf.name, "sha256": digest.hexdigest(), "pymupdf": fitz.VersionBind,
            "baseline": args.baseline, "seconds": {"before": before_s, "after": after_s},
            "before": before, "after": after, "manifest": samples,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
