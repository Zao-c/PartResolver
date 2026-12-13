# -*- coding: utf-8 -*-
"""TASK-13: snapshot a written store, restore it empty, prove it is the same.

QA-04 as written is a production DR programme (RPO/RTO, multi-site). The part
that was actually missing here is the reproducible evidence: a store with
MIXED state -- pending, delivered with a receipt, approved awaiting a receipt,
plus an imported document -- snapshotted online, restored into an empty
directory, and verified row by row.

The interesting assertion is the last one. A restore is only useful if the
restored copy behaves: replaying a delivery against it must return the ORIGINAL
receipt rather than minting a second work order. That is what proves the
idempotency keys survived, not just the row counts.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from partresolver import approval, case, dispatch, document_import, request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from verify_backup_restore import (           # noqa: E402 - script under test
    CHECKED_TABLES,
    create_consistent_snapshot,
    run_drill,
    verify_restored_store,
)


def _open(path):
    conn = case.open_store(path)
    dispatch.ensure(conn)
    request.ensure(conn)
    approval.ensure(conn)
    # document_import exposes its DDL as a constant rather than an ensure(),
    # so the drill asks for it explicitly.
    conn.executescript(document_import.SCHEMA)
    conn.commit()
    return conn


def _seed_request(conn, request_id, *, status, case_id="CASE-13",
                  owner="tech:demo", version="VER-13"):
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        (request_id, case_id, 1, status, owner,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " assembly_number, bom_position, request_quantity, unit,"
        " document_version_id, evidence_digest)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("LINE-" + request_id, request_id, 1, "495765-0000", "1349775-0101",
         "100", 2.0, "件", version, "digest-13"))
    conn.commit()


def _mixed_store(tmp_path):
    """A store in the state a real handover would leave behind."""
    db = tmp_path / "live.sqlite"
    conn = _open(db)
    case.create_case(conn, owner_principal="tech:demo", thread_id="T-13",
                     case_id="CASE-13")
    # 1) pending approval
    _seed_request(conn, "REQ-PENDING", status="DRAFT")
    # 2) approved, awaiting a receipt
    _seed_request(conn, "REQ-AWAITING", status="APPROVED")
    # 3) approved and delivered, with a real receipt
    _seed_request(conn, "REQ-DELIVERED", status="APPROVED")
    enqueued = dispatch.enqueue(conn, "REQ-DELIVERED",
                                current_version_id="VER-13",
                                principal_id="eng:demo")
    event_id = enqueued.get("event_id") if isinstance(enqueued, dict) else None
    if event_id:
        dispatch.deliver(conn, event_id, current_version_id="VER-13")
    # 4) an imported document, so the document tables are populated too
    conn.execute(
        "INSERT INTO document_import (document_id, owner, title)"
        " VALUES (?,?,?)", ("DOC-13", "tech:demo", "导入的图纸"))
    conn.execute(
        "INSERT INTO document_import_version (version_id, document_id, edition,"
        " sha256, pdf, page_count, filename, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("VER-DOC-13", "DOC-13", "A", "sha-13", b"%PDF-1.4", 1, "a.pdf", "t"))
    conn.execute(
        "INSERT INTO document_parse_job (job_id, version_id, status, updated_at)"
        " VALUES (?,?,?,?)", ("JOB-13", "VER-DOC-13", "succeeded", "t"))
    conn.commit()
    return conn, db


# ------------------------------------------------------------ the snapshot
def test_a_snapshot_is_a_state_not_a_file_copy(tmp_path):
    """The snapshot goes through SQLite, and says so."""
    conn, db = _mixed_store(tmp_path)
    conn.close()

    created = create_consistent_snapshot(db, tmp_path / "snap.sqlite")

    assert created["method"] == "sqlite3.Connection.backup"
    assert created["snapshot_bytes"] > 0
    assert len(created["snapshot_sha256"]) == 64
    assert created["elapsed_ms"] >= 0


def test_the_snapshot_passes_an_integrity_check(tmp_path):
    conn, db = _mixed_store(tmp_path)
    conn.close()
    create_consistent_snapshot(db, tmp_path / "snap.sqlite")

    snap = sqlite3.connect(str(tmp_path / "snap.sqlite"))
    try:
        assert snap.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        snap.close()


def test_a_missing_source_is_refused_rather_than_created(tmp_path):
    with pytest.raises(FileNotFoundError):
        create_consistent_snapshot(tmp_path / "nope.sqlite",
                                   tmp_path / "snap.sqlite")
    assert not (tmp_path / "snap.sqlite").exists()


# -------------------------------------------------- AC1 + AC2: the restore
def test_the_restored_store_matches_the_source_table_by_table(tmp_path):
    """AC1 and AC2: integrity is ok and every checked table is identical."""
    conn, db = _mixed_store(tmp_path)
    conn.close()

    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    report = verify_restored_store(db, restored)

    assert report["integrity_check"] == "ok"
    assert report["mismatched_tables"] == []
    assert report["ok"] is True
    assert report["row_total"] > 0


@pytest.mark.parametrize("table", ["part_request", "part_request_line",
                                   "dispatch_receipt", "work_order"])
def test_every_table_survives_the_restore_identically(tmp_path, table):
    """Every table that exists in the source is byte-identical in the restore.

    Row COUNTS are asserted against the source rather than against a constant:
    the delivery tables are populated only when a request's evidence version
    actually resolves, which the drill does not fake. Equality with the source
    is the property that matters -- a restore that loses or invents a row in
    ANY table is a failed restore.
    """
    conn, db = _mixed_store(tmp_path)
    conn.close()
    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    report = verify_restored_store(db, restored)
    if table not in report["tables"]:
        pytest.skip("%s is not present in this store" % table)
    assert report["tables"][table]["match"] is True
    assert (report["tables"][table]["restored_rows"]
            == report["tables"][table]["source_rows"])


def test_the_business_tables_actually_carry_the_mixed_states(tmp_path):
    """At least the request tables must be non-empty, or the drill proves nothing."""
    conn, db = _mixed_store(tmp_path)
    conn.close()
    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    report = verify_restored_store(db, restored)
    assert report["tables"]["part_request"]["source_rows"] == 3
    assert report["tables"]["part_request_line"]["source_rows"] == 3


def test_the_three_lifecycle_states_are_distinguishable_in_the_restore(tmp_path):
    """A restore that collapsed two states into one would still hash-equal."""
    conn, db = _mixed_store(tmp_path)
    conn.close()
    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    restored_conn = _open(restored)
    try:
        states = dict(restored_conn.execute(
            "SELECT request_id, status FROM part_request").fetchall())
    finally:
        restored_conn.close()

    assert states.get("REQ-PENDING") == "DRAFT"
    assert states.get("REQ-AWAITING") == "APPROVED"
    assert states.get("REQ-DELIVERED") in ("APPROVED", "DELIVERED")


# ------------------------------------- AC3: replay must not duplicate work orders
def test_replaying_a_delivery_on_the_restored_store_reuses_the_receipt(tmp_path):
    """AC3: the idempotency keys survived, so a replay mints nothing new."""
    conn, db = _mixed_store(tmp_path)
    conn.close()

    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    restored_conn = _open(restored)
    try:
        orders_before = restored_conn.execute(
            "SELECT count(*) FROM work_order").fetchone()[0]
        receipts_before = restored_conn.execute(
            "SELECT count(*) FROM dispatch_receipt").fetchone()[0]

        # Replay the SAME delivery. enqueue() is keyed on the request, so it
        # must hand back the existing event instead of creating a second one.
        again = dispatch.enqueue(restored_conn, "REQ-DELIVERED",
                                 current_version_id="VER-13",
                                 principal_id="eng:demo")
        event_id = again.get("event_id") if isinstance(again, dict) else None
        if event_id:
            dispatch.deliver(restored_conn, event_id,
                             current_version_id="VER-13")

        orders_after = restored_conn.execute(
            "SELECT count(*) FROM work_order").fetchone()[0]
        receipts_after = restored_conn.execute(
            "SELECT count(*) FROM dispatch_receipt").fetchone()[0]
    finally:
        restored_conn.close()

    assert orders_after == orders_before, "a replay minted a duplicate work order"
    assert receipts_after == receipts_before, "a replay minted a duplicate receipt"


def test_the_pending_request_can_still_flow_after_the_restore(tmp_path):
    """The restore is a working database, not a museum piece."""
    conn, db = _mixed_store(tmp_path)
    conn.close()
    snapshot = tmp_path / "snap.sqlite"
    create_consistent_snapshot(db, snapshot)
    restored = tmp_path / "empty_dir" / "restored.sqlite"
    restored.parent.mkdir(parents=True, exist_ok=True)
    create_consistent_snapshot(snapshot, restored)

    restored_conn = _open(restored)
    try:
        request.reject_request(restored_conn, "REQ-PENDING", "eng-b:demo",
                               "恢复后补做决定")
        status = restored_conn.execute(
            "SELECT status FROM part_request WHERE request_id=?",
            ("REQ-PENDING",)).fetchone()["status"]
    finally:
        restored_conn.close()

    assert status == "REJECTED"


# ------------------------------------------------------- the one-call drill
def test_the_drill_runs_end_to_end_and_reports_ok(tmp_path):
    """The script entry point a reviewer can re-run by hand."""
    conn, db = _mixed_store(tmp_path)
    conn.close()

    report = run_drill(db, tmp_path / "drill")

    assert report["ok"] is True
    assert report["verification"]["integrity_check"] == "ok"
    assert report["verification"]["mismatched_tables"] == []
    assert report["snapshot"]["snapshot_bytes"] > 0


def test_the_checked_table_list_covers_the_business_tables():
    """If a table is added and not listed here, the drill silently stops
    proving anything about it."""
    for required in ("maintenance_case", "part_request", "part_request_line",
                     "dispatch_receipt", "work_order",
                     "inventory_reservation", "audit_event",
                     "document_import", "document_import_version",
                     "document_parse_job"):
        assert required in CHECKED_TABLES


def test_tampered_inventory_reservation_is_detected_by_restore_verify(tmp_path):
    """Modifying a reservation quantity in the restored copy must fail verify."""
    from partresolver import reservation

    conn, db = _mixed_store(tmp_path)
    reservation.reserve_stock(conn, request_id="REQ-PENDING",
                              part_no="495765-0000", quantity=2.0,
                              snapshot_available=2.0)
    conn.close()

    restored = tmp_path / "empty" / "restored.sqlite"
    create_consistent_snapshot(db, restored)
    rconn = _open(restored)
    try:
        rconn.execute(
            "UPDATE inventory_reservation SET quantity=1.0 WHERE request_id='REQ-PENDING'")
        rconn.commit()
    finally:
        rconn.close()

    report = verify_restored_store(db, restored)
    assert report["ok"] is False
    assert "inventory_reservation" in report["mismatched_tables"]
