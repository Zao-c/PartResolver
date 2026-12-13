# -*- coding: utf-8 -*-
"""Simulated submission: outbox, gate, receipt and reconciliation.

Why an outbox at all
--------------------
The Phase 1 audit found two W4 defects that this round must close:

  1. "the send-side gate has a filter-propagation gap" -- a blocked record could
     still reach the delivery queue.
  2. "marking the event consumed and creating the derived review task can be
     separated" -- an event could be marked delivered while the task it was
     supposed to create silently never existed.

Both are the same failure shape: a status flag advances before the work it
should guarantee. The design below makes the flag follow the work:

    gate blocked        -> NO outbox row at all (delivered count is structurally 0)
    receipt written     -> the work order exists in the same transaction
    anything raises     -> rollback, event stays pending, retry is safe

The simulated receiver deliberately supports losing its reply, because "submit
succeeded but the reply was lost" is a required case.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from . import approval, audit, case, policy, request as request_mod, sqlutil

DISPATCH_DDL = """
CREATE TABLE IF NOT EXISTS outbox_event (
    event_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    operation_id TEXT,
    payload_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    version_at_enqueue TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_outbox_request ON outbox_event(request_id);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox_event(status);

CREATE TABLE IF NOT EXISTS work_order (
    work_order_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    part_number TEXT,
    quantity REAL,
    document_version_id TEXT,
    created_at TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_work_order_request ON work_order(request_id);

CREATE TABLE IF NOT EXISTS dispatch_receipt (
    receipt_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    work_order_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_receipt_event ON dispatch_receipt(event_id);

CREATE TABLE IF NOT EXISTS work_order_acceptance (
    event_id TEXT PRIMARY KEY,
    work_order_id TEXT NOT NULL UNIQUE,
    payload_digest TEXT NOT NULL,
    order_digest TEXT NOT NULL,
    unit TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submission_review_task (
    event_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    work_order_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# Statuses that mean "this event will never be delivered".
BLOCKED = "BLOCKED"
PENDING = "PENDING"
DELIVERED = "DELIVERED"
FAILED = "FAILED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    sqlutil.require_row_factory(conn)
    # Order matters: a database must already look like a case store before the
    # request tables are added, otherwise case.validate_store_path refuses it.
    # Callers are expected to pass a connection opened via case.open_store();
    # when they pass a bare connection we create the case tables through it.
    try:
        conn.execute("SELECT 1 FROM maintenance_case LIMIT 1")
    except Exception:
        conn.executescript(case.CASE_DDL)
    request_mod.ensure(conn)
    conn.executescript(DISPATCH_DDL)
    approval.ensure(conn)
    audit.ensure(conn)
    return conn


class DispatchRefused(RuntimeError):
    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------- the gate
def gate(conn, request_id, current_version_id=None, principal_id=None):
    """Precheck; enqueue and delivery repeat it in their write transaction."""
    ensure(conn)
    return _gate(conn, request_id, current_version_id, principal_id)


def _gate(conn, request_id, current_version_id=None, principal_id=None):
    row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                       (request_id,)).fetchone()
    if row is None:
        return {"allowed": False, "code": "request_not_found"}
    if row["status"] == BLOCKED:
        return {"allowed": False, "code": "request_blocked"}
    if row["status"] not in ("APPROVED", "DELIVERED"):
        return {"allowed": False, "code": "not_approved",
                "status": row["status"]}

    if principal_id is not None:
        try:
            policy.require(principal_id, "request:submit")
        except policy.NotAuthorised as exc:
            return {"allowed": False, "code": "not_authorised",
                    "detail": str(exc)[:120]}
    lines = approval.request_lines(conn, request_id)
    approved = approval.latest(conn, request_id)
    digest = approval.payload_digest(row, lines)
    if lines and approved and approved["payload_digest"] and approved["payload_digest"] != digest:
        return {"allowed": False, "code": "payload_mismatch"}
    problem = approval.current_request_problem(conn, row, lines, current_version_id)
    if problem:
        return {"allowed": False, "code": problem["code"], "detail": problem}
    if not approved or approved["decision"] != "APPROVED" or approved["case_id"] != row["case_id"]:
        return {"allowed": False, "code": "not_approved"}
    if not approved["payload_digest"]:
        return {"allowed": False, "code": "approval_snapshot_missing"}
    if (approved["document_version_id"] != lines[0]["document_version_id"]
            or approved["evidence_digest"] != lines[0]["evidence_digest"]):
        return {"allowed": False, "code": "payload_mismatch"}
    return {"allowed": True, "code": "ok", "request": dict(row), "line": dict(lines[0]),
            "digest": digest, "approval": {"ok": True, "code": "ok",
                                          "approved_version": approved["document_version_id"]}}


def enqueue(conn, request_id, current_version_id=None, principal_id=None,
            operation_id=None):
    """Create the outbox row, but only if the gate allows it.

    Returns {"enqueued": False, "gate": {...}} on refusal -- and nothing is
    written in that case.
    """
    ensure(conn)
    with request_mod._WriteTransaction(conn):
        return _enqueue(conn, request_id, current_version_id, principal_id, operation_id)


def _enqueue(conn, request_id, current_version_id, principal_id, operation_id):
    verdict = _gate(conn, request_id, current_version_id, principal_id)
    if not verdict["allowed"]:
        return {"enqueued": False, "gate": verdict}
    if principal_id is None:
        return {"enqueued": False, "gate": {"allowed": False, "code": "not_authorised"}}

    request_row = verdict["request"]
    digest = verdict["digest"]

    existing = conn.execute("SELECT * FROM outbox_event WHERE request_id=?",
                            (request_id,)).fetchone()
    if existing:
        # Same request -> same event. A different payload under the same request
        # is a conflict, never a silent rewrite.
        if existing["payload_digest"] != digest:
            raise DispatchRefused(
                "payload_mismatch",
                "this request already has an outbox event with a different payload",
                event_id=existing["event_id"])
        return {"enqueued": False, "existing": True,
                "event": dict(existing), "gate": verdict}

    event_id = "EVT:" + uuid.uuid4().hex[:16]
    version = verdict["approval"]["approved_version"]
    conn.execute(
        "INSERT INTO outbox_event (event_id, request_id, case_id, operation_id,"
        " payload_digest, status, attempts, version_at_enqueue, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?,0,?,?,?)",
        (event_id, request_id, request_row["case_id"], operation_id, digest,
         PENDING, version, _now(), _now()))
    audit.record(conn, request_row["case_id"], principal_id,
                 "submission_enqueued", request_id=request_id, subject=event_id,
                 revision=request_row["case_revision"],
                 payload={"version": version, "payload_digest": digest}, commit=False)
    return {"enqueued": True, "event_id": event_id, "gate": verdict}


# ------------------------------------------------------- simulated receiver
def _receiver_create_work_order(conn, event, line):
    """Persist the one simulated receipt-side acceptance for this event."""
    work_order_id = "WO:" + uuid.uuid4().hex[:16]
    conn.execute(
        "INSERT INTO work_order (work_order_id, request_id, case_id, part_number,"
        " quantity, document_version_id, created_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        (work_order_id, event["request_id"], event["case_id"],
         line["part_number"], line["request_quantity"], line["document_version_id"], _now()))
    persisted = _order_for_request(conn, event["request_id"])
    conn.execute("INSERT INTO work_order_acceptance VALUES (?,?,?,?,?)",
                 (event["event_id"], work_order_id, event["payload_digest"],
                  request_mod._digest({"order": dict(persisted), "unit": line["unit"]}),
                  line["unit"]))
    return work_order_id


def deliver(conn, event_id, current_version_id=None, lose_reply=False,
            fail_review_task=False):
    """Recheck current facts under the write lock and drain one event."""
    ensure(conn)
    with request_mod._WriteTransaction(conn):
        return _deliver_locked(conn, event_id, current_version_id, lose_reply, fail_review_task)


def _deliver_locked(conn, event_id, current_version_id, lose_reply, fail_review_task):
    event = conn.execute("SELECT * FROM outbox_event WHERE event_id=?",
                         (event_id,)).fetchone()
    if event is None:
        return {"delivered": False, "code": "event_not_found"}
    if event["status"] == DELIVERED:
        existing = conn.execute(
            "SELECT * FROM dispatch_receipt WHERE event_id=?",
            (event_id,)).fetchone()
        return {"delivered": False, "code": "already_delivered",
                "receipt_id": existing["receipt_id"] if existing else None}
    if event["status"] != PENDING:
        return {"delivered": False, "code": event["last_error"] or "event_not_pending"}

    order = _order_for_request(conn, event["request_id"])
    if order is None:
        verdict = _gate(conn, event["request_id"], current_version_id)
        if verdict["allowed"]:
            if verdict["digest"] != event["payload_digest"]:
                verdict = {"allowed": False, "code": "payload_mismatch"}
            elif verdict["approval"]["approved_version"] != event["version_at_enqueue"]:
                verdict = {"allowed": False, "code": "version_changed_since_approval"}
        if not verdict["allowed"]:
            return _block(conn, event, verdict)
    elif not _matches_acceptance(conn, event, order):
        return {"delivered": False, "code": "acceptance_mismatch"}

    # A failed receipt/task/audit rolls back all work from this attempt while
    # leaving the event retryable under the same write lock.
    conn.execute("SAVEPOINT delivery")
    try:
        if order is None:
            work_order_id = _receiver_create_work_order(conn, event, verdict["line"])
        else:
            work_order_id = order["work_order_id"]
        if order is None and lose_reply:
            _failed_attempt(conn, event_id, "reply_lost")
            result = {"delivered": False, "code": "reply_lost", "work_order_id": work_order_id}
        else:
            receipt_id = _complete_delivery(conn, event, work_order_id,
                                            recovered=order is not None,
                                            fail_review_task=fail_review_task)
            result = {"delivered": True, "work_order_id": work_order_id, "receipt_id": receipt_id}
    except Exception as exc:
        conn.execute("ROLLBACK TO delivery")
        detail = str(exc)[:160]
        _failed_attempt(conn, event_id, detail)
        result = {"delivered": False, "code": "delivery_failed", "detail": detail}
    conn.execute("RELEASE delivery")
    return result


def _block(conn, event, verdict):
    conn.execute("UPDATE outbox_event SET status=?, last_error=?, updated_at=? WHERE event_id=?",
                 (BLOCKED, verdict["code"], _now(), event["event_id"]))
    audit.record(conn, event["case_id"], "system", "submission_blocked",
                 request_id=event["request_id"], subject=event["event_id"],
                 payload={"code": verdict["code"]}, commit=False)
    return {"delivered": False, "code": verdict["code"], "gate": verdict}


def _failed_attempt(conn, event_id, detail):
    conn.execute("UPDATE outbox_event SET attempts=attempts+1, last_error=?, updated_at=?"
                 " WHERE event_id=?", (detail, _now(), event_id))


def _order_for_request(conn, request_id):
    return conn.execute("SELECT * FROM work_order WHERE request_id=?", (request_id,)).fetchone()


def _matches_acceptance(conn, event, order):
    accepted = conn.execute("SELECT * FROM work_order_acceptance WHERE event_id=?",
                            (event["event_id"],)).fetchone()
    return (accepted is not None and accepted["work_order_id"] == order["work_order_id"]
            and accepted["payload_digest"] == event["payload_digest"]
            and accepted["order_digest"] == request_mod._digest(
                {"order": dict(order), "unit": accepted["unit"]})
            and order["case_id"] == event["case_id"]
            and order["document_version_id"] == event["version_at_enqueue"])


def _complete_delivery(conn, event, work_order_id, *, recovered, fail_review_task=False):
    event_id = event["event_id"]
    request_id = event["request_id"]
    receipt_id = "RCP:" + uuid.uuid4().hex[:16]
    conn.execute(
        "INSERT INTO dispatch_receipt (receipt_id, event_id, request_id,"
        " work_order_id, received_at, synthetic) VALUES (?,?,?,?,?,1)",
        (receipt_id, event_id, request_id, work_order_id, _now()))
    if fail_review_task:
        raise RuntimeError("synthetic review task creation failure")
    conn.execute("INSERT INTO submission_review_task VALUES (?,?,?,?,?)",
                 (event_id, request_id, work_order_id, PENDING, _now()))
    conn.execute("UPDATE outbox_event SET status=?, attempts=attempts+?, last_error=NULL,"
                 " updated_at=? WHERE event_id=?",
                 (DELIVERED, int(not recovered), _now(), event_id))
    conn.execute("UPDATE part_request SET status='DELIVERED', updated_at=?"
                 " WHERE request_id=? AND status='APPROVED'",
                 (_now(), request_id))
    audit.record(conn, event["case_id"], "system",
                 "submission_recovered" if recovered else "submission_delivered",
                 request_id=request_id, subject=event_id,
                 payload={"work_order_id": work_order_id, "receipt_id": receipt_id},
                 commit=False)
    return receipt_id


# ------------------------------------------------------------ reconcile
def reconcile(conn):
    """Match each delivered event to its order, receipt, task and audit."""
    ensure(conn)
    orders = conn.execute("SELECT COUNT(*) FROM work_order").fetchone()[0]
    receipts = conn.execute("SELECT COUNT(*) FROM dispatch_receipt").fetchone()[0]
    events = conn.execute("SELECT status, COUNT(*) AS n FROM outbox_event"
                          " GROUP BY status").fetchall()
    by_status = {r["status"]: r["n"] for r in events}
    delivered = by_status.get(DELIVERED, 0)
    delivery_audits = {}
    for row in audit.events(conn):
        if row["event_kind"] in ("submission_delivered", "submission_recovered"):
            delivery_audits.setdefault(row["subject"], []).append(row)
    audit_delivered = sum(map(len, delivery_audits.values()))
    tasks = conn.execute("SELECT COUNT(*) FROM submission_review_task").fetchone()[0]

    # An order without a receipt is the "reply lost" signature.
    orphan_orders = [dict(r) for r in conn.execute(
        "SELECT w.work_order_id, w.request_id FROM work_order w"
        " LEFT JOIN dispatch_receipt r ON r.work_order_id = w.work_order_id"
        " WHERE r.receipt_id IS NULL").fetchall()]
    # A receipt without an order would be worse; report it too.
    orphan_receipts = [dict(r) for r in conn.execute(
        "SELECT r.receipt_id, r.request_id FROM dispatch_receipt r"
        " LEFT JOIN work_order w ON w.work_order_id = r.work_order_id"
        " WHERE w.work_order_id IS NULL").fetchall()]

    mismatched = []
    for event in conn.execute("SELECT * FROM outbox_event WHERE status=?", (DELIVERED,)):
        event_id = event["event_id"]
        order = _order_for_request(conn, event["request_id"])
        receipt = conn.execute("SELECT * FROM dispatch_receipt WHERE event_id=?", (event_id,)).fetchone()
        task = conn.execute("SELECT * FROM submission_review_task WHERE event_id=?", (event_id,)).fetchone()
        recorded = delivery_audits.get(event_id, [])
        if (not order or not _matches_acceptance(conn, event, order)
                or not _matches_order(receipt, event, order)
                or not _matches_order(task, event, order)
                or len(recorded) != 1
                or recorded[0]["request_id"] != event["request_id"]
                or recorded[0]["case_id"] != event["case_id"]
                or recorded[0]["payload"].get("work_order_id") != order["work_order_id"]
                or recorded[0]["payload"].get("receipt_id") != receipt["receipt_id"]):
            mismatched.append(event_id)

    consistent = (orders == receipts == delivered == audit_delivered == tasks
                  and not orphan_orders and not orphan_receipts and not mismatched)
    return {"work_orders": orders, "receipts": receipts,
            "events_by_status": by_status, "audit_delivered": audit_delivered,
            "review_tasks": tasks, "mismatched_events": mismatched,
            "orphan_orders": orphan_orders, "orphan_receipts": orphan_receipts,
            "consistent": consistent}


def _matches_order(row, event, order):
    return (row is not None and row["request_id"] == event["request_id"]
            and row["work_order_id"] == order["work_order_id"])


def recover_lost_reply(conn, event_id):
    """Attach a receipt for a work order that was created but never confirmed."""
    ensure(conn)
    with request_mod._WriteTransaction(conn):
        return _recover_locked(conn, event_id)


def _recover_locked(conn, event_id):
    event = conn.execute("SELECT * FROM outbox_event WHERE event_id=?",
                         (event_id,)).fetchone()
    if event is None:
        return {"recovered": False, "code": "event_not_found"}
    order = _order_for_request(conn, event["request_id"])
    if order is None:
        return {"recovered": False, "code": "no_work_order"}
    existing = conn.execute("SELECT * FROM dispatch_receipt WHERE event_id=?",
                            (event_id,)).fetchone()
    if existing:
        return {"recovered": False, "code": "receipt_exists",
                "receipt_id": existing["receipt_id"]}
    if event["status"] != PENDING or not _matches_acceptance(conn, event, order):
        return {"recovered": False, "code": "acceptance_mismatch"}
    result = _deliver_locked(conn, event_id, None, False, False)
    return {"recovered": result.pop("delivered"), **result}


def status(conn):
    ensure(conn)
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM outbox_event"
                        " GROUP BY status").fetchall()
    return {"events": {r["status"]: r["n"] for r in rows},
            "work_orders": conn.execute(
                "SELECT COUNT(*) FROM work_order").fetchone()[0],
            "receipts": conn.execute(
                "SELECT COUNT(*) FROM dispatch_receipt").fetchone()[0]}
