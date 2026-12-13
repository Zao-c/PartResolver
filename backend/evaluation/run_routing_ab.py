"""Replay the frozen Stage 4 HTTP suite with real DeepSeek usage in both arms."""
from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from evaluation import stage4_business
try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from runtime import model_routing, observability


@contextmanager
def experiment_environment(mode, ledger):
    settings = {"PR_ROUTING_MODE": mode, "PR_MODEL_PROVIDER": "deepseek",
                "PR_TELEMETRY_PATH": str(ledger)}
    old = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def percentile(rows, key, fraction):
    values = sorted(row[key] for row in rows)
    return values[math.ceil(len(values) * fraction) - 1]


def run_mode(mode, ledger):
    with experiment_environment(mode, ledger):
        result = stage4_business.run(telemetry=True)
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    by_id = {row["request_id"]: row for row in rows}
    cases = result["cases"]
    request_ids = {case["request_id"] for case in cases}
    if len(rows) != len(cases) or len(request_ids) != len(cases) or request_ids != by_id.keys():
        raise RuntimeError("Each HTTP case must have exactly one correlated ledger row")
    for case in cases:
        row = by_id[case["request_id"]]
        if row["status"] != case["actual_http"]:
            raise RuntimeError("Ledger and HTTP status differ for " + case["id"])
        case["telemetry"] = row

    costs = sum(row["estimated_cost_usd"] for row in rows)
    prompt = sum(row["prompt_tokens"] for row in rows)
    completion = sum(row["completion_tokens"] for row in rows)
    calls = [call for row in rows for call in row["model_calls"]]
    return {
        "passed": sum(not case["issues"] for case in cases), "total": len(cases),
        "reference_sha256": result["reference_sha256"],
        "checks": result["checks"], "http_summary": result["summary"],
        "route_distribution": dict(Counter(row["route_tier"] for row in rows)),
        "model_calls": dict(Counter(call["model"] for call in calls)),
        "model_outcomes": dict(Counter(call["outcome"] for call in calls)),
        "usage_complete": all(row["usage_complete"] for row in rows),
        "p50_ms": {key: percentile(rows, key, .50) for key in (*observability.STAGES, "total_ms")},
        "p95_ms": {key: percentile(rows, key, .95) for key in (*observability.STAGES, "total_ms")},
        "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
        "estimated_cost_usd": costs, "mean_cost_usd": costs / len(rows),
        "cases": cases,
    }


def _summary(result):
    return {key: value for key, value in result.items() if key != "cases"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".artifacts/telemetry/p1-ab.json"))
    parser.add_argument("--reverse", action="store_true", help="Run B first to check ordering effects")
    args = parser.parse_args(argv)
    model_routing.api_key()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="p1-ab-", dir=args.output.parent))
    order = ("tiered", "flagship_only") if args.reverse else ("flagship_only", "tiered")
    modes = {}
    for mode in order:
        modes[mode] = run_mode(mode, run_dir / (mode + ".jsonl"))
        print(json.dumps({mode: _summary(modes[mode])}, ensure_ascii=False, indent=2), flush=True)
    a, b = (modes[name] for name in ("flagship_only", "tiered"))
    changes = {}
    for key, before, after in (("tokens", a["total_tokens"], b["total_tokens"]),
                               ("mean_cost", a["mean_cost_usd"], b["mean_cost_usd"]),
                               ("p95_total", a["p95_ms"]["total_ms"], b["p95_ms"]["total_ms"])):
        changes[key] = round(100 * (before - after) / before, 2) if before else None
    valid = (all(item["passed"] == item["total"] == 30 and item["usage_complete"]
                 and all(item["checks"].values()) and item["model_calls"] for item in modes.values())
             and a["reference_sha256"] == b["reference_sha256"]
             and set(a["model_calls"]) == {model_routing.MODELS["flagship_model"]}
             and set(b["model_calls"]) == set(model_routing.MODELS.values())
             and all(len(case["telemetry"]["model_calls"]) == int(case["actual_http"] != 403)
                     for case in a["cases"])
             and all(bool(case["telemetry"]["model_calls"]) ==
                     (case["telemetry"]["route_tier"] != "deterministic") for case in b["cases"])
             and a["model_outcomes"].get("accepted", 0) > 0
             and b["model_outcomes"].get("accepted", 0) > 0)
    data = {"baseline": "interview-demo-2026-12-09", "provider": "DeepSeek",
            "pricing": {"basis": "peak USD per million (cache hit, miss, output)",
                        "source": model_routing.PRICING_SOURCE, "rates": model_routing.PEAK_USD_PER_MILLION},
            "order": order, "ledger_dir": str(run_dir), "modes": modes,
            "reduction_pct": changes, "valid": valid}
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"reduction_pct": changes, "output": str(args.output), "valid": valid}))
    return int(not valid)


if __name__ == "__main__":
    raise SystemExit(main())
