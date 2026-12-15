# -*- coding: utf-8 -*-
"""One command that compares the pure-PyMuPDF chain with the routed fallback.

What is measured
-----------------
For every page in the manifest both arms run on the SAME page:

  arm A (vector): the untouched PyMuPDF text layer -- characters recovered and
                 candidate rows grouped by baseline. Zero cost, no network.
  arm B (routed): inspect_page_mode decides vector_fast or vision_fallback;
                 fallback pages are rendered and sent to the VLM/OCR chain.

The raise line is the honest one: pages where arm A recovered no row at all
AND arm B returned rows. A page the VLM answered with rows=[] because the
sheet really has no table is NOT a raise -- it is a correct refusal, and the
summary counts it separately so "fallback fired" never inflates the win.

Usage
-----
    python backend/evaluation/run_p2_vision_eval.py            # full manifest
    python backend/evaluation/run_p2_vision_eval.py --limit 3  # smoke run
    python backend/evaluation/run_p2_vision_eval.py --no-vision  # routing only
"""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from pathlib import Path

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import config, vision_fallback

MANIFEST = Path(__file__).resolve().parent / "vision_samples" / "manifest.json"
REPORT_DIR = config.ROOT / ".artifacts" / "p2_vision"


def load_manifest(path=None):
    """Read the frozen sample list; the page numbers are the experiment."""
    payload = json.loads(Path(path or MANIFEST).read_text(encoding="utf-8"))
    return payload["samples"]


def resolve_pdf(sample):
    """Resolve a manifest entry against the repo root, never the process CWD."""
    path = Path(sample["pdf"])
    if path.as_posix().startswith("data/private/manuals/"):
        return config.manual_path(path.as_posix())
    return config.ROOT / path


def vector_arm(page):
    """Arm A: the plain text layer, timed so the cost is comparable."""
    started = time.perf_counter()
    chars = vision_fallback.vector_text_chars(page)
    rows = vision_fallback.vector_bom_rows(page)
    return {
        "chars": chars,
        "rows": len(rows),
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "sample_tokens": [(row["position"], row["part_number"]) for row in rows[:5]],
    }


def routed_arm(page, page_number, policy, chain, source_status="pending"):
    """Arm B: detect the page mode, then take the route it names.

    ``source_status`` is forwarded, never assumed. The caller decides it: the
    default here is the strict "pending", and run() replaces it with either the
    registry's real model_processing value (when remote vision is explicitly
    allowed) or leaves it closed.
    """
    started = time.perf_counter()
    result = vision_fallback.analyze_page(page, page_number, policy=policy,
                                          chain=chain, source_status=source_status)
    wall = round((time.perf_counter() - started) * 1000, 1)
    rows = result["extracted_rows"]
    return {
        "route_mode": result["route_mode"],
        "page_kind": result["page_kind"],
        "route_reason": result["route_reason"],
        "engine": result["engine"],
        "outcome": result["outcome"],
        "rows": len(rows),
        "chars": len("".join((result["extracted_text"] or "").split())),
        "tokens": result["tokens"],
        "cost_usd": result["cost_usd"],
        "confidence": result["confidence"],
        "degraded": result["degraded"],
        "fallback_reason": result["fallback_reason"],
        "engine_attempts": result["engine_attempts"],
        "latency_ms": wall,
        "sample_rows": rows[:3],
    }


def resolve_sample_source_status(pdf_path, allow_remote_vision=False):
    """Decide what this sample's model egress status is.

    Without ``--allow-remote-vision`` the answer is always "pending": the run
    measures routing and the local vector arm and must not send a page image
    anywhere. With it, the registry is the authority and its real value is used
    -- which is itself often "pending" or "unknown" for non-synthetic material.
    """
    if not allow_remote_vision:
        return "pending"
    return vision_fallback.resolve_source_status_for_path(pdf_path)


TABLE_EXPECTED = ("position_summary_table", "bom_table")


def classify_outcome(vector, routed, expected):
    """Name what actually happened, so the summary cannot be misread.

    correct_refusal exists because "the model returned []" is sometimes the
    right answer -- a drawing sheet has no rows. Counting that as a failure
    would push the system toward hallucinating rows on picture pages.
    """
    if routed["degraded"]:
        return "fallback_unavailable"
    if expected in TABLE_EXPECTED and routed["rows"] > 0:
        # A page that genuinely holds a table, on which the visual arm produced
        # rows, is the case this whole module exists for.
        return "rescue" if vector["rows"] == 0 else "both_ok"
    if routed["route_mode"] == "vision_fallback" and routed["rows"] == 0:
        # The engine really looked (outcome ok, token usage above zero) and
        # reported no BOM rows. On a drawing that is the correct answer; the
        # distinction matters because 'read and declined' is a success of
        # judgement, while 'never read' would be a silent gap.
        if routed["tokens"]["total"] > 0 and routed["chars"] > 0:
            return ("correct_refusal" if expected in ("drawing_no_table", "scan_no_table")
                    else "vision_empty")
        return "vision_empty"
    if vector["rows"] == 0 and routed["rows"] > 0:
        return "rescue"
    if vector["rows"] > 0 and routed["rows"] > 0:
        return "both_ok"
    if vector["rows"] == 0 and routed["rows"] == 0:
        return "correct_refusal" if expected in ("drawing_no_table", "scan_no_table") else "both_empty"
    return "regression"


def run(limit=None, with_vision=True, manifest_path=None, pause_s=3.0,
        allow_remote_vision=False):
    samples = load_manifest(manifest_path)
    if limit:
        samples = samples[:limit]

    policy = vision_fallback.policy_from_env()
    chain = vision_fallback.default_engine_chain(policy) if with_vision else []
    available = [engine.name for engine in chain if engine.available()]

    rows = []
    for sample in samples:
        pdf_path = resolve_pdf(sample)
        # Resolved per sample, not per run: each PDF has its own permission.
        source_status = resolve_sample_source_status(pdf_path, allow_remote_vision)
        import fitz

        document = fitz.open(str(pdf_path))
        try:
            page = document.load_page(sample["page"] - 1)
            vector = vector_arm(page)
            routed = routed_arm(page, sample["page"], policy, chain,
                                source_status=source_status)
        finally:
            document.close()

        record = {
            "pdf": pdf_path.name,
            "page": sample["page"],
            "class": sample["class"],
            "expected": sample.get("expected", ""),
            "note": sample.get("note", ""),
            "source_status": source_status,
            "vector": vector,
            "routed": routed,
        }
        record["outcome"] = classify_outcome(vector, routed, record["expected"])
        rows.append(record)
        print(progress_line(record), flush=True)
        if with_vision and record["routed"]["tokens"]["total"]:
            # OpenRouter enforces an in-flight budget: bursting every page in a
            # loop made later calls return 402 in_flight_budget_exhausted, which
            # would silently turn real reads into "unavailable". Pacing keeps
            # the measurement about the pages, not about the provider tier.
            time.sleep(pause_s)

    summary = summarize(rows, available, policy)
    return {"samples": rows, "summary": summary}


def progress_line(record):
    v, r = record["vector"], record["routed"]
    return ("p%-3d %-24s %-16s A: chars=%-5d rows=%-3d %6sms | "
            "B: %-16s rows=%-3d %7sms tok=%-6d $%-8.5f -> %s") % (
        record["page"], record["pdf"][:24], record["class"],
        v["chars"], v["rows"], v["latency_ms"],
        r["route_mode"], r["rows"], r["latency_ms"],
        r["tokens"]["total"], r["cost_usd"], record["outcome"])



def summarize(rows, available_engines, policy):
    """Aggregate the run into the numbers the report quotes."""
    by_class = {}
    for record in rows:
        bucket = by_class.setdefault(record["class"], {
            "pages": 0, "vector_rows": 0, "routed_rows": 0,
            "vector_chars": 0, "routed_chars": 0,
            "vector_ms": 0.0, "routed_ms": 0.0,
            "tokens": 0, "cost_usd": 0.0,
        })
        bucket["pages"] += 1
        bucket["vector_rows"] += record["vector"]["rows"]
        bucket["routed_rows"] += record["routed"]["rows"]
        bucket["vector_chars"] += record["vector"]["chars"]
        bucket["routed_chars"] += record["routed"]["chars"]
        bucket["vector_ms"] += record["vector"]["latency_ms"]
        bucket["routed_ms"] += record["routed"]["latency_ms"]
        bucket["tokens"] += record["routed"]["tokens"]["total"]
        bucket["cost_usd"] += record["routed"]["cost_usd"]

    outcomes = Counter(record["outcome"] for record in rows)
    routes = Counter(record["routed"]["route_mode"] for record in rows)
    engines = Counter(record["routed"]["engine"] for record in rows)
    statuses = Counter(record.get("source_status", "unknown") for record in rows)

    vector_total = sum(r["vector"]["rows"] for r in rows)
    routed_total = sum(r["routed"]["rows"] for r in rows)
    rescues = [r for r in rows if r["outcome"] == "rescue"]
    return {
        "pages": len(rows),
        "available_engines": available_engines,
        "render_dpi": policy.render_dpi,
        "model": policy.engine.model,
        "vector_rows_total": vector_total,
        "routed_rows_total": routed_total,
        "row_gain": routed_total - vector_total,
        "rescue_pages": len(rescues),
        "rescue_rows": sum(r["routed"]["rows"] for r in rescues),
        "outcomes": dict(outcomes),
        "routes": dict(routes),
        "engines": dict(engines),
        "source_statuses": dict(statuses),
        "tokens_total": sum(r["routed"]["tokens"]["total"] for r in rows),
        "cost_usd_total": round(sum(r["routed"]["cost_usd"] for r in rows), 6),
        "vector_ms_total": round(sum(r["vector"]["latency_ms"] for r in rows), 1),
        "routed_ms_total": round(sum(r["routed"]["latency_ms"] for r in rows), 1),
        "by_class": by_class,
    }


def render_table(summary, rows):
    """Printable comparison table: per-page numbers plus a class roll-up."""
    lines = []
    lines.append("")
    lines.append("=" * 118)
    lines.append("PER PAGE  (A = pure PyMuPDF vector chain, B = detect-route + visual/OCR fallback)")
    lines.append("=" * 118)
    header = ("%-3s %-26s %-15s | %-17s | %-9s %-5s %6s | %-16s %-5s %8s %7s %9s  %s") % (
        "p", "pdf", "class", "A (vector)", "B route", "rows", "ms",
        "B route", "rows", "ms", "tokens", "cost$", "outcome")
    lines.append(header)
    lines.append("-" * 118)
    for record in rows:
        v, r = record["vector"], record["routed"]
        lines.append(("%-3d %-26s %-15s | chars=%-5d r=%-3d %5.1f | %-5d %6.1f %7d %9.5f  %s") % (
            record["page"], record["pdf"][:26], record["class"][:15],
            v["chars"], v["rows"], v["latency_ms"],
            r["rows"], r["latency_ms"], r["tokens"]["total"], r["cost_usd"],
            record["outcome"]))

    lines.append("")
    lines.append("=" * 118)
    lines.append("BY CLASS")
    lines.append("=" * 118)
    lines.append("%-22s %5s %10s %10s %12s %12s %8s %10s" % (
        "class", "pages", "A rows", "B rows", "A chars", "B chars", "tokens", "cost$"))
    for name in sorted(summary["by_class"]):
        b = summary["by_class"][name]
        lines.append("%-22s %5d %10d %10d %12d %12d %8d %10.5f" % (
            name[:22], b["pages"], b["vector_rows"], b["routed_rows"],
            b["vector_chars"], b["routed_chars"], b["tokens"], b["cost_usd"]))

    lines.append("")
    lines.append("=" * 118)
    lines.append("SUMMARY")
    lines.append("=" * 118)
    lines.append("pages                       : %d" % summary["pages"])
    lines.append("available engines           : %s" % (", ".join(summary["available_engines"]) or "none"))
    lines.append("model / dpi                 : %s / %d" % (summary["model"], summary["render_dpi"]))
    lines.append("A vector rows total         : %d" % summary["vector_rows_total"])
    lines.append("B routed rows total         : %d" % summary["routed_rows_total"])
    lines.append("row gain                    : %+d" % summary["row_gain"])
    lines.append("pages vector failed -> rescued: %d  (rows recovered: %d)" % (
        summary["rescue_pages"], summary["rescue_rows"]))
    lines.append("outcomes                    : %s" % json.dumps(summary["outcomes"], sort_keys=True))
    lines.append("routes                      : %s" % json.dumps(summary["routes"], sort_keys=True))
    lines.append("source statuses             : %s"
                 % json.dumps(summary["source_statuses"], sort_keys=True))
    lines.append("engines                     : %s" % json.dumps(summary["engines"], sort_keys=True))
    lines.append("tokens total / cost total   : %d / $%.5f" % (
        summary["tokens_total"], summary["cost_usd_total"]))
    lines.append("wall total A / B            : %.1f ms / %.1f ms" % (
        summary["vector_ms_total"], summary["routed_ms_total"]))
    boost = (100.0 * summary["rescue_pages"] / summary["pages"]) if summary["pages"] else 0.0
    lines.append("pages rescued               : %.1f%% of the sample set" % boost)
    read_pages = [r for r in rows if r["routed"]["tokens"]["total"] > 0]
    lines.append("pages actually read by model: %d / %d  (tokens above zero)"
                 % (len(read_pages), len(rows)))
    gained_text = sum(r["routed"]["chars"] for r in read_pages)
    lines.append("chars read by fallback arms : %d over those %d pages"
                 % (gained_text, len(read_pages)))
    empty_bom = [r for r in read_pages if r["routed"]["rows"] == 0]
    lines.append("model read but no BOM rows  : %d pages" % len(empty_bom))
    lines.append("  -> of those, pages whose class expects no table: %d"
                 % len([r for r in empty_bom
                        if r["expected"] in ("drawing_no_table", "scan_no_table")]))
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None,
                        help="only run the first N manifest pages (smoke test)")
    parser.add_argument("--manifest", default=None, help="alternate manifest path")
    parser.add_argument("--no-vision", action="store_true",
                        help="route only; never call a model")
    parser.add_argument("--allow-remote-vision", action="store_true",
                        help=("send page images to the remote VLM, using each PDF's "
                              "registry model_processing permission (default: refuse, "
                              "status stays pending)"))
    parser.add_argument("--out", default=None, help="write the JSON report here")
    parser.add_argument("--pause", type=float, default=3.0,
                        help="seconds between live model calls (provider pacing)")
    args = parser.parse_args(argv)

    started = time.time()
    report = run(limit=args.limit, with_vision=not args.no_vision,
                 manifest_path=args.manifest, pause_s=args.pause,
                 allow_remote_vision=args.allow_remote_vision)
    report["elapsed_s"] = round(time.time() - started, 1)

    text = render_table(report["summary"], report["samples"])
    print(text)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else REPORT_DIR / "p2_vision_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("report written to %s" % out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

