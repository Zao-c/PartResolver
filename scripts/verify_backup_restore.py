# -*- coding: utf-8 -*-
"""Online hot backup and empty-directory restore drill for the workbench store.

QA-04 in full is a production disaster-recovery programme, which is out of
scope. What is in scope -- and what was genuinely missing -- is the evidence
that a WRITTEN store can be snapshotted while in use, restored into an empty
directory, and verified down to the row.

The distinction that matters here is ``conn.backup()`` versus ``shutil.copy()``.
A file copy of a live SQLite database can capture a torn page: the copy is
byte-plausible and ``integrity_check`` may still say "ok", but a transaction
that was in flight is half present. ``backup()`` goes through SQLite itself, so
the snapshot is a consistent state, not a filesystem accident.

Run it directly for a printable JSON report::

    python scripts/verify_backup_restore.py --source path/to/cases.sqlite

Exit code 0 means the restored copy matched the source on every checked table.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

# Tables whose contents must survive a restore. Ordered so a diff report reads
# like the schema rather than like a dump.
CHECKED_TABLES = (
    "maintenance_case",
    "observation",
    "engineering_check",
    "tool_trace",
    "part_request",
    "part_request_line",
    "revision_confirmation",
    "part_request_approval",
    "approval_request_snapshot",
    "outbox_event",
    "work_order",
    "dispatch_receipt",
    "work_order_acceptance",
    "submission_review_task",
    "inventory_reservation",
    "audit_event",
    "document_import",
    "document_import_version",
    "document_parse_job",
)

# Order is not guaranteed by SQLite, so every table is hashed in a fixed one.
# The key is discovered from the schema rather than hard-coded: a guessed column
# name would either crash the drill or, worse, silently hash an unordered dump.
HASH_ORDER_COLUMN = {
    "maintenance_case": "case_id",
    "observation": "observation_id",
    "engineering_check": "check_id",
    "tool_trace": "trace_id",
    "part_request": "request_id",
    "part_request_line": "line_id",
    "revision_confirmation": "case_id",
    "part_request_approval": "approval_id",
    "approval_request_snapshot": "approval_id",
    "outbox_event": "event_id",
    "work_order": "work_order_id",
    "dispatch_receipt": "receipt_id",
    "submission_review_task": "task_id",
    "inventory_reservation": "reservation_id",
    "audit_event": "event_id",
    "document_import": "document_id",
    "document_import_version": "version_id",
    "document_parse_job": "job_id",
}


def _order_column(conn, table):
    """The column to order by: the known key, else the first primary-key part.

    Falling back to a real column keeps the digest stable even when the schema
    grows a table this script has never seen.
    """
    known = HASH_ORDER_COLUMN.get(table)
    if known:
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(%s)" % table)}
        if known in columns:
            return known
    for row in conn.execute("PRAGMA table_info(%s)" % table):
        if row[5]:                      # pk flag
            return row[1]
    return None


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _rows(conn, table):
    """Every row of `table` in a stable order, as plain dicts."""
    order = _order_column(conn, table)
    sql = "SELECT * FROM %s" % table
    if order:
        sql += " ORDER BY %s" % order
    cursor = conn.execute(sql)
    columns = [d[0] for d in cursor.description]
    rows = []
    for row in cursor.fetchall():
        entry = {}
        for col, val in zip(columns, row):
            if isinstance(val, (bytes, bytearray, memoryview)):
                entry[col] = "sha256:" + hashlib.sha256(bytes(val)).hexdigest()
            else:
                entry[col] = val
        rows.append(entry)
    return rows


def _table_digest(rows):
    blob = json.dumps(rows, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def create_consistent_snapshot(src_db, dst_snapshot):
    """Write a transactionally consistent copy of `src_db` to `dst_snapshot`.

    Uses SQLite's own backup API. This is what makes the result a STATE rather
    than a file: a copy taken mid-transaction is either wholly before or wholly
    after it, never half of it.
    """
    src_db = Path(src_db)
    dst_snapshot = Path(dst_snapshot)
    if not src_db.is_file():
        raise FileNotFoundError("source database not found: %s" % src_db)
    dst_snapshot.parent.mkdir(parents=True, exist_ok=True)

    started = time.perf_counter()
    source = sqlite3.connect(str(src_db))
    try:
        target = sqlite3.connect(str(dst_snapshot))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    return {
        "source": str(src_db),
        "snapshot": str(dst_snapshot),
        "elapsed_ms": round(elapsed_ms, 2),
        "snapshot_bytes": dst_snapshot.stat().st_size,
        "snapshot_sha256": _sha256(dst_snapshot),
        "method": "sqlite3.Connection.backup",
    }


def verify_restored_store(src_db, restored_db):
    """Compare a restored store against its source, table by table.

    Returns a structured report. ``ok`` is True only when the integrity check
    passes AND every checked table hashes identically; anything less is a
    restore that cannot be trusted.
    """
    src_db = Path(src_db)
    restored_db = Path(restored_db)
    for path in (src_db, restored_db):
        if not path.is_file():
            raise FileNotFoundError("database not found: %s" % path)

    started = time.perf_counter()
    source = sqlite3.connect(str(src_db))
    restored = sqlite3.connect(str(restored_db))
    try:
        integrity = restored.execute("PRAGMA integrity_check").fetchone()[0]

        tables = {}
        mismatched = []
        for table in CHECKED_TABLES:
            if not _table_exists(source, table):
                continue
            src_rows = _rows(source, table)
            if not _table_exists(restored, table):
                tables[table] = {"source_rows": len(src_rows), "restored_rows": None,
                                 "match": False, "reason": "table missing"}
                mismatched.append(table)
                continue
            dst_rows = _rows(restored, table)
            src_digest = _table_digest(src_rows)
            dst_digest = _table_digest(dst_rows)
            same = (len(src_rows) == len(dst_rows) and src_digest == dst_digest)
            tables[table] = {
                "source_rows": len(src_rows),
                "restored_rows": len(dst_rows),
                "source_digest": src_digest,
                "restored_digest": dst_digest,
                "match": same,
            }
            if not same:
                mismatched.append(table)
    finally:
        source.close()
        restored.close()

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "source": str(src_db),
        "restored": str(restored_db),
        "integrity_check": integrity,
        "elapsed_ms": round(elapsed_ms, 2),
        "tables": tables,
        "mismatched_tables": mismatched,
        "row_total": sum(t["source_rows"] for t in tables.values()),
        "ok": integrity == "ok" and not mismatched,
    }


def run_drill(src_db, workdir):
    """Snapshot -> restore into an EMPTY directory -> verify. One JSON summary."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    snapshot = workdir / "snapshot.sqlite"
    restore_dir = workdir / "restored"
    restore_dir.mkdir(parents=True, exist_ok=True)
    restored = restore_dir / "cases.sqlite"

    created = create_consistent_snapshot(src_db, snapshot)
    # A restore means "the only copy in a fresh directory", so the snapshot is
    # the source of truth for the restore step, not the live database.
    create_consistent_snapshot(snapshot, restored)
    verified = verify_restored_store(src_db, restored)

    return {"snapshot": created, "verification": verified, "ok": verified["ok"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, help="live SQLite store to back up")
    parser.add_argument("--workdir", default=".backup_drill",
                        help="scratch directory for the snapshot and restore")
    args = parser.parse_args(argv)

    try:
        report = run_drill(args.source, args.workdir)
    except Exception as exc:                      # noqa: BLE001 - CLI boundary
        json.dump({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)},
                  sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 1

    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
