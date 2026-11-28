# -*- coding: utf-8 -*-
"""Audit events: append-only, one row per business fact.

R04's acceptance asks for ONE trace that joins user text, candidate, rule
verdict, actor, quantity, request id and audit. That is only possible if every
step writes a row rather than a log line.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS audit_event (
    event_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    request_id TEXT,
    revision INTEGER,
    actor_principal TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    subject TEXT,
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_case ON audit_event(case_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_request ON audit_event(request_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure(conn):
    conn.executescript(AUDIT_DDL)
    return conn


def record(conn, case_id, actor_principal, event_kind, request_id=None,
           revision=None, subject=None, payload=None, commit=True):
    """Append one audit row.

    record must NOT run DDL. sqlite3 executes implicit COMMIT around
    executescript, so calling ensure() from inside a business transaction
    silently commits the draft header and lines BEFORE the audit insert runs.
    That is exactly how a trigger-induced audit failure left 1 draft / 1 line /
    0 audit behind. Callers that own a transaction pass commit=False and are
    responsible for the DDL (via ensure) and the commit.
    """
    event_id = "AUD:" + uuid.uuid4().hex[:16]
    conn.execute(
        "INSERT INTO audit_event (event_id, case_id, request_id, revision,"
        " actor_principal, event_kind, subject, payload, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, case_id, request_id, revision, actor_principal, event_kind,
         subject, json.dumps(payload or {}, ensure_ascii=False), _now()),
    )
    if commit:
        conn.commit()
    return event_id


def _has_audit_table(conn):
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type=? AND name=?",
        ("table", "audit_event")).fetchone()
    return row is not None


def events(conn, case_id=None, request_id=None):
    """Read audit rows. Never creates the table.

    ensure() was called here before, which meant reading a store that merely
    lacked the audit table silently created it and changed the file. A read path
    asks whether the table exists; it does not make it exist.
    """
    if not _has_audit_table(conn):
        return []
    if request_id:
        rows = conn.execute("SELECT * FROM audit_event WHERE request_id=?"
                            " ORDER BY created_at, event_id", (request_id,)).fetchall()
    elif case_id:
        rows = conn.execute("SELECT * FROM audit_event WHERE case_id=?"
                            " ORDER BY created_at, event_id", (case_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM audit_event ORDER BY created_at,"
                            " event_id").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item["payload"] or "{}")
        out.append(item)
    return out