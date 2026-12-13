# -*- coding: utf-8 -*-
"""Approval and version-change detection for R05.

The acceptance names two revision traps explicitly:

  * approved, then the document version changed  -> must be caught
  * precheck passed, then the version changed between precheck and submit
                                                  -> must be caught at submit

Both are the same underlying question: "is the evidence the approver saw still
the evidence we are about to order against?" This module answers only that; it
does not decide whether a draft may exist (that is R04's job).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from . import asset_context, audit, evidence, policy, request, sqlutil

APPROVAL_DDL = """
CREATE TABLE IF NOT EXISTS part_request_approval (
    approval_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    document_version_id TEXT,
    evidence_digest TEXT,
    asset_id TEXT,
    asset_fact_digest TEXT,
    approved_at TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_approval_request ON part_request_approval(request_id);
CREATE TABLE IF NOT EXISTS approval_request_snapshot (
    approval_id TEXT PRIMARY KEY,
    payload_digest TEXT NOT NULL
);
"""

# Two engineers hold check:approve. Under separation of duties the second one
# is what makes "approved by someone other than the applicant" provable.
APPROVERS = ("eng:demo", "eng-b:demo")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    sqlutil.require_row_factory(conn)
    conn.executescript(APPROVAL_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(part_request_approval)")}
    with conn:
        for field in ("asset_id", "asset_fact_digest"):
            if field not in cols:
                conn.execute(f"ALTER TABLE part_request_approval ADD COLUMN {field} TEXT")
    return conn


class ApprovalRefused(RuntimeError):
    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


def approve(conn, request_id, case_id, principal_id, document_version_id,
            evidence_digest=None, actor_principal=None):
    """Record an approval that is BOUND to the evidence it saw.

    Storing the version at approval time is what makes "approved then the
    version changed" detectable later.
    """
    ensure(conn)
    audit.ensure(conn)
    if principal_id not in APPROVERS or actor_principal not in (None, principal_id):
        raise ApprovalRefused("approval_not_authorised",
                              "this principal may not approve requests",
                              principal=principal_id)
    if not document_version_id:
        raise ApprovalRefused("approval_needs_version",
                              "an approval must name the version it was given for")

    # Separation of duties (TASK-11). Checked BEFORE the write transaction
    # opens, so a self-approval refusal provably leaves the database untouched.
    # The owner is read here rather than inside the lock because the rule must
    # hold even when the request does not exist yet: no row, no approval.
    owner = conn.execute(
        "SELECT requested_by FROM part_request WHERE request_id=?",
        (request_id,)).fetchone()
    if owner is not None:
        allowed, reason = policy.may_approve_request(principal_id,
                                                     owner["requested_by"])
        if not allowed:
            raise ApprovalRefused(
                reason,
                "a request must be approved by someone other than its applicant",
                approver=principal_id, applicant=owner["requested_by"],
                request_id=request_id)

    with request._WriteTransaction(conn):
        return _approve_locked(conn, request_id, case_id, principal_id,
                               document_version_id, evidence_digest)


def _approve_locked(conn, request_id, case_id, principal_id, document_version_id,
                    evidence_digest):
    row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                       (request_id,)).fetchone()
    if row is None:
        raise ApprovalRefused("request_not_found", "no such request",
                              request_id=request_id)

    if row["case_id"] != case_id:
        raise ApprovalRefused("approval_case_mismatch", "case does not own this request")
    lines = request_lines(conn, request_id)
    if not lines:
        raise ApprovalRefused("request_has_no_lines",
                             "a request with no lines cannot be approved",
                             request_id=request_id)
    cited_version = lines[0]["document_version_id"]
    if not cited_version:
        raise ApprovalRefused("request_without_evidence_version",
                             "the request line cites no document version",
                             request_id=request_id)
    if document_version_id != cited_version:
        raise ApprovalRefused(
            "approval_version_mismatch",
            "the approval version must equal the version the request cites",
            approved=document_version_id, cited=cited_version)

    # Terminal states are FINAL (TASK-06). A withdrawn or rejected request must
    # never be revived by an approval that races the decision, so it is named
    # separately from the generic "not approvable" answer.
    if row["status"] in request.TERMINAL_STATUSES:
        raise ApprovalRefused(
            "request_already_terminal",
            "this request was withdrawn or rejected and cannot be approved",
            status=row["status"], request_id=request_id)
    if row["status"] not in request.OPEN_STATUSES:
        raise ApprovalRefused("request_not_approvable", "request cannot be approved",
                              status=row["status"])
    problem = current_request_problem(conn, row, lines)
    if problem:
        raise ApprovalRefused(problem["code"], "request needs current verified evidence",
                              **{k: v for k, v in problem.items() if k != "code"})
    verified_digest = lines[0]["evidence_digest"]
    if evidence_digest is not None and evidence_digest != verified_digest:
        raise ApprovalRefused("approval_evidence_mismatch",
                              "the approved evidence must match the verified line")

    digest = payload_digest(row, lines)
    existing = latest(conn, request_id)
    if existing and existing["payload_digest"] is not None:
        if existing["payload_digest"] != digest:
            raise ApprovalRefused("payload_mismatch", "approved lines have changed")
        return {"approval_id": existing["approval_id"], "decision": "APPROVED",
                "document_version_id": document_version_id}
    approval_id = "APR:" + uuid.uuid4().hex[:16]
    line_asset_id = lines[0]["asset_id"] if "asset_id" in lines[0].keys() else None
    line_asset_digest = lines[0]["asset_fact_digest"] if "asset_fact_digest" in lines[0].keys() else None
    conn.execute(
        "INSERT INTO part_request_approval (approval_id, request_id, case_id,"
        " decision, approved_by, document_version_id, evidence_digest,"
        " asset_id, asset_fact_digest, approved_at, synthetic) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
        (approval_id, request_id, case_id, "APPROVED", principal_id,
         document_version_id, verified_digest, line_asset_id, line_asset_digest, _now()))
    conn.execute("INSERT INTO approval_request_snapshot VALUES (?,?)", (approval_id, digest))
    conn.execute("UPDATE part_request SET status='APPROVED', updated_at=?"
                 " WHERE request_id=?", (_now(), request_id))
    audit.record(conn, case_id, principal_id, "request_approved", request_id=request_id,
                 revision=row["case_revision"], subject=request_id,
                 payload={"approval_id": approval_id, "document_version_id": document_version_id,
                          "payload_digest": digest}, commit=False)
    return {"approval_id": approval_id, "decision": "APPROVED",
            "document_version_id": document_version_id}


def latest(conn, request_id):
    row = conn.execute(
        "SELECT a.*, s.payload_digest FROM part_request_approval a"
        " LEFT JOIN approval_request_snapshot s ON s.approval_id=a.approval_id"
        " WHERE a.request_id=? ORDER BY a.rowid DESC LIMIT 1",
        (request_id,)).fetchone()
    return dict(row) if row else None


def request_lines(conn, request_id):
    return conn.execute("SELECT * FROM part_request_line WHERE request_id=? ORDER BY line_no",
                        (request_id,)).fetchall()


def payload_digest(row, lines):
    return request._digest({"request_id": row["request_id"], "case_id": row["case_id"],
                            "revision": row["case_revision"], "lines": [dict(l) for l in lines]})


def current_request_problem(conn, row, lines, expected_version=None):
    """Read the Case binding and R04 evidence that the write would use."""
    if len(lines) != 1:
        return {"code": "request_has_no_lines" if not lines else "multiple_request_lines_unsupported"}
    line = lines[0]
    version = line["document_version_id"]
    context = conn.execute("SELECT * FROM maintenance_case WHERE case_id=?",
                           (row["case_id"],)).fetchone()
    if context is None or not version:
        return {"code": "current_version_unknown"}
    for label in (context["bound_version"] or context["requested_version"], expected_version):
        if label is None:
            continue
        try:
            current = evidence.resolve_version(label)
        except ValueError:
            return {"code": "current_version_unknown", "current_version": label}
        if current != version:
            return {"code": "version_changed_since_approval",
                    "approved_version": version, "current_version": current}
    revision = row["case_revision"]
    try:
        facts = request._load_current_facts(conn, row["case_id"], revision)
    except request.DraftRefused as exc:
        return {"code": exc.code, **exc.detail}
    check = facts["check"]
    if (facts["status"] in request.BLOCKED_STATUSES or check.get("verdict") != "passed"
            or not check.get("evidence_digest")
            or check["evidence_digest"] != line["evidence_digest"]
            or line["occurrence_id"] not in (check.get("occurrence_ids") or ())):
        return {"code": "approval_evidence_changed"}
    confirmation = request.read_confirmation(conn, row["case_id"], revision)
    if not confirmation or not line["unit"] or any(confirmation[key] != line[column] for key, column in (
        ("occurrence_id", "occurrence_id"), ("request_quantity", "request_quantity"), ("unit", "unit"),
    )) or confirmation["confirmed_by"] != row["confirmed_by"]:
        return {"code": "approval_confirmation_changed"}
    try:
        request.verify_bom_citation(dict(line), require_fields=True)
    except request.DraftRefused as exc:
        return {"code": exc.code, **exc.detail}
    line_asset_id = line["asset_id"] if "asset_id" in line.keys() else None
    line_asset_digest = line["asset_fact_digest"] if "asset_fact_digest" in line.keys() else None
    case_asset_id = context["asset_id"] if "asset_id" in context.keys() else None
    effective_asset_id = line_asset_id or case_asset_id
    if effective_asset_id:
        if case_asset_id and line_asset_id and case_asset_id != line_asset_id:
            return {"code": "asset_changed_since_approval",
                    "approved_asset": line_asset_id,
                    "current_asset": case_asset_id}
        resolved_asset = asset_context.resolve_asset_context(
            conn, effective_asset_id, version=version, require_asset=True
        )
        if resolved_asset.get("status") != "ok":
            return {"code": "asset_facts_invalid_since_approval",
                    "asset_id": effective_asset_id,
                    "asset_code": resolved_asset.get("code"),
                    "detail": resolved_asset}
        if line_asset_digest and resolved_asset.get("fact_digest") != line_asset_digest:
            return {"code": "asset_retrofit_changed_since_approval",
                    "asset_id": effective_asset_id,
                    "approved_fact_digest": line_asset_digest,
                    "current_fact_digest": resolved_asset.get("fact_digest"),
                    "approved_part_number": line["part_number"],
                    "current_part_number": resolved_asset.get("effective_part_number"),
                    "current_basis": resolved_asset.get("basis_summary")}
        same_slot = (
            str(line["assembly_number"] or "") == str(resolved_asset.get("effective_assembly_number") or "")
            and str(line["bom_position"] or "") == str(resolved_asset.get("effective_bom_position") or "")
        )
        if same_slot and str(resolved_asset.get("effective_part_number")) != str(line["part_number"]):
            return {"code": "asset_part_changed_since_approval",
                    "asset_id": effective_asset_id,
                    "approved_part_number": line["part_number"],
                    "current_part_number": resolved_asset.get("effective_part_number")}
    return None
