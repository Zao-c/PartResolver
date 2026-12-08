"""Run Stage 4 reference answers against the real workbench HTTP routes."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from partresolver import config, sources
from workbench import adapters, server


REFERENCE = Path(__file__).with_name("stage4_reference.json")
ROUTES = {
    "stock": "/api/inventory-risk",
    "dispatch": "/api/work-order-impact",
    "catalogue": "/api/engineering-change",
}
TIMESTAMP = "2026-11-21T00:00:00+00:00"
SLOT_CENSUS = """
WITH slots AS (
    SELECT assembly_number, bom_pos,
           sum(document_version_id = :old) AS old_count,
           sum(document_version_id = :new) AS new_count
    FROM bom_occurrence_v
    WHERE document_version_id IN (:old, :new) AND bom_pos IS NOT NULL
    GROUP BY assembly_number, bom_pos
)
SELECT count(*), sum(old_count = 1 AND new_count = 1),
       sum(old_count > 1 OR new_count > 1), sum(old_count = 0 OR new_count = 0)
FROM slots
"""


def seed_store(path, orders):
    """Create deterministic test records from the reference, independent of product queries."""
    with closing(adapters.open_store(path)) as conn, conn:
        for row in orders:
            order_id, request, case, event, receipt = [
                prefix + row["id"] for prefix in ("WO:", "REQ:", "CASE:", "EVT:", "RCP:")]
            part, version = row["part"], row["version"]
            quantity = row.get("quantity", 1)
            synthetic = row.get("synthetic", 1)
            conn.execute(
                "INSERT INTO work_order (work_order_id, request_id, case_id, part_number,"
                " quantity, document_version_id, created_at, synthetic) VALUES (?,?,?,?,?,?,?,?)",
                (order_id, request, case, part, quantity, version, TIMESTAMP, synthetic))
            conn.execute(
                "INSERT INTO outbox_event (event_id, request_id, case_id, payload_digest, status,"
                " version_at_enqueue, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (event, request, case, "fixture-digest", row.get("status", "DELIVERED"),
                 version, TIMESTAMP, TIMESTAMP))
            if row.get("receipt", True):
                conn.execute(
                    "INSERT INTO dispatch_receipt (receipt_id, event_id, request_id, work_order_id,"
                    " received_at, synthetic) VALUES (?,?,?,?,?,?)",
                    (receipt, event, request, order_id, row.get("received_at", TIMESTAMP), synthetic))
            if "citation" in row:
                fields = ("assembly_number", "bom_position", "pdf_page", "occurrence_id",
                          "evidence_id", "pdf_sha256", "unit")
                conn.execute(
                    "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
                    " document_version_id, assembly_number, bom_position, pdf_page, occurrence_id,"
                    " evidence_id, pdf_sha256, unit) VALUES (?,?,1,?,?,?,?,?,?,?,?,?)",
                    ("LINE:" + row["id"], request, part, version,
                     *(row["citation"].get(field) for field in fields)))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def fingerprints(stores):
    files = {
        "catalogue_db": config.W3_VERSIONS_DB,
        "stock_snapshot": config.FIXTURES / "mock_inventory.json",
    }
    for path in files.values():
        sources.require_path(path, "read_local", "stage4_evaluation")
    for name, path in stores.items():
        for suffix in ("", "-wal", "-shm", "-journal"):
            files[name + suffix] = path.with_name(path.name + suffix)
    return {name: sha(path) for name, path in files.items()}


@contextmanager
def live_workbench(store):
    with server.build_server(store, port=0) as httpd:
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            yield "http://127.0.0.1:%d" % httpd.server_port
        finally:
            httpd.shutdown()
            worker.join()


def differences(expected, actual, path="$"):
    """Compare required fields. Lists require exact order and length."""
    if isinstance(expected, dict) and isinstance(actual, dict) and expected:
        return [issue for key, value in expected.items()
                for issue in (differences(value, actual[key], path + "." + key)
                              if key in actual else [path + "." + key + " missing"])]
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        return [issue for index, value in enumerate(expected)
                for issue in differences(value, actual[index], f"{path}[{index}]")]
    same_type = type(expected) is type(actual) or (
        type(expected) in (int, float) and type(actual) in (int, float))
    return [] if same_type and expected == actual else [
        f"{path}: expected {expected!r}, got {actual!r}"]


def run_case(test, base, opener, *, telemetry=False):
    url = base + ROUTES[test["domain"]] + "?" + urlencode(test["query"])
    request_id = None
    try:
        try:
            response = opener.open(url, timeout=20 if telemetry else 10)
        except HTTPError as exc:
            response = exc
        with response:
            request_id = response.headers.get("X-PR-Request-ID")
            status, actual = response.code, json.load(response)
        issues = differences(test["http"], status, "HTTP")
        issues.extend(differences(test["expected"], actual))
        if test["http"] == 403 and isinstance(actual, dict) and "result" in actual:
            issues.append("Forbidden response returned business result")
    except (OSError, ValueError) as exc:
        status, actual, issues = None, None, [str(exc)]
    result = {**test, "actual_http": status, "actual": actual, "issues": issues}
    if telemetry:
        result["request_id"] = request_id
    return result


def run(reference=REFERENCE, *, telemetry=False):
    raw = reference.read_bytes().replace(b"\r\n", b"\n")
    suite = json.loads(raw)
    with tempfile.TemporaryDirectory(prefix="partresolver-stage4-") as location:
        stores = {name: Path(location) / (name + ".sqlite") for name in ("populated", "absent")}
        seed_store(stores["populated"], suite["orders"])
        before = fingerprints(stores)
        old, new = suite["versions"]
        uri = config.guarded_uri(config.W3_VERSIONS_DB)
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            values = conn.execute(SLOT_CENSUS, {"old": old, "new": new}).fetchone()
        census = dict(zip(("total", "one_row_each", "multiple_rows", "missing_in_either"), values))
        cases = []
        opener = build_opener(ProxyHandler({}))
        for name, store in stores.items():
            with live_workbench(store) as base:
                cases.extend(run_case(test, base, opener, telemetry=telemetry) for test in suite["cases"]
                             if test["store"] == name)
        after = fingerprints(stores)

    checks = {
        "source_and_store_files_unchanged": before == after,
        "slot_census_matches_reference": census == suite["slot_census"],
        "all_declared_cases_executed": len(cases) == len(suite["cases"]) > 0,
        "all_cases_returned_http": all(case["actual_http"] is not None for case in cases),
    }
    summary = {}
    for domain in ROUTES:
        group = [result for result in cases if result["domain"] == domain]
        summary[domain] = {"passed": sum(not result["issues"] for result in group), "total": len(group)}
    return {
        "suite": suite["suite"],
        "reference_sha256": hashlib.sha256(raw).hexdigest(),
        "sources": {key: before[key] for key in ("catalogue_db", "stock_snapshot")},
        "summary": summary, "checks": checks, "slot_census": census, "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = run(args.reference)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("summary", "checks", "slot_census")}, indent=2))
    failed = [case for case in result["cases"] if case["issues"]]
    for case in failed:
        print(case["id"], *case["issues"])
    return int(bool(failed) or not all(result["checks"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
