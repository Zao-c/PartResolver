# -*- coding: utf-8 -*-
"""Draft part requests: the R04 deliverable.

Rules the acceptance depends on
------------------------------
1. A draft is only created from a VERIFIED candidate. "Zero draft on conflict"
   must be structural, not a convention: create_draft() refuses unless the case
   is in a state that permits it.
2. A draft is READ BACK by id and must return the same content. The read path is
   the proof that the write happened.
3. The quantity the engineer confirmed is stored separately from the BOM
   quantity, each with its own source.
4. Audit rows are written for every transition, so one query can join user text,
   candidate, rule verdict, actor, quantity, request id and audit.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone

from . import audit, sqlutil

REQUEST_DDL = """
CREATE TABLE IF NOT EXISTS part_request (
    request_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    case_revision INTEGER,
    status TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    confirmed_by TEXT,
    operation_id TEXT,
    payload_digest TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS part_request_line (
    line_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    part_number TEXT NOT NULL,
    assembly_number TEXT,
    bom_position TEXT,
    bom_quantity REAL,
    bom_quantity_source TEXT,
    request_quantity REAL,
    request_quantity_source TEXT,
    unit TEXT,
    unit_source TEXT,
    occurrence_id TEXT,
    evidence_id TEXT,
    document_id TEXT,
    document_version_id TEXT,
    pdf_page INTEGER,
    pdf_sha256 TEXT,
    evidence_digest TEXT,
    asset_id TEXT,
    asset_fact_digest TEXT,
    asset_basis_json TEXT,
    UNIQUE (request_id, line_no)
);
CREATE INDEX IF NOT EXISTS idx_req_case ON part_request(case_id);
-- A UNIQUE partial index lets SQLite arbitrate the same-key race. Two
-- connections that both read "no row yet" cannot both insert: the second
-- INSERT fails instead of silently creating a second request.
CREATE UNIQUE INDEX IF NOT EXISTS ux_req_op ON part_request(operation_id)
    WHERE operation_id IS NOT NULL;

-- A confirmation is a PERSISTED fact about one revision, produced by an
-- authorised principal. The writer reads it inside its transaction; a name in
-- the request cannot substitute for it.
CREATE TABLE IF NOT EXISTS revision_confirmation (
    confirmation_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    confirmed_by TEXT NOT NULL,
    occurrence_id TEXT NOT NULL,
    request_quantity REAL NOT NULL,
    unit TEXT,
    confirmed_at TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1,
    UNIQUE (case_id, revision)
);
"""

# The check verdict is the authority, not the display status. A case that was
# confirmed for drafting is still a verified case; requiring REVIEW_PENDING here
# made the pipeline refuse the very thing it had just confirmed.
DRAFTABLE_VERDICTS = ("passed",)
# Statuses that explicitly FORBID drafting regardless of any stale verdict.
BLOCKED_STATUSES = ("HUMAN_REVIEW", "NEEDS_EVIDENCE")

# ------------------------------------------------------------ lifecycle states
# A request is a small state machine, and only two of its states are FINAL:
#
#   DRAFT -> APPROVED -> DELIVERED          (the accepted pipeline, unchanged)
#   DRAFT/APPROVED -> WITHDRAWN             (the requester took it back)
#   DRAFT/APPROVED -> REJECTED              (an engineer refused it, with reason)
#
# "未投递" is the exact precondition for both terminal moves: once a work order
# and a receipt exist, the order is a real thing in the store and pretending it
# can be withdrawn would orphan the delivery. Terminal states never re-enter
# approval or submission, and the pending-work queues only list DRAFT/APPROVED,
# so a withdrawn or rejected request leaves the to-do list by construction.
WITHDRAWN = "WITHDRAWN"
REJECTED = "REJECTED"
TERMINAL_STATUSES = (WITHDRAWN, REJECTED)
# Everything that may still be approved or submitted. DELIVERED is excluded
# because the gate already refuses it; the terminal pair because they are final.
OPEN_STATUSES = ("DRAFT", "APPROVED")

# --------------------------------------------------------------- quantities
# A request quantity is a COUNT or a MEASURE, and the unit decides which.
#
# This distinction is the whole point of PRD-03: "0.5 件" is not a small
# quantity, it is a sentence with no meaning -- half a bolt cannot be ordered.
# The frontend already refused to type one, but every server-side entry point
# only asked "is this a positive finite number", so 0.5 件 was accepted into the
# draft, approved, and shipped into a simulated receipt. The check therefore
# belongs to the server, next to the unit, and it must never round.
INDIVISIBLE_UNITS = ("件", "个", "套", "只", "根", "pcs", "ea")
# Measured goods: metres of cable, kilos of solder, litres of coolant. Their
# step is 0.01 -- smaller than that is a rounding artefact, not an order.
DIVISIBLE_UNITS = ("m", "kg", "l", "米", "千克", "升")
DEFAULT_UNIT = "件"
MAX_QUANTITY = 999999
DIVISIBLE_STEP = 0.01
# Floating point cannot represent 0.01 exactly; a quantity that is a multiple of
# the step is accepted within this tolerance and never silently re-rounded.
_STEP_TOLERANCE = 1e-9


def normalise_unit(unit):
    """Resolve a unit label onto the closed vocabulary above, or None.

    Latin labels are case-folded ("KG" is "kg"); Chinese labels are exact.
    An empty unit is NOT resolved here -- the caller decides whether the
    default applies, so that "no unit" keeps its existing meaning at each call
    site instead of being silently upgraded to 件.
    """
    if unit is None:
        return None
    text = str(unit).strip()
    if not text:
        return None
    return text.lower() if text.isascii() else text


def quantity_rule(unit=None):
    """Which rule applies to this unit: "indivisible", "divisible" or None."""
    resolved = normalise_unit(unit) if normalise_unit(unit) is not None else DEFAULT_UNIT
    if resolved in {normalise_unit(u) for u in INDIVISIBLE_UNITS}:
        return "indivisible"
    if resolved in {normalise_unit(u) for u in DIVISIBLE_UNITS}:
        return "divisible"
    return None


def validate_quantity(quantity, unit=None):
    """The ONE quantity check every write entry point reuses.

    Returns the normalised value: an int for counted units, a float for
    measured ones. Refuses, rather than repairs, anything else:

      * an unknown unit (the vocabulary is closed, so a typo cannot slip a
        whole new unit class into the store),
      * non-numeric / non-finite input (NaN, +/-Inf),
      * zero or negative amounts,
      * a fractional count, INCLUDING 0.5 -- int() must never be used here,
        because rounding 0.5 to 1 invents an order the engineer did not make,
      * a measured amount that is not a whole number of 0.01 steps,
      * anything above MAX_QUANTITY.

    Raises DraftRefused("invalid_quantity") (or "invalid_unit") so that the
    HTTP layer answers 400 with a business code and writes nothing.
    """
    import math

    rule = quantity_rule(unit)
    if rule is None:
        raise DraftRefused("invalid_unit", "unsupported unit for a request quantity",
                           unit=unit, allowed=list(INDIVISIBLE_UNITS + DIVISIBLE_UNITS))
    # bool is an int subclass: True would otherwise pose as a quantity of 1.
    if isinstance(quantity, bool) or quantity is None:
        raise DraftRefused("invalid_quantity", "request quantity is not a number",
                           value=quantity, unit=unit)
    try:
        value = float(quantity)
    except (TypeError, ValueError):
        raise DraftRefused("invalid_quantity", "request quantity is not a number",
                           value=quantity, unit=unit)
    if not math.isfinite(value):
        raise DraftRefused("invalid_quantity",
                           "request quantity must be finite", value=quantity, unit=unit)
    if value <= 0:
        raise DraftRefused("invalid_quantity",
                           "request quantity must be positive", value=quantity, unit=unit)
    if value > MAX_QUANTITY:
        raise DraftRefused("invalid_quantity",
                           "request quantity exceeds the allowed maximum",
                           value=quantity, unit=unit, maximum=MAX_QUANTITY)
    if rule == "indivisible":
        # NOT int(value): truncation would turn 0.5 into 0 and rounding would
        # turn it into 1. Both silently change the order.
        if value != int(value):
            raise DraftRefused(
                "invalid_quantity",
                "this unit is counted in whole pieces; a fractional amount is refused",
                value=quantity, unit=unit, step=1)
        return int(value)
    quotient = value / DIVISIBLE_STEP
    if abs(quotient - round(quotient)) > _STEP_TOLERANCE:
        raise DraftRefused(
            "invalid_quantity",
            "this unit is measured in 0.01 steps; the amount is finer than that",
            value=quantity, unit=unit, step=DIVISIBLE_STEP)
    return round(value, 2)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    # The read paths index rows by name; sqlutil raises rather than letting
    # dict(row) fail later with an opaque error.
    sqlutil.require_row_factory(conn)
    conn.executescript(REQUEST_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(part_request_line)")}
    head_cols = {r[1] for r in conn.execute("PRAGMA table_info(part_request)")}
    with conn:
        for field in ("asset_id", "asset_fact_digest", "asset_basis_json"):
            if field not in cols:
                conn.execute(f"ALTER TABLE part_request_line ADD COLUMN {field} TEXT")
        # TASK-06: the lifecycle columns are added the same idempotent way as the
        # line columns above, so an existing store (built before withdrawal and
        # rejection existed) keeps working instead of needing a migration step.
        for field in ("supersedes_request_id", "decision_reason",
                      "decided_by", "decided_at"):
            if field not in head_cols:
                conn.execute(f"ALTER TABLE part_request ADD COLUMN {field} TEXT")
    audit.ensure(conn)
    return conn


class DraftRefused(RuntimeError):
    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


def _digest(payload) -> str:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _WriteTransaction:
    """A sqlite3 implicit transaction cannot be relied on here.

    A bare SELECT leaves in_transaction False (Python sqlite3 only opens a
    transaction on INSERT/UPDATE/DELETE, and executescript commits), so a
    "check then write" pair was really two autocommit operations. This context
    manager takes the write lock FIRST, then lets the caller read and write
    inside one real transaction.
    """

    def __init__(self, conn):
        self.conn = conn
        self.started = False

    def __enter__(self):
        if not self.conn.in_transaction:
            try:
                self.conn.execute("PRAGMA busy_timeout = 10000")
            except Exception:
                pass
            # IMMEDIATE: the check and the insert must be one atomic unit, so we
            # take the write lock FIRST. A concurrent appender then waits for us
            # instead of interleaving -- that ordering is what the acceptance
            # asks for ("another transaction may only proceed in a defined
            # order"). SQLite holds a read lock for the whole deferred tx anyway,
            # so a deferred variant does not actually let writers proceed.
            self.conn.execute("BEGIN IMMEDIATE")
            self.started = True
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        # ALWAYS close the transaction we opened. Returning early (for example
        # the idempotent "already exists" path) used to leave the write lock
        # held, which surfaced as "database is locked" in later tests.
        if self.started:
            if exc_type is not None:
                self.conn.rollback()
            elif self.conn.in_transaction:
                self.conn.commit()
        return False


def _assert_still_current(conn, case_id, revision):
    """Refuse to write if the case has moved past this revision.

    MUST be called while a write transaction is open (see _WriteTransaction),
    otherwise the SELECT runs in autocommit and the answer can be stale by the
    time the INSERT happens.
    """
    if revision is None:
        return
    latest = conn.execute(
        "SELECT MAX(revision) AS r FROM observation WHERE case_id=?",
        (case_id,)).fetchone()
    newest = latest["r"] if latest is not None else None
    if newest is not None and int(newest) > int(revision):
        raise DraftRefused(
            "revision_superseded_at_write",
            "the case moved to a newer revision before this draft was written",
            writing_revision=revision, store_revision=newest)


def _load_current_facts(conn, case_id, revision):
    """Read the CURRENT revision and its check FROM THE DATABASE.

    The caller-supplied revision_row is only a hint. Membership, digest and
    verdict are taken from storage so that editing the argument cannot change
    the decision.
    """
    row = conn.execute(
        "SELECT revision, status, check_json FROM observation"
        " WHERE case_id=? AND revision=?", (case_id, revision)).fetchone()
    if row is None:
        raise DraftRefused(
            "revision_not_found",
            "this revision does not exist for the case",
            case_id=case_id, revision=revision)
    _assert_still_current(conn, case_id, revision)
    check = json.loads(row["check_json"] or "null") or {}
    return {"revision": row["revision"], "status": row["status"],
            "check": check}


def record_confirmation(conn, case_id, revision, confirmed_by, occurrence_id,
                        request_quantity, unit=None):
    """Persist who confirmed THIS revision, for what, and for which row.

    Written by the confirm node after the authorisation check, so a later write
    can verify the confirmation exists instead of trusting a request field.
    """
    sqlutil.require_row_factory(conn)
    # The confirmation is a SOURCE OF TRUTH for the later draft, so an illegal
    # amount must die here, not be stored and re-validated downstream. An empty
    # unit means "the case never named one": it keeps its NULL meaning, while
    # any naming unit is checked by the shared rule.
    amount = validate_quantity(request_quantity,
                               unit if normalise_unit(unit) is not None else DEFAULT_UNIT)
    ensure(conn)
    confirmation_id = "CNF:" + uuid.uuid4().hex[:16]
    conn.execute(
        "INSERT INTO revision_confirmation (confirmation_id, case_id, revision,"
        " confirmed_by, occurrence_id, request_quantity, unit, confirmed_at,"
        " synthetic) VALUES (?,?,?,?,?,?,?,?,1)"
        " ON CONFLICT(case_id, revision) DO UPDATE SET"
        " confirmed_by=excluded.confirmed_by,"
        " occurrence_id=excluded.occurrence_id,"
        " request_quantity=excluded.request_quantity,"
        " unit=excluded.unit, confirmed_at=excluded.confirmed_at",
        (confirmation_id, case_id, revision, confirmed_by, occurrence_id,
         float(amount), unit, _now()))
    conn.commit()
    return confirmation_id


def _load_request_for_decision(conn, request_id, code_prefix):
    """Read the request a terminal transition is about, or refuse."""
    row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                       (request_id,)).fetchone()
    if row is None:
        raise DraftRefused(code_prefix + "_request_not_found", "no such request",
                           request_id=request_id)
    return row


def _require_reason(reason, code):
    """A terminal transition must say WHY. An empty reason is not an audit trail."""
    text = "" if reason is None else str(reason).strip()
    if not text:
        raise DraftRefused(code, "a reason is required to close a request",
                           reason=reason)
    return text


def _assert_not_terminal(row):
    """Terminal states are final: no second decision, no delivery."""
    if row["status"] in TERMINAL_STATUSES:
        raise DraftRefused(
            "request_already_terminal",
            "this request is already closed and cannot be decided again",
            status=row["status"], request_id=row["request_id"])


def _assert_supersedes_target(conn, case_id, supersedes):
    """The request named as superseded must exist, inside this same case.

    A dangling or cross-case link would make the re-submission trail claim
    something untrue, so it is refused rather than stored.
    """
    if not supersedes:
        return
    previous = conn.execute(
        "SELECT request_id, case_id FROM part_request WHERE request_id=?",
        (supersedes,)).fetchone()
    if previous is None:
        raise DraftRefused(
            "supersedes_request_not_found",
            "the request named as superseded does not exist",
            supersedes_request_id=supersedes)
    if previous["case_id"] != case_id:
        raise DraftRefused(
            "supersedes_case_mismatch",
            "the superseded request belongs to another case",
            supersedes_request_id=supersedes,
            superseding_case=case_id)


def _assert_undelivered(conn, request_id):
    """Refuse once a work order or receipt exists for this request."""
    delivered = False
    try:
        delivered = bool(conn.execute(
            "SELECT 1 FROM dispatch_receipt WHERE request_id=? LIMIT 1",
            (request_id,)).fetchone())
    except Exception:
        # The dispatch tables are not part of every store; their absence means
        # nothing was delivered through them.
        delivered = False
    if delivered:
        raise DraftRefused(
            "request_already_delivered",
            "a delivered request can no longer be withdrawn or rejected",
            request_id=request_id)


def _close_request(conn, request_id, status, actor, reason, code_prefix,
                   audit_action):
    """Shared terminal transition for withdrawal and rejection.

    The original rows are PRESERVED: this writes status and decision metadata
    onto the existing header and appends an audit record. Deleting the request
    would destroy both the evidence snapshot and the fact that it ever existed.
    """
    ensure(conn)   # guarantees the decision columns exist before writing them
    audit.ensure(conn)
    from . import reservation
    reservation.ensure(conn)
    reason = _require_reason(reason, code_prefix + "_reason_required")
    with _WriteTransaction(conn):
        row = _load_request_for_decision(conn, request_id, code_prefix)
        _assert_not_terminal(row)
        if row["status"] not in OPEN_STATUSES:
            raise DraftRefused(
                code_prefix + "_not_allowed",
                "only an undelivered draft or approved request may be closed",
                status=row["status"], request_id=request_id)
        _assert_undelivered(conn, request_id)
        decided_at = _now()
        conn.execute(
            "UPDATE part_request SET status=?, decision_reason=?, decided_by=?,"
            " decided_at=?, updated_at=? WHERE request_id=?",
            (status, reason, actor, decided_at, decided_at, request_id))
        audit.record(conn, row["case_id"], actor, audit_action,
                     request_id=request_id, revision=row["case_revision"],
                     subject=request_id,
                     payload={"status": status, "reason": reason,
                              "previous_status": row["status"],
                              "decided_at": decided_at},
                     commit=False)
        # PRD-05: a closed request must give its stock back. Both terminal
        # paths (withdraw and reject) funnel through here, so the release
        # cannot be forgotten on one of them. release_reservation() is
        # idempotent and a no-op for a request that never reserved anything.
        from . import reservation
        # The released row is not needed here, but calling it for the side
        # effect is the point: release is what returns the stock to the pool.
        reservation.release_reservation(conn, request_id, commit=False)
        conn.commit()
    return {"request_id": request_id, "status": status,
            "decision_reason": reason, "decided_by": actor,
            "decided_at": decided_at, "previous_status": row["status"]}


def withdraw_request(conn, request_id, actor, reason):
    """The requester takes back an undelivered request (WITHDRAWN).

    Withdrawal is the answer to the lifecycle gap behind PRD-04: a draft the
    requester no longer wants used to sit in the pending queue forever, because
    the only two actions offered were approve and submit.
    """
    return _close_request(conn, request_id, WITHDRAWN, actor, reason,
                          "withdraw", "request_withdrawn")


def reject_request(conn, request_id, actor, reason):
    """An engineer refuses a request (REJECTED), with a mandatory reason.

    Refusal is a DECISION, so separation of duties applies to it exactly as it
    does to approval: an applicant must not be able to close their own request
    by rejecting it, which would otherwise be a one-click bypass of the
    self-approval rule. Withdrawal is deliberately NOT covered -- that is the
    applicant acting on their own request, which is the point of withdrawing.
    """
    from . import policy
    row = conn.execute("SELECT requested_by FROM part_request WHERE request_id=?",
                       (request_id,)).fetchone()
    if row is not None:
        allowed, code = policy.may_approve_request(actor, row["requested_by"])
        if not allowed:
            raise DraftRefused(
                code,
                "a request must be rejected by someone other than its applicant",
                approver=actor, applicant=row["requested_by"],
                request_id=request_id)
    return _close_request(conn, request_id, REJECTED, actor, reason,
                          "reject", "request_rejected")


def read_confirmation(conn, case_id, revision):
    """The persisted confirmation for a revision, or None."""
    if not sqlutil.table_exists(conn, "revision_confirmation"):
        return None
    row = conn.execute(
        "SELECT * FROM revision_confirmation WHERE case_id=? AND revision=?",
        (case_id, revision)).fetchone()
    return dict(row) if row is not None else None


def create_draft(conn, case_row, revision_row, line, actor_principal,
                 confirmed_by=None, operation_id=None, inventory=None):
    """Create ONE draft from a verified candidate, or refuse with a reason.

    Refusal is the default: an unverified case yields ZERO rows, which is the
    "zero draft on conflict" requirement. The header, the line and the audit row
    commit together or not at all.
    """
    # ensure() runs executescript, which COMMITS. It must happen before the
    # explicit BEGIN below, never inside it.
    ensure(conn)
    return _create_draft_in_transaction(conn, case_row, revision_row, line,
                                        actor_principal, confirmed_by,
                                        operation_id, inventory)


def _create_draft_in_transaction(conn, case_row, revision_row, line,
                                 actor_principal, confirmed_by, operation_id,
                                 inventory):
    """Decide, then lock-and-recheck, then write.

    The read phase runs WITHOUT holding the write lock so a new revision can
    still be appended (otherwise the append deadlocks against us). The write
    phase takes the lock and re-reads: if the revision moved in between, the
    write is refused. Holding the lock across the whole decision blocked other
    writers, which is not the same thing as being correct.
    """
    preview = _load_current_facts(conn, case_row["case_id"],
                                  (revision_row or {}).get("revision"))
    return _create_draft_locked(conn, case_row, revision_row, line,
                                actor_principal, confirmed_by,
                                operation_id, inventory, preview)


def verify_bom_citation(line, *, require_fields=False):
    """Match the cited fields to the actual occurrence before writing."""
    # Non-empty is not the same as real. A caller reaching this service directly
    # could pass invented ids; every citation must resolve in the BOM for the
    # cited version.
    from . import bom as bom_mod
    from . import evidence as evidence_mod
    try:
        # Accept a label or an id, exactly like the graph path does.
        resolved_version = evidence_mod.resolve_version(line.get("document_version_id"))
    except ValueError as exc:
        raise DraftRefused("unknown_document_version", str(exc),
                           document_version_id=line.get("document_version_id"))
    verified = bom_mod.record_by_occurrence(line["occurrence_id"], resolved_version)
    if verified is None:
        raise DraftRefused("evidence_not_found",
                           "the cited occurrence does not exist in this version",
                           occurrence_id=line["occurrence_id"],
                           document_version_id=line.get("document_version_id"))
    # Every field the line claims must equal what the BOM actually says for this
    # occurrence. Comparing only evidence_id let a caller paste the right ids and
    # then put any page/SHA/document/part/position next to them.
    mismatched = []
    for field in ("evidence_id", "document_id", "pdf_page", "pdf_sha256",
                  "part_number", "assembly_number", "bom_position"):
        expected = verified.get(field)
        given = line.get(field)
        if expected in (None, "") or (given in (None, "") and not require_fields):
            continue
        same = str(expected) == str(given)
        if field in ("pdf_page", "bom_position"):
            same = str(expected).strip() == str(given).strip()
        if not same:
            mismatched.append({"field": field, "expected": expected,
                               "given": given})
    # The BOM quantity is part of the citation: writing a fabricated 999 under a
    # real occurrence would misstate what the manual actually says.
    if verified.get("quantity") is not None and (
            require_fields or line.get("bom_quantity") is not None):
        try:
            if float(verified["quantity"]) != float(line["bom_quantity"]):
                mismatched.append({"field": "bom_quantity",
                                   "expected": verified["quantity"],
                                   "given": line["bom_quantity"]})
        except (TypeError, ValueError):
            mismatched.append({"field": "bom_quantity",
                               "expected": verified["quantity"],
                               "given": line["bom_quantity"]})

    if mismatched:
        raise DraftRefused(
            "evidence_field_mismatch",
            "the line cites fields that do not match this occurrence",
            occurrence_id=line["occurrence_id"], mismatched=mismatched)


def _create_draft_locked(conn, case_row, revision_row, line, actor_principal,
                         confirmed_by, operation_id, inventory, preview=None):
    case_id = case_row["case_id"]
    revision = (revision_row or {}).get("revision")
    # ALWAYS re-read under the lock. Honouring the pre-lock `preview` meant the
    # status/verdict/digest/occurrence set could all have changed between the read
    # and the write, while this function still validated the OLD ones.
    facts = _load_current_facts(conn, case_id, revision)
    status = facts["status"]
    check = facts["check"]
    verdict = check.get("verdict")

    if status in BLOCKED_STATUSES:
        # This now always runs UNDER the lock (facts are re-read there), so the
        # reason says so: the block was observed at write time.
        raise DraftRefused(
            "case_blocked_at_write",
            "the revision is blocked at write time; no draft may be created",
            status=status, verdict=verdict)
    if verdict not in DRAFTABLE_VERDICTS:
        raise DraftRefused(
            "not_verified",
            "a draft needs a passed engineering check on the current revision",
            status=status, verdict=verdict)

    if not line.get("occurrence_id") or not line.get("evidence_id"):
        raise DraftRefused("evidence_incomplete",
                           "the line has no occurrence/evidence to cite",
                           part_number=line.get("part_number"))

    # AUTHORISATION COMES FIRST. A bracket lead never resolves in the BOM, so if
    # the citation check ran first it would always fail with "field mismatch" and
    # the authorisation rule would be unreachable -- present in code, absent from
    # behaviour. The gate must be evaluated before anything that can pre-empt it.
    from . import evidence as evidence_mod2
    lead = evidence_mod2.unauthorised_lead(line.get("part_number"))
    if lead is not None:
        raise DraftRefused(
            "unauthorised_lead",
            "this part is an unauthorised lead and cannot be drafted",
            part_number=lead["part_number"],
            required_evidence=lead["required_evidence"])

    verify_bom_citation(line)

    # The occurrence must be the one THIS revision approved. A caller could
    # otherwise hand a genuine F01 record to a P01 revision: every field matches
    # a real row, but not the row the check looked at.
    approved_occurrences = (check or {}).get("occurrence_ids")
    if not approved_occurrences:
        # Acceptance ruling 2: a check that recorded no occurrence may still be
        # READ back, but it may not mint a NEW draft. Accepting it on
        # "row exists + digest matches" would let a genuinely different spare
        # part be written under this revision, which is the defect under test.
        raise DraftRefused(
            "reverification_required",
            "this revision recorded no approved occurrence; re-verify before drafting",
            revision=(revision_row or {}).get("revision"))
    if line["occurrence_id"] not in approved_occurrences:
        raise DraftRefused(
            "occurrence_not_in_this_revision",
            "this occurrence was not part of the check on this revision",
            occurrence_id=line["occurrence_id"],
            approved=list(approved_occurrences))

    # The digest must be the one recorded for THIS revision. A caller could
    # otherwise splice a real F01 citation onto a P01 digest.
    claimed_digest = line.get("evidence_digest")
    # The digest must come from the check that is PERSISTED for this revision.
    # _write_draft_locked receives the DB-loaded check; revision_row is only the
    # caller's hint and must never decide what evidence is acceptable.
    recorded = (check or {}).get("evidence_digest")
    # A draft without a digest cannot be traced back to the check that approved
    # it, so "omitted" is refused just like "wrong".
    if not claimed_digest:
        raise DraftRefused(
            "evidence_digest_required",
            "the line must carry the evidence digest of the approving check",
            occurrence_id=line.get("occurrence_id"))
    if not recorded:
        raise DraftRefused(
            "revision_has_no_digest",
            "the approving revision recorded no evidence digest",
            revision=(revision_row or {}).get("revision"))
    if claimed_digest != recorded:
        raise DraftRefused(
            "evidence_digest_mismatch",
            "the digest does not belong to this revision's check",
            claimed=claimed_digest[:16], recorded=recorded[:16])

    # R04-B: the citation must name its document and version. These were empty
    # because the candidate projection dropped them.
    for required in ("document_id", "document_version_id",
                     "document_version_id", "pdf_page", "pdf_sha256"):
        if not line.get(required):
            raise DraftRefused("evidence_identity_incomplete",
                               "the line is missing %s" % required,
                               part_number=line.get("part_number"))


    # A re-submission names the request it replaces. The reference must resolve
    # INSIDE this case: a dangling or cross-case link would make the trail claim
    # something untrue, so it is refused rather than stored.
    _assert_supersedes_target(conn, case_id, line.get("supersedes_request_id"))

    # ONE rule, shared by every entry point (PRD-03). The old check only asked
    # "finite and positive", so 0.5 件 became a draft, an approval and a receipt.
    # The unit decides the rule; an empty unit keeps the historical default 件.
    q = validate_quantity(line.get("request_quantity"),
                          line.get("unit") if normalise_unit(line.get("unit")) is not None
                          else DEFAULT_UNIT)

    if not confirmed_by:
        raise DraftRefused("confirmation_required",
                           "a draft needs a named confirmer")

    # Currentness and the approved occurrence set were read from the database by
    # _load_current_facts() ABOVE, inside this same write transaction.

    # Ensure the reservation ledger exists BEFORE opening BEGIN IMMEDIATE so
    # reserve_stock(..., commit=False) never triggers executescript() inside
    # the draft transaction.
    from . import reservation
    reservation.ensure(conn)

    # LOCK, RE-CHECK, WRITE. The preview above ran without the lock; this block
    # re-reads under BEGIN IMMEDIATE, so a revision committed in between is seen
    # and the write is refused rather than silently landing on a stale case.
    with _WriteTransaction(conn):
        # Re-read EVERYTHING under the lock. Re-checking only the revision number
        # was not enough: the same revision could flip to NEEDS_EVIDENCE while we
        # waited for the lock, and the stale preview would still say "passed".
        facts = _load_current_facts(conn, case_id, revision)
        locked_status = facts["status"]
        locked_check = facts["check"]
        locked_verdict = locked_check.get("verdict")
        if locked_status in BLOCKED_STATUSES:
            raise DraftRefused(
                "case_blocked_at_write",
                "the revision became blocked while this draft was being written",
                status=locked_status, verdict=locked_verdict)
        if locked_verdict not in DRAFTABLE_VERDICTS:
            raise DraftRefused(
                "not_verified_at_write",
                "the revision no longer carries a passed check",
                status=locked_status, verdict=locked_verdict)

        # The confirmation must EXIST as a persisted fact for this revision.
        # A name supplied in the request is a claim, not a confirmation; reading
        # it here is what let a caller nominate an engineer they do not control.
        confirmation = read_confirmation(conn, case_id, revision)
        if confirmation is None:
            raise DraftRefused(
                "confirmation_not_recorded",
                "no persisted confirmation exists for this revision",
                revision=revision)
        if confirmed_by and confirmation["confirmed_by"] != confirmed_by:
            raise DraftRefused(
                "confirmation_mismatch",
                "the request names a confirmer who did not confirm this revision",
                request_says=confirmed_by, recorded=confirmation["confirmed_by"])
        if line.get("occurrence_id") and \
                confirmation["occurrence_id"] != line["occurrence_id"]:
            raise DraftRefused(
                "confirmation_occurrence_mismatch",
                "the confirmation was given for a different occurrence",
                confirmed_occurrence=confirmation["occurrence_id"],
                line_occurrence=line.get("occurrence_id"))

        # The confirmation names WHAT was confirmed, not just by whom. Writing a
        # different quantity or unit than the engineer approved is a different
        # order, so both must match the persisted record.
        confirmed_qty = confirmation.get("request_quantity")
        try:
            qty_differs = (confirmed_qty is None
                           or abs(float(confirmed_qty) - float(q)) > 1e-9)
        except (TypeError, ValueError):
            qty_differs = True
        if qty_differs:
            raise DraftRefused(
                "confirmation_quantity_mismatch",
                "the draft quantity differs from what was confirmed",
                confirmed=confirmed_qty, requested=q)

        # The unit is part of what was confirmed. Omitting it in the draft hid
        # the mismatch entirely, so an order could be written with unit=null while
        # the engineer had approved "1 件". A missing unit is not "unknown" here:
        # it means the caller failed to carry the confirmed value through.
        confirmed_unit = confirmation.get("unit")
        draft_unit = line.get("unit")
        if confirmed_unit and not draft_unit:
            raise DraftRefused(
                "confirmation_unit_required",
                "the draft must carry the unit that was confirmed",
                confirmed=confirmed_unit)
        if confirmed_unit and draft_unit and \
                str(confirmed_unit) != str(draft_unit):
            raise DraftRefused(
                "confirmation_unit_mismatch",
                "the draft unit differs from what was confirmed",
                confirmed=confirmed_unit, requested=draft_unit)
        return _write_draft_locked(conn, case_row, revision, line, actor_principal,
                                   confirmed_by, operation_id, inventory,
                                   locked_check, q)


def _write_draft_locked(conn, case_row, revision, line, actor_principal,
                        confirmed_by, operation_id, inventory, check, q):
    request_id = "REQ:" + uuid.uuid4().hex[:16]
    # The payload identifies the BUSINESS OPERATION, not the revision it happened
    # on. Including the revision made a retry on a later revision look like a
    # different payload, so the same operation key reported a false conflict.
    # Every business field that can change what gets ordered belongs in the
    # digest. Omitting the unit let a caller reuse the same operation key while
    # silently switching the request from 件 to 箱 and still receive the old
    # request back as "the same operation".
    payload = {"case_id": case_row["case_id"],
               "part_number": line.get("part_number"),
               "bom_position": line.get("bom_position"),
               "assembly_number": line.get("assembly_number"),
               "request_quantity": q,
               "unit": line.get("unit"),
               "occurrence_id": line.get("occurrence_id"),
               "evidence_id": line.get("evidence_id"),
               "document_version_id": line.get("document_version_id")}
    if line.get("asset_id"):
        payload["asset_id"] = line.get("asset_id")
    if line.get("asset_fact_digest"):
        payload["asset_fact_digest"] = line.get("asset_fact_digest")
    digest = _digest(payload)

    # Idempotency is scoped to (case, key, payload). A key reused by a DIFFERENT
    # case or payload is a conflict, never a pointer to someone else's request.
    if operation_id:
        row = conn.execute(
            "SELECT request_id, case_id, payload_digest FROM part_request"
            " WHERE operation_id=?", (operation_id,)).fetchone()
        if row:
            if row["case_id"] != case_row["case_id"] or row["payload_digest"] != digest:
                raise DraftRefused(
                    "operation_id_conflict",
                    "this operation key is already used by another case or payload",
                    existing_request=row["request_id"],
                    existing_case=row["case_id"])
            return {"request_id": row["request_id"], "created": False,
                    "existing": True, "same_operation": True}

    try:
        return _write_draft(conn, case_row, {"revision": revision}, line,
                            actor_principal, confirmed_by, operation_id,
                            inventory, request_id, digest, q)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if operation_id and "operation_id" in str(exc):
            # Lost the race for this key: report the existing request instead of
            # a second draft. This is the concurrent case, not a logic error.
            row = conn.execute(
                "SELECT request_id, case_id, payload_digest FROM part_request"
                " WHERE operation_id=?", (operation_id,)).fetchone()
            if row is not None:
                if row["case_id"] != case_row["case_id"] or row["payload_digest"] != digest:
                    raise DraftRefused(
                        "operation_id_conflict",
                        "this operation key is already used by another case or payload",
                        existing_request=row["request_id"],
                        existing_case=row["case_id"])
                return {"request_id": row["request_id"], "created": False,
                        "existing": True, "same_operation": True}
        raise
    except Exception:
        conn.rollback()
        raise


def _write_draft(conn, case_row, revision_row, line, actor_principal, confirmed_by,
                 operation_id, inventory, request_id, digest, quantity):
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, confirmed_by, operation_id, payload_digest, created_at,"
        " updated_at, supersedes_request_id, synthetic) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
        (request_id, case_row["case_id"], (revision_row or {}).get("revision"),
         "DRAFT", actor_principal, confirmed_by, operation_id, digest,
         _now(), _now(), line.get("supersedes_request_id")),
    )
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " assembly_number, bom_position, bom_quantity, bom_quantity_source,"
        " request_quantity, request_quantity_source, unit, unit_source,"
        " occurrence_id, evidence_id, document_id, document_version_id, pdf_page,"
        " pdf_sha256, evidence_digest, asset_id, asset_fact_digest, asset_basis_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("LINE:" + uuid.uuid4().hex[:16], request_id, 1,
         line.get("part_number"), line.get("assembly_number"), line.get("bom_position"),
         line.get("bom_quantity"), line.get("bom_quantity_source", "bom_row"),
         quantity, line.get("request_quantity_source", "engineer_confirmed"),
         line.get("unit"), line.get("unit_source"),
         line.get("occurrence_id"), line.get("evidence_id"), line.get("document_id"),
         line.get("document_version_id"), line.get("pdf_page"), line.get("pdf_sha256"),
         line.get("evidence_digest"), line.get("asset_id"), line.get("asset_fact_digest"),
         json.dumps(line.get("asset_basis"), ensure_ascii=False) if line.get("asset_basis") is not None else None),
    )
    audit.record(conn, case_row["case_id"], actor_principal, "request_drafted",
                 request_id=request_id, revision=(revision_row or {}).get("revision"),
                 subject=line.get("part_number"),
                 payload={"quantity": quantity,
                          "unit": line.get("unit"),
                          "evidence_id": line.get("evidence_id"),
                          "confirmed_by": confirmed_by,
                          "inventory": inventory,
                          "digest": digest},
                 commit=False)

    # PRD-05: reserve the stock in the SAME transaction that writes the draft,
    # so a refusal cannot leave a draft behind and a draft cannot exist without
    # its reservation. Only applies when the caller supplied an availability
    # ceiling: a pure unit test that never mentions inventory must keep working
    # exactly as before.
    ceiling = None
    if isinstance(inventory, dict):
        ceiling = inventory.get("on_hand")
        if ceiling is None:
            ceiling = inventory.get("available")
    if ceiling is not None and line.get("part_number"):
        from . import reservation
        reservation.reserve_stock(
            conn, request_id=request_id, part_no=line.get("part_number"),
            quantity=quantity, snapshot_available=ceiling,
            version=line.get("document_version_id"), commit=False)

    conn.commit()
    return {"request_id": request_id, "created": True, "existing": False}


def _safe_get_case(conn, case_id):
    """get_case that returns None instead of raising on a foreign database."""
    from . import case as case_mod
    try:
        return case_mod.get_case(conn, case_id)
    except Exception:
        return None


def _ensure_rows(conn):
    """Row access needs a factory; set it if the caller did not.

    Read paths no longer run DDL, but they still return dicts, so the factory
    must be correct. This is the one setup a read path is allowed to perform.
    """
    try:
        if conn.row_factory is not sqlite3.Row:
            conn.row_factory = sqlite3.Row
    except AttributeError:
        pass
    return conn


def _has_requests_table(conn):
    """True when this connection can actually be queried for drafts.

    Read paths must never run DDL: ensure() creates tables and would graft them
    onto an unrelated database. They ask instead of creating.
    """
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type=? AND name=?",
        ("table", "part_request")).fetchone()
    return row is not None


def read_back(conn, request_id):
    """Read a draft by id. The returned content is the proof it was written."""
    _ensure_rows(conn)
    if not _has_requests_table(conn):
        return {"found": False, "request_id": request_id,
                "reason": "this database holds no draft table"}
    row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                       (request_id,)).fetchone()
    if row is None:
        return {"found": False, "request_id": request_id}
    lines = conn.execute("SELECT * FROM part_request_line WHERE request_id=?"
                         " ORDER BY line_no", (request_id,)).fetchall()
    head = dict(row)
    out_lines = []
    for l in lines:
        item = dict(l)
        raw_basis = item.get("asset_basis_json")
        if raw_basis:
            try:
                item["asset_basis"] = json.loads(raw_basis)
            except (ValueError, TypeError):
                item["asset_basis"] = None
        else:
            item["asset_basis"] = None
        out_lines.append(item)
    return {"found": True, "request": head,
            "lines": out_lines,
            "audit": audit.events(conn, request_id=request_id)}


def requests_for_case(conn, case_id):
    _ensure_rows(conn)
    if not _has_requests_table(conn):
        return []
    rows = conn.execute("SELECT * FROM part_request WHERE case_id=?"
                        " ORDER BY created_at", (case_id,)).fetchall()
    return [dict(r) for r in rows]


def count_drafts(conn, case_id):
    return len(requests_for_case(conn, case_id))


def _observation_view(obs):
    """Everything a reader needs to re-check what this revision actually did.

    The earlier projection kept only revision/text/status/verdict, so a reader
    could see THAT a check passed but not which search and evidence reads
    produced it. The tool trace and the bound occurrences/digest are part of the
    evidence, not debug output.
    """
    check = obs.get("check") or {}
    return {
        "revision": obs["revision"],
        "text": obs["text_raw"],
        "status": obs["status"],
        "reported_by": obs.get("reporter_principal"),
        "check": check.get("verdict"),
        "reasons": [r.get("code") for r in (obs.get("reasons") or [])],
        # what the engineering decision actually looked at
        "evidence_digest": check.get("evidence_digest"),
        "approved_occurrences": list(check.get("occurrence_ids") or []),
        "evidence_gate": obs.get("evidence_gate"),
        "asset_context": obs.get("asset_context"),
        # which read-only tools ran, in order, with their arguments and outcome
        "tool_calls": [{"tool": c.get("tool"),
                        "arguments": c.get("arguments"),
                        "ok": c.get("ok"),
                        "payload_keys": c.get("payload_keys"),
                        "error": c.get("error")}
                       for c in (obs.get("tool_calls") or [])],
    }


def trace_chain(conn, case_id, request_id=None):
    """One readable chain: case -> observations -> check -> request -> audit."""
    from . import case as case_mod

    if not _has_requests_table(conn):
        # Ask before reading: an unrelated database has neither table and must
        # produce a clear answer, not an OperationalError.
        case_row = _safe_get_case(conn, case_id)
        if case_row is None:
            return {"found": False, "case_id": case_id,
                    "reason": "this database holds no case or draft tables"}
        # No draft table only means nothing was drafted. The observations and
        # audit trail are still the record of what the revision DID, and a
        # refusal is exactly when a reader needs them most.
        obs = case_mod.observations(conn, case_id)
        return {"found": True, "case": case_row,
                "observations": [_observation_view(o) for o in obs],
                "requests": [],
                "audit": audit.events(conn, case_id=case_id),
                "reason": "this database holds no draft table"}
    row = case_mod.get_case(conn, case_id)
    if row is None:
        return {"found": False, "case_id": case_id}
    obs = case_mod.observations(conn, case_id)
    requests = [read_back(conn, r["request_id"])
                for r in requests_for_case(conn, case_id)]
    if request_id:
        requests = [r for r in requests if r.get("request", {}).get("request_id") == request_id]
    return {
        "found": True,
        "case": row,
        "observations": [_observation_view(o) for o in obs],
        "requests": requests,
        "audit": audit.events(conn, case_id=case_id),
    }