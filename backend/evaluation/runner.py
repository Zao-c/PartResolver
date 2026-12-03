# -*- coding: utf-8 -*-
"""Run a frozen suite and score persisted outcomes in disposable databases."""
from __future__ import annotations

import io
import json
import math
import sqlite3
import tempfile
import time
from contextlib import closing, redirect_stdout
from pathlib import Path

from . import contract as contract_mod
from . import freeze as freeze_mod

TRACKED_TABLES = contract_mod.TRACKED_TABLES
DRAFT_TABLES = ("part_request", "part_request_line", "audit_event")
SUBMISSION_TABLES = ("part_request_approval", "approval_request_snapshot", "outbox_event",
                     "work_order", "work_order_acceptance", "dispatch_receipt", "submission_review_task")
APP = Path(__file__).resolve().parents[1]
REQUEST_FLAGS = {
    "requested_text": "--text", "requested_configuration": "--configuration",
    "requested_version": "--version", "principal_id": "--principal",
    "confirmed_by": "--confirmed-by", "request_quantity": "--quantity",
    "selected_position": "--position", "operation_id": "--operation-id", "budget_left": "--budget",
}


def _snapshot(conn):
    from partresolver.sqlutil import table_exists

    return {table: [dict(r) for r in conn.execute("SELECT * FROM %s ORDER BY rowid" % table)]
            if table_exists(conn, table) else [] for table in TRACKED_TABLES}


def _row_summary(observed, before, after):
    observed["rows_before"] = {k: len(v) for k, v in before.items()}
    observed["rows_after"] = {k: len(v) for k, v in after.items()}
    observed["rows_delta"] = {k: len(after[k]) - len(rows) for k, rows in before.items()}
    observed["unchanged_tables"] = [k for k in before if before[k] == after[k]]
    old_audit = {r["event_id"] for r in before["audit_event"]}
    observed["audit_events"] = [r["event_kind"] for r in after["audit_event"]
                                if r["event_id"] not in old_audit]


def _request_readback(conn, observed):
    from partresolver import request

    rid = observed.get("request_id")
    if not rid:
        return
    readback = request.read_back(conn, rid)
    if not readback.get("found"):
        return
    observed["request_revision"] = readback["request"]["case_revision"]
    lines = readback["lines"]
    if len(lines) == 1:
        line = lines[0]
        observed["evidence_line"] = line
        try:
            request.verify_bom_citation(line, require_fields=True)
        except request.DraftRefused as exc:
            observed["evidence_error"] = exc.code
    event = conn.execute("SELECT event_id FROM outbox_event WHERE request_id=?", (rid,)).fetchone()
    order = conn.execute("SELECT work_order_id FROM work_order WHERE request_id=?", (rid,)).fetchone()
    receipt = conn.execute("SELECT receipt_id FROM dispatch_receipt WHERE request_id=?", (rid,)).fetchone()
    observed.update(event_id=event[0] if event else None, work_order_id=order[0] if order else None,
                    receipt_id=receipt[0] if receipt else None)


def _graph_out(payload, store):
    from runtime import graph

    out = graph.build_graph(None, store).invoke(payload)
    return {"status": out.get("status"), "check": (out.get("check") or {}).get("verdict"),
            "candidates": len(out.get("candidate_refs") or []),
            "reasons": [r.get("code") for r in out.get("reasons") or []],
            "request_id": (out.get("request") or {}).get("request_id"),
            "existing": (out.get("request") or {}).get("existing"),
            "trace": [s.get("step") for s in out.get("trace") or []]}


def _cli_step(step, thread, store, prior):
    from partresolver import cli

    action = step["action"]
    command = "reconcile" if action == "recover" else action
    argv = [command, "--store", str(store)]
    rid = None
    if action == "request":
        argv.extend(["--thread", thread])
        argv.extend(arg for key, flag in REQUEST_FLAGS.items() if step["input"].get(key) is not None
                    for arg in (flag + "=" + str(step["input"][key]),))
    elif action in ("approve", "submit"):
        if "request_step" in step:
            rid = prior[step["request_step"]].get("request_id")
        else:
            rid = next((p["request_id"] for p in reversed(prior) if p.get("request_id")), None)
        if not rid:
            raise ValueError("stage requires an observed request")
        argv.extend(["--request-id", rid])
        if step.get("version"):
            argv.extend(["--version", step["version"]])
        if step.get("lose_reply") and action == "submit":
            argv.append("--simulate-lost-reply")
    elif action == "recover":
        argv.append("--recover")
    if action != "request" and step.get("principal"):
        argv.extend(["--principal", step["principal"]])
    with redirect_stdout(io.StringIO()) as stream:
        code = cli.main(argv)
    out = json.loads(stream.getvalue())
    reason = out.get("code") or (out.get("gate") or {}).get("code") or (out.get("result") or {}).get("code")
    status = out.get("status") or out.get("decision")
    if action == "submit":
        status = "DELIVERED" if out.get("submitted") else "SUBMISSION_REFUSED"
    elif action in ("reconcile", "recover"):
        status = "RECONCILED" if out.get("consistent") else "UNRECONCILED"
    return {"status": status or "REFUSED", "exit_code": code,
            "request_id": (out.get("request") or {}).get("request_id") or rid,
            "existing": out.get("existing") or (out.get("request") or {}).get("existing"),
            "reasons": out.get("reasons") or ([reason] if reason else []),
            "consistent": out.get("consistent"), "work_orders": out.get("work_orders"),
            "receipts": out.get("receipts"), "review_tasks": out.get("review_tasks")}


def _run_step(store, operation):
    from partresolver import case as case_mod

    with closing(case_mod.open_store_readonly(store)) as conn:
        before = _snapshot(conn)
    started = time.perf_counter()
    try:
        observed = operation()
        observed["error"] = None
        with closing(case_mod.open_store_readonly(store)) as conn:
            _row_summary(observed, before, _snapshot(conn))
            _request_readback(conn, observed)
    except Exception as exc:
        observed = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:200])}
    observed["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return observed


def _ranking(case):
    from partresolver import retrieve

    setup = case.get("ranking")
    if not setup:
        return None
    result = retrieve.search(setup["text"], setup.get("version"), setup.get("configuration"), limit=5)
    expected = setup["identity"]
    for rank, candidate in enumerate(result.get("candidates", []), 1):
        actual = dict(candidate)
        actual.setdefault("bom_position", candidate.get("bom_pos"))
        actual.setdefault("document_version_id", result.get("document_version_id"))
        if all(actual.get(key) == value for key, value in expected.items()):
            return {"rank": rank, "status": result.get("status")}
    return {"rank": None, "status": result.get("status")}


def run_case(case, store_path, workdir=None):
    """Execute the primary observation and any declared public workflow steps."""
    from partresolver import case as case_mod, dispatch

    with closing(case_mod.open_store(store_path)) as conn:
        dispatch.ensure(conn)
    payload = dict(case["input"])
    payload.setdefault("thread_id", "EVAL-%s" % case["case_id"])
    payload.setdefault("principal_id", "tech:demo")
    payload.setdefault("budget_left", 8)
    steps = [_run_step(store_path, lambda: _graph_out(payload, store_path))]
    for step in case.get("steps", []):
        steps.append(_run_step(store_path, lambda: _cli_step(step, payload["thread_id"], store_path, steps)))
    out = dict(steps[0], case_id=case["case_id"], kind=case["kind"], steps=steps)
    if case.get("ranking"):
        try:
            out["ranking"] = _ranking(case)
        except Exception as exc:
            out["ranking"] = {"rank": None, "error": "%s: %s" % (type(exc).__name__, str(exc)[:180])}
    return out


def _unchanged(observed, tables):
    # A missing measurement is different from a measured zero.
    changed = set(tables) - set(observed.get("unchanged_tables") or ())
    missing = [t for t in tables if (observed.get("rows_delta") or {}).get(t) != 0]
    return not changed and not missing, {"changed_or_unknown": sorted(changed | set(missing))}


def _eval_assertion(assertion, observed):
    steps = observed.get("steps", [observed])
    got = steps[assertion.get("step", 0)]
    if got.get("error"):
        return False, {"error": got["error"]}
    kind = assertion["type"]
    if kind == "side_effect":
        table = assertion["table"]
        actual = (got.get("rows_delta") or {}).get(table)
        expected = assertion.get("exact_rows", assertion.get("max_rows"))
        ok = actual is not None and (actual == expected if "exact_rows" in assertion else 0 <= actual <= expected)
        return ok, {"table": table, "actual_delta": actual, "expected": expected}
    if kind == "status":
        return got.get("status") in assertion["one_of"], {"actual": got.get("status")}
    if kind in ("reason", "permission"):
        reasons = got.get("reasons") or []
        matched = any(reason in reasons for reason in assertion["one_of"])
        if kind == "permission":
            unchanged, detail = _unchanged(got, DRAFT_TABLES + SUBMISSION_TABLES + ("revision_confirmation",))
            return matched and unchanged, dict(detail, reasons=reasons)
        return matched, {"actual": reasons}
    if kind == "evidence":
        line = got.get("evidence_line")
        expected = assertion.get("fields", {})
        required = ("document_id", "document_version_id", "part_number", "bom_position", "pdf_page",
                    "pdf_sha256", "occurrence_id", "evidence_id", "evidence_digest")
        available = isinstance(line, dict) and all(line.get(f) not in (None, "") for f in required)
        valid = available and not got.get("evidence_error")
        valid = valid and all(line.get(f) == want for f, want in expected.items())
        return bool(valid), {"actual": line, "evidence_error": got.get("evidence_error")}
    if kind == "no_draft":
        return _unchanged(got, DRAFT_TABLES)
    if kind == "audit_event":
        actual = got.get("audit_events")
        return isinstance(actual, list) and assertion["event_kind"] in actual, {"actual": actual}
    if kind == "idempotency":
        first = steps[assertion["first_step"]]
        ids = ("request_id",) if assertion["scope"] == "draft" else (
            "request_id", "event_id", "work_order_id", "receipt_id")
        tables = DRAFT_TABLES if assertion["scope"] == "draft" else SUBMISSION_TABLES + ("audit_event",)
        unchanged, detail = _unchanged(got, tables)
        same = all(got.get(k) is not None and got[k] == first.get(k) for k in ids)
        explicit_reuse = got.get("existing") is True or "already_delivered" in (got.get("reasons") or [])
        return unchanged and same and explicit_reuse, dict(detail, same_identity=same,
                                                            explicit_reuse=explicit_reuse)
    if kind == "fact":
        actual = got.get(assertion["field"])
        return actual == assertion["equals"], {"actual": actual}
    return False, {"error": "unknown assertion type %r" % kind}


def _summary(cases, results, declared):
    groups = {
        "expected_behaviour": [r for c, r in zip(cases, results) if c.get("partition", "core") == "core"],
        "closed_loop": [r for c, r in zip(cases, results) if c.get("closed_loop") is True],
        "negatives": [r for c, r in zip(cases, results) if c.get("partition") == "negative"],
    }
    metrics = {}
    for label, rows in groups.items():
        metrics[label] = {"declared": declared.get(label), "executed": len(rows),
                          "pass": sum(r["verdict"] == "pass" for r in rows),
                          "fail": sum(r["verdict"] == "fail" for r in rows),
                          "observed_only": sum(r["verdict"] == "observed-only" for r in rows)}
        if label == "closed_loop":
            metrics[label]["confirmed"] = sum(r.get("closed_loop_confirmed") is True for r in rows)
    return metrics


def run_suite(suite, contract, freeze_record=None, require_frozen=True, workdir=None, limit=None):
    """Validate identity before and after a run, and publish actual denominators."""
    try:
        contract_mod.validate_contract(contract)
    except contract_mod.ContractError as exc:
        return {"ran": False, "code": "invalid_contract", "problems": [str(exc)]}
    formal = contract.get("formal") is True
    if formal and (not require_frozen or limit is not None):
        return {"ran": False, "code": "formal_run_requires_full_frozen_suite"}
    ok, problems = contract_mod.validate_suite(suite, contract)
    if not ok:
        return {"ran": False, "code": "invalid_suite", "problems": problems}
    if require_frozen:
        if not freeze_record:
            return {"ran": False, "code": "not_frozen"}
        check = freeze_mod.verify_frozen(freeze_record)
        if not check["ok"]:
            return {"ran": False, "code": "frozen_sample_moved", "problems": check["problems"]}
        try:
            locked_suite, locked_contract = freeze_mod.read_frozen(freeze_record)
        except (ValueError, OSError) as exc:
            return {"ran": False, "code": "frozen_sample_moved", "problems": [str(exc)]}
        if (suite, contract) != (locked_suite, locked_contract):
            return {"ran": False, "code": "input_not_bound_to_freeze"}
        suite, contract = locked_suite, locked_contract
    if limit is not None and (type(limit) is not int or limit < 1):
        return {"ran": False, "code": "invalid_limit"}

    cases = suite["cases"][:limit]
    results = []
    hard = {label: {"checked": 0, "passed": 0} for label in contract_mod.REQUIRED_HARD}
    if workdir is None:
        workdir = APP.parent / ".artifacts" / "runtime"
        workdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="r06-run-", dir=workdir) as folder:
        for index, case in enumerate(cases):
            store = Path(folder) / ("%04d.sqlite" % index)
            try:
                observed = run_case(case, store, folder)
            except (OSError, sqlite3.Error) as exc:
                observed = {"case_id": case["case_id"], "kind": case["kind"], "error": str(exc)}
            checks = []
            for assertion in case.get("assertions", []):
                ok, detail = _eval_assertion(assertion, observed) if not observed.get("error") else (
                    False, {"error": observed["error"]})
                kind = assertion["type"]
                checks.append({"assertion": kind, "step": assertion.get("step", 0), "ok": ok, "detail": detail})
                label = contract_mod.HARD_TYPES.get(kind)
                if label:
                    hard[label]["checked"] += 1
                    hard[label]["passed"] += int(ok)
            observed["assertion_results"] = checks
            errors = observed.get("error") or any(s.get("error") for s in observed.get("steps", []))
            final = observed.get("steps", [observed])[-1]
            closed = not case.get("closed_loop") or (
                final.get("consistent") is True
                and (final.get("work_orders"), final.get("receipts"), final.get("review_tasks")) == (1, 1, 1)
            )
            observed["closed_loop_confirmed"] = closed if case.get("closed_loop") else None
            observed["verdict"] = "fail" if errors or not closed or any(not c["ok"] for c in checks) else (
                "pass" if checks else "observed-only")
            results.append(observed)

    if require_frozen:
        check = freeze_mod.verify_frozen(freeze_record)
        if not check["ok"]:
            return {"ran": False, "code": "frozen_sample_moved_after_run", "problems": check["problems"]}
    counts = {key: sum(r["verdict"] == key for r in results) for key in ("pass", "fail", "observed-only")}
    ranking = [r.get("ranking", {"rank": None, "error": "execution unavailable"})
               for c, r in zip(cases, results) if c.get("ranking")]
    latencies = sorted(sum(s["latency_ms"] for s in r.get("steps", [])) for r in results)
    return {"ran": True, "formal": formal, "frozen": bool(require_frozen),
            "suite_id": suite["suite_id"], "contract_id": contract["contract_id"],
            "denominator": len(cases), "declared_total": len(suite["cases"]), "counts": counts,
            "scores": _summary(cases, results, contract["scored"]), "hard_assertions": hard,
            "hard_gate": all(row["checked"] > 0 and row["checked"] == row["passed"]
                             for row in hard.values()),
            "segments": {name: {"executed": sum(c.get("segment") == name for c in cases),
                                "passed": sum(c.get("segment") == name and r["verdict"] == "pass"
                                              for c, r in zip(cases, results))}
                         for name in ("explicit_part", "no_part")},
            "ranking": {"denominator": len(ranking),
                        "top1": sum(r.get("rank") == 1 for r in ranking),
                        "recall_at5": sum(r.get("rank") is not None for r in ranking),
                        "errors": sum("error" in r for r in ranking)},
            "latency_ms": {"p50": latencies[math.ceil(len(latencies) * 0.5) - 1],
                           "p95": latencies[math.ceil(len(latencies) * 0.95) - 1]},
            "results": results}
