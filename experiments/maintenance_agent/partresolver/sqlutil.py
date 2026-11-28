# -*- coding: utf-8 -*-
"""Small SQLite helpers shared by the store modules.

These existed as four near-identical copies inside approval/dispatch/request/
correction. Each copy wrapped the assignment in ``except Exception: pass``, so a
failure to set the row factory surfaced later as an opaque error somewhere else
entirely. One implementation, an explicit failure.
"""
from __future__ import annotations

import sqlite3


def require_row_factory(conn):
    """Make sure rows come back as sqlite3.Row, or say why we cannot."""
    try:
        if conn.row_factory is not sqlite3.Row:
            conn.row_factory = sqlite3.Row
    except AttributeError as exc:
        raise TypeError(
            "expected a sqlite3 connection with a settable row_factory, got %r"
            % type(conn).__name__) from exc
    return conn


def table_exists(conn, name):
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()
    return row is not None


def count_rows(conn, table):
    if not table_exists(conn, table):
        return 0
    return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]