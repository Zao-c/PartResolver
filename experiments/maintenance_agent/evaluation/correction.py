# -*- coding: utf-8 -*-
"""Correction lifecycle with an audited overlay and a replayed frozen regression."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from partresolver import audit, policy, request, sqlutil

from . import freeze, runner

CORRECTION_DDL = """
CREATE TABLE IF NOT EXISTS correction_event (
    correction_id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    proposed_by TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    classification TEXT NOT NULL,
    current_value TEXT,
    proposed_value TEXT,
    rationale TEXT,
    status TEXT NOT NULL,
    reviewed_by TEXT,
    reviewed_at TEXT,
    review_note TEXT,
    applied_at TEXT,
    reverified_by TEXT,
    reverified_at TEXT,
    reverify_result TEXT,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_correction_target ON correction_event(target_id);
CREATE TABLE IF NOT EXISTS correction_application (
    correction_id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    proposed_value TEXT NOT NULL,
    applied_by TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS correction_review_target (
    correction_id TEXT PRIMARY KEY,
    case_digest TEXT NOT NULL
);
"""

PROPOSED = "PROPOSED"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
APPLIED = "APPLIED"
REVERIFIED = "REVERIFIED"

CLASSIFICATIONS = ("label_error", "evidence_gap", "rule_defect", "presentation", "other")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    sqlutil.require_row_factory(conn)
    conn.executescript(CORRECTION_DDL)
    audit.ensure(conn)
    return conn


class CorrectionError(RuntimeError):
    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


def _authorise(principal, permission):
    try:
        policy.require(principal, permission)
    except policy.NotAuthorised as exc:
        raise CorrectionError("not_authorised", str(exc)) from exc


def _load(conn, correction_id):
    row = conn.execute("SELECT * FROM correction_event WHERE correction_id=?", (correction_id,)).fetchone()
    if row is None:
        raise CorrectionError("not_found", "no such correction")
    return row


def _record(conn, case_id, actor, event, correction_id, payload):
    audit.record(conn, case_id, actor, event, subject=correction_id, payload=payload, commit=False)


def propose(conn, target_kind, target_id, proposed_by, classification,
            current_value, proposed_value, rationale, case_id=None):
    if classification not in CLASSIFICATIONS:
        raise CorrectionError("bad_classification", "unknown correction classification")
    if not rationale or not rationale.strip():
        raise CorrectionError("rationale_required", "a correction must say why")
    if not target_kind or not target_id:
        raise CorrectionError("target_required", "a correction must name its target")
    _authorise(proposed_by, "case:observe")
    ensure(conn)
    correction_id = "COR:" + uuid.uuid4().hex[:16]
    with request._WriteTransaction(conn):
        conn.execute(
            "INSERT INTO correction_event (correction_id, target_kind, target_id,"
            " proposed_by, proposed_at, classification, current_value, proposed_value,"
            " rationale, status, synthetic) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
            (correction_id, target_kind, target_id, proposed_by, _now(), classification,
             json.dumps(current_value, ensure_ascii=False), json.dumps(proposed_value, ensure_ascii=False),
             rationale, PROPOSED))
        _record(conn, case_id or target_id, proposed_by, "correction_proposed", correction_id,
                {"target": target_id, "classification": classification})
    return {"correction_id": correction_id, "status": PROPOSED}


def review(conn, correction_id, reviewed_by, approve, note=None, case_id=None, *, regression_record=None):
    ensure(conn)
    with request._WriteTransaction(conn):
        row = _load(conn, correction_id)
        if row["status"] != PROPOSED:
            raise CorrectionError("bad_state", "only a PROPOSED correction can be reviewed",
                                  status=row["status"])
        if reviewed_by == row["proposed_by"]:
            raise CorrectionError("self_review_forbidden", "the reviewer must differ from the proposer")
        _authorise(reviewed_by, "check:approve")
        new_status = APPROVED if approve else REJECTED
        case_digest = None
        if approve and regression_record is not None:
            _, _, case_digest = _reviewed_case(row, regression_record)
            conn.execute("INSERT INTO correction_review_target VALUES (?,?)", (correction_id, case_digest))
        conn.execute("UPDATE correction_event SET status=?, reviewed_by=?,"
                     " reviewed_at=?, review_note=? WHERE correction_id=?",
                     (new_status, reviewed_by, _now(), note, correction_id))
        _record(conn, case_id or row["target_id"], reviewed_by, "correction_reviewed", correction_id,
                {"decision": new_status, "note": note, "case_digest": case_digest})
    return {"correction_id": correction_id, "status": new_status, "reviewed_by": reviewed_by}


def apply(conn, correction_id, applied_by, case_id=None):
    _authorise(applied_by, "check:approve")
    ensure(conn)
    with request._WriteTransaction(conn):
        row = _load(conn, correction_id)
        if row["status"] != APPROVED:
            raise CorrectionError("not_approved", "a correction cannot be applied before approval",
                                  status=row["status"])
        now = _now()
        conn.execute("INSERT INTO correction_application VALUES (?,?,?,?,?,?)",
                     (correction_id, row["target_kind"], row["target_id"], row["proposed_value"], applied_by, now))
        conn.execute("UPDATE correction_event SET status=?, applied_at=? WHERE correction_id=?",
                     (APPLIED, now, correction_id))
        _record(conn, case_id or row["target_id"], applied_by, "correction_applied", correction_id,
                {"classification": row["classification"], "target": row["target_id"]})
    return {"correction_id": correction_id, "status": APPLIED}


def _reviewed_case(row, record):
    check = freeze.verify_frozen(record)
    if not check["ok"]:
        raise CorrectionError("regression_not_frozen", "the regression file or build drifted")
    try:
        suite, contract = freeze.read_frozen(record)
    except (ValueError, OSError) as exc:
        raise CorrectionError("regression_not_frozen", str(exc)) from exc
    entries = suite.get("cases", []) if isinstance(suite, dict) else []
    if len(entries) != 1 or entries[0].get("case_id") != row["target_id"]:
        raise CorrectionError("regression_target_mismatch", "freeze a dedicated case for this correction")
    case = entries[0]
    if row["classification"] == "label_error":
        want = json.loads(row["proposed_value"])
        if isinstance(want, dict):
            want = want.get("outcome")
        if want != case.get("expected", {}).get("outcome") or not any(
            a.get("type") == "status" and a.get("one_of") == [want] for a in case.get("assertions", [])
        ):
            raise CorrectionError("regression_label_mismatch", "assert the approved corrected outcome")
    return suite, contract, request._digest({"case": case, "contract": contract})


def _replay_correction(row, record, reviewed_digest):
    suite, contract, actual_digest = _reviewed_case(row, record)
    if reviewed_digest != actual_digest:
        raise CorrectionError("regression_input_changed", "the regression differs from the reviewed case")
    report = runner.run_suite(suite, contract, record)
    if not report.get("ran"):
        raise CorrectionError("regression_blocked", "the frozen regression could not run", code_detail=report["code"])
    return report["results"][0]["verdict"] == "pass", {
        "suite_id": report["suite_id"], "contract_id": report["contract_id"],
        "suite_sha256": record["suite_sha256"], "contract_sha256": record["contract_sha256"],
        "build_digest": request._digest(record["build_files"]), "case_id": row["target_id"],
        "case_digest": actual_digest,
        "verdict": report["results"][0]["verdict"],
    }


def reverify(conn, correction_id, reverified_by, passed=None, detail=None,
             case_id=None, *, regression_record=None):
    ensure(conn)
    row = _load(conn, correction_id)
    if row["status"] != APPLIED:
        raise CorrectionError("not_applied", "re-verification needs an APPLIED correction", status=row["status"])
    _authorise(reverified_by, "case:read")
    if reverified_by in (row["reviewed_by"], row["proposed_by"]):
        raise CorrectionError("independent_verifier_required", "the verifier must be independent")
    if not conn.execute("SELECT 1 FROM correction_application WHERE correction_id=?", (correction_id,)).fetchone():
        raise CorrectionError("application_missing", "the approved overlay has not been applied")
    proof = None
    if regression_record is not None:
        target = conn.execute("SELECT case_digest FROM correction_review_target WHERE correction_id=?",
                              (correction_id,)).fetchone()
        if not target:
            raise CorrectionError("regression_not_reviewed", "the approving review must bind the frozen case")
        passed, proof = _replay_correction(row, regression_record, target["case_digest"])
    elif passed is not False:
        raise CorrectionError("regression_required", "closing a correction requires a frozen regression")
    status = REVERIFIED if passed else APPLIED
    result = "pass" if passed else "fail"
    with request._WriteTransaction(conn):
        current = _load(conn, correction_id)
        if current["status"] != APPLIED:
            raise CorrectionError("not_applied", "the correction already changed state")
        conn.execute("UPDATE correction_event SET status=?, reverified_by=?,"
                     " reverified_at=?, reverify_result=? WHERE correction_id=?",
                     (status, reverified_by, _now(), result, correction_id))
        _record(conn, case_id or row["target_id"], reverified_by, "correction_reverified", correction_id,
                {"result": result, "detail": detail, "regression": proof})
    return {"correction_id": correction_id, "status": status, "result": result, "regression": proof}


def get(conn, correction_id):
    ensure(conn)
    row = conn.execute("SELECT * FROM correction_event WHERE correction_id=?", (correction_id,)).fetchone()
    return dict(row) if row else None


def list_events(conn, status=None, limit=100):
    ensure(conn)
    if status:
        rows = conn.execute("SELECT * FROM correction_event WHERE status=?"
                            " ORDER BY proposed_at DESC LIMIT ?", (status, limit))
    else:
        rows = conn.execute("SELECT * FROM correction_event ORDER BY proposed_at DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]


def open_corrections(conn):
    ensure(conn)
    rows = conn.execute("SELECT correction_id, status, target_id, classification FROM correction_event"
                        " WHERE status IN (?,?,?) OR (status=? AND reverify_result='fail')",
                        (PROPOSED, APPROVED, APPLIED, REVERIFIED))
    return [dict(r) for r in rows]
