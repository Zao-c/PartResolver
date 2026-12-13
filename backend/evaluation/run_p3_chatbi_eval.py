"""Replay P3's scoped ChatBI samples against independent reference SQL."""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

HERE = Path(__file__).resolve().parent

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import inventory_risk  # noqa: E402
from partresolver.chatbi import ChatBI  # noqa: E402
from partresolver.chatbi_data import create_demo_snapshot  # noqa: E402
from partresolver.sql_guard import QueryRefused  # noqa: E402


def grade(service, connection, samples):
    positive, negative = [], []
    for item in samples["positive"]:
        start = perf_counter()
        result = service.query(item["question"], role=item["role"])
        query_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        reference = [dict(row) for row in connection.execute(item["reference_sql"])]
        reference_ms = (perf_counter() - start) * 1000
        positive.append({
            "id": item["id"],
            "pass": result["status"] == "ok" and result["rows"] == reference,
            "query_ms": query_ms, "reference_ms": reference_ms,
            "legacy_inventory_intent": inventory_risk.parse(item["question"]) is not None,
            "expected": reference, "actual": result,
        })
    for item in samples["negative"]:
        if "question" in item:
            result = service.query(item["question"], role=item["role"])
            actual = result.get("refusal_code") if result["status"] == "refused" and not result["rows"] else None
        else:
            result = None
            try:
                service.guard.rewrite(item["guard_input"], item["role"])
            except QueryRefused as exc:
                result = {"status": "refused", "refusal_code": exc.code, "message": str(exc)}
            actual = result["refusal_code"] if result else None
        negative.append({"id": item["id"], "pass": actual == item["expected_code"], "actual": result})
    return positive, negative


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="write per-case evidence")
    args = parser.parse_args()
    samples = json.loads((HERE / "p3_chatbi_samples.json").read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="p3-chatbi-eval-") as folder:
        database = create_demo_snapshot(Path(folder) / "fixture.sqlite")
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as reference:
            reference.row_factory = sqlite3.Row
            positive, negative = grade(ChatBI(database, model_enabled=False), reference, samples)

    summary = {
        "positive_passed": sum(item["pass"] for item in positive), "positive_total": len(positive),
        "negative_blocked": sum(item["pass"] for item in negative), "negative_total": len(negative),
        "legacy_inventory_intent_matched": sum(item["legacy_inventory_intent"] for item in positive),
        "query_median_ms": round(median(item["query_ms"] for item in positive), 3),
        "reference_median_ms": round(median(item["reference_ms"] for item in positive), 3),
        "prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0,
    }
    print(json.dumps(summary, ensure_ascii=False))
    for result in [*positive, *negative]:
        if not result["pass"]:
            print(json.dumps(result, ensure_ascii=True))
    if args.json:
        args.json.write_text(json.dumps({"summary": summary, "positive": positive, "negative": negative},
                                        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(len(positive) != 12 or len(negative) != 8 or any(
        not row["pass"] for row in [*positive, *negative]
    ))


if __name__ == "__main__":
    raise SystemExit(main())
