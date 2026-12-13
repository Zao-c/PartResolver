# -*- coding: utf-8 -*-
"""Persistent stock reservations: the thing that stops two requests from
both being told "yes" about the same two pieces.

``inventory.check()`` answers "is there stock on paper". It cannot answer "is
there stock LEFT", because two callers can both read the same snapshot before
either writes. That is the oversell: available 2, two independent requests of 2
each, both pass, four pieces promised.

The fix is not a smarter comparison -- it is a transaction. Every reservation
is a row, every decision happens inside ``BEGIN IMMEDIATE``, and the sum of
live rows is the amount already spoken for. Two threads cannot both see
"reserved = 0" because the second one is blocked until the first commits.

Deliberately NOT in scope: any real ERP. The numbers here are simulated, but
the concurrency behaviour is real, which is the part that was missing.
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

RESERVED = "RESERVED"
RELEASED = "RELEASED"
CONSUMED = "CONSUMED"
STATUSES = (RESERVED, RELEASED, CONSUMED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory_reservation (
    reservation_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    part_no TEXT NOT NULL,
    version TEXT,
    quantity REAL NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('RESERVED','RELEASED','CONSUMED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservation_part_status
    ON inventory_reservation(part_no, status);
"""


class InsufficientAvailableStock(RuntimeError):
    """The request would push committed reservations past the snapshot."""

    def __init__(self, part_no, requested, reserved, available):
        super().__init__(
            "insufficient available stock for %s: requested %s, already "
            "reserved %s, snapshot available %s"
            % (part_no, requested, reserved, available))
        self.code = "insufficient_available_stock"
        self.part_no = part_no
        self.requested = requested
        self.reserved = reserved
        self.available = available

    def as_detail(self):
        return {"part_no": self.part_no, "requested": self.requested,
                "reserved": self.reserved, "available": self.available}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    """Create the ledger. Idempotent, and safe on an existing store."""
    conn.executescript(SCHEMA)
    conn.commit()


def _norm_part(part_no):
    return str(part_no or "").strip().upper()


def reserved_total(conn, part_no):
    """How much of this part is already promised, in RESERVED rows only.

    RELEASED rows stay in the table on purpose: they are the audit trail that
    says "this request once held two pieces and gave them back". Counting them
    as reserved would be the bug; deleting them would lose the evidence.
    """
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM inventory_reservation"
        " WHERE part_no=? AND status=?",
        (_norm_part(part_no), RESERVED)).fetchone()
    return float(row[0] or 0.0)


def _existing(conn, request_id):
    return conn.execute(
        "SELECT * FROM inventory_reservation WHERE request_id=?",
        (request_id,)).fetchone()


def reserve_stock(conn, *, request_id, part_no, quantity, snapshot_available,
                  version=None, commit=True):
    """Reserve `quantity` of `part_no` for `request_id`, or refuse.

    When ``commit=True`` (standalone call), opens its own ``BEGIN IMMEDIATE``
    so the read-then-write cannot interleave with another reservation of the
    same part. When ``commit=False`` (called inside an outer ``BEGIN IMMEDIATE``
    such as ``request._write_draft``), participates in the caller's transaction
    without calling ``executescript()`` (which would implicitly commit the
    outer transaction and leak an orphan draft on refusal).
    """
    if not request_id:
        raise ValueError("a reservation must name its request")
    part = _norm_part(part_no)
    if not part:
        raise ValueError("a reservation must name its part")
    try:
        want = float(quantity)
    except (TypeError, ValueError):
        raise ValueError("reservation quantity must be a number")
    if want <= 0:
        raise ValueError("reservation quantity must be positive")

    def _do_reserve():
        current = _existing(conn, request_id)
        if current is not None:
            return dict(current)

        already = reserved_total(conn, part)
        try:
            available = float(snapshot_available)
        except (TypeError, ValueError):
            available = 0.0
        if available - already < want:
            raise InsufficientAvailableStock(part, want, already, available)

        now = _now()
        reservation_id = uuid4().hex
        conn.execute(
            "INSERT INTO inventory_reservation (reservation_id, request_id,"
            " part_no, version, quantity, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (reservation_id, request_id, part, version, want, RESERVED,
             now, now))
        return dict(_existing(conn, request_id))

    if not commit:
        return _do_reserve()

    # executescript() COMMITS, so it must run before the explicit BEGIN.
    ensure(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _do_reserve()
        conn.commit()
        return row
    except BaseException:
        conn.rollback()
        raise


def release_reservation(conn, request_id, *, commit=True):
    """Give the reservation back (WITHDRAWN / REJECTED). Idempotent.

    Only a RESERVED row is released: re-releasing a RELEASED row would move its
    timestamp and destroy the audit trail of when it actually came back.
    When ``commit=False``, runs inside the caller's active transaction.
    """
    def _do_release():
        current = _existing(conn, request_id)
        if current is None:
            return None
        if current["status"] != RESERVED:
            return dict(current)
        conn.execute(
            "UPDATE inventory_reservation SET status=?, updated_at=?"
            " WHERE request_id=? AND status=?",
            (RELEASED, _now(), request_id, RESERVED))
        return dict(_existing(conn, request_id))

    if not commit:
        return _do_release()

    ensure(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _do_release()
        conn.commit()
        return row
    except BaseException:
        conn.rollback()
        raise


def reconcile_summary(conn, part_no, snapshot_available):
    """The numbers an operator would want to see when a request is disputed."""
    ensure(conn)
    part = _norm_part(part_no)
    reserved = reserved_total(conn, part)
    try:
        available = float(snapshot_available)
    except (TypeError, ValueError):
        available = 0.0
    active = conn.execute(
        "SELECT request_id FROM inventory_reservation"
        " WHERE part_no=? AND status=? ORDER BY created_at, request_id",
        (part, RESERVED)).fetchall()
    return {"part_no": part,
            "snapshot_available": available,
            "reserved": reserved,
            "effective_available": available - reserved,
            "active_request_ids": [row[0] for row in active]}


def reservation_for(conn, request_id):
    """The row for one request, or None. Read-only; never creates the table."""
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='inventory_reservation'").fetchone():
        return None
    row = _existing(conn, request_id)
    return dict(row) if row is not None else None
