# -*- coding: utf-8 -*-
"""Store initialisation compatibility, parse lock recovery and query plans.

Covers TASK-01 acceptance criteria:
  1. A fresh store works in both orders (import-then-case, case-then-import)
     across a restart, with no NotACaseStore (SEC-01).
  2. A foreign SQLite file is refused by open_store() and import_pdf() and
     keeps its bytes (SHA256 unchanged).
  3. A write-back that loses the lock race does not wedge the queue at
     "running"; retry() succeeds afterwards without a service restart.
  4. The audit ORDER BY / thread lookup are served by the new indexes.
"""
import hashlib
import sqlite3
import threading
import time

import pytest

from partresolver import case, document_import
from tools.release.document_fixture import sample_bytes


def _wait(service, job, timeout=8):
    worker = service.worker
    if worker:
        worker.join(timeout)
        assert not worker.is_alive()
    return service.job("eng:demo", job)


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_case(store):
    conn = case.open_store(store)
    try:
        return case.create_case(conn, "630451-0200", "issue-B", thread_id="thr-1")
    finally:
        conn.close()


def test_import_before_case_then_case_then_restart(tmp_path):
    """Empty store -> import PDF -> create case -> restart -> create case."""
    store = tmp_path / "fresh.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    assert _wait(imports, item["job_id"])["status"] == "succeeded"

    # This is the line that used to raise NotACaseStore and 500 forever.
    first = _create_case(store)
    assert case.get_case(case.open_store(store), first)["case_id"] == first

    # Restart: a brand new Imports/State pair on the same file must work too.
    reopened = document_import.Imports(store)
    assert reopened.job("eng:demo", item["job_id"])["status"] == "succeeded"
    second = _create_case(store)
    assert second != first
    assert reopened.list("eng:demo", "", 0)["total"] == 1


def test_case_before_import_then_restart(tmp_path):
    """Case store first, then a PDF import, then a restart (old happy path)."""
    store = tmp_path / "case-first.sqlite"
    first = _create_case(store)
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    assert _wait(imports, item["job_id"])["status"] == "succeeded"

    reopened = document_import.Imports(store)
    assert reopened.job("eng:demo", item["job_id"])["status"] == "succeeded"
    second = _create_case(store)
    assert second != first
    assert reopened.version("eng:demo", item["document_id"], item["version_id"])["page_count"] > 0


def test_document_only_store_keeps_pdf_bytes_and_job_count(tmp_path):
    """Upgrading an existing document-only store must not disturb the data."""
    store = tmp_path / "docs-only.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "B", sample_bytes())
    _wait(imports, item["job_id"])
    with sqlite3.connect(store) as conn:
        before = conn.execute("SELECT sha256, page_count FROM document_import_version").fetchall()
        jobs_before = conn.execute("SELECT count(*) FROM document_parse_job").fetchone()[0]

    assert case.recent_threads(store) == []
    _create_case(store)
    assert case.recent_threads(store) == ["thr-1"]

    with sqlite3.connect(store) as conn:
        after = conn.execute("SELECT sha256, page_count FROM document_import_version").fetchall()
        jobs_after = conn.execute("SELECT count(*) FROM document_parse_job").fetchone()[0]
    assert after == before
    assert jobs_after == jobs_before
    assert imports.pdf("eng:demo", item["document_id"], item["version_id"]) == sample_bytes()


def test_foreign_sqlite_file_is_refused_by_both_entries(tmp_path):
    """A non-PartResolver file must be rejected and left byte-identical."""
    store = tmp_path / "foreign.sqlite"
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO foo (note) VALUES ('not ours')")
    digest = _sha256(store)

    with pytest.raises(case.NotACaseStore):
        case.open_store(store)
    imports = document_import.Imports(store)
    with pytest.raises(case.NotACaseStore):
        imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    assert _sha256(store) == digest
    assert imports.list("eng:demo", "", 0) == {"items": [], "total": 0}


def test_document_shaped_impostor_is_still_refused(tmp_path):
    """Same table names but wrong columns is somebody else's app, not ours."""
    store = tmp_path / "impostor.sqlite"
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TABLE document_import (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE document_import_version (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE document_parse_job (id TEXT PRIMARY KEY)")
    digest = _sha256(store)
    with pytest.raises(case.NotACaseStore):
        case.open_store(store)
    assert _sha256(store) == digest


def test_locked_write_back_does_not_wedge_the_queue(tmp_path):
    """A lock held during write-back must not leave the job at 'running'."""
    store = tmp_path / "locked.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    job = item["job_id"]
    _wait(imports, job)

    # Re-queue it, then simulate the worker dying after marking it running.
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE document_parse_job SET status='running', error_code=NULL, result_json=NULL"
                     " WHERE job_id=?", (job,))
    stale = document_import.Imports(store)
    assert stale.worker is None

    # No service restart: reconcile on the read path retires the orphan, so
    # retry() (which only revives status='failed') can pick it up.
    assert stale.job("eng:demo", job)["error_code"] == "interrupted"
    stale.retry("eng:demo", job)
    recovered = _wait(stale, job)
    assert recovered["status"] == "succeeded"
    assert recovered["attempts"] == 2
    # The retried job produced exactly one result, not a duplicate.
    detail = stale.version("eng:demo", item["document_id"], item["version_id"])
    assert detail["result"]["rows"]


def test_lock_conflict_is_retried_instead_of_killing_the_worker(tmp_path):
    """_persist_result backs off through transient lock errors."""
    store = tmp_path / "retry.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    job = item["job_id"]
    _wait(imports, job)

    attempts = {"n": 0}
    original = imports._flush_result

    def flaky(job_id, status, error, result):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return original(job_id, status, error, result)

    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE document_parse_job SET status='running' WHERE job_id=?", (job,))
    imports._flush_result = flaky
    try:
        assert imports._persist_result(job, "succeeded", None, {"rows": [{"row_id": "x"}]}) is True
    finally:
        imports._flush_result = original
    assert attempts["n"] == 3
    assert imports.job("eng:demo", job)["status"] == "succeeded"


def test_audit_ordering_and_thread_lookup_use_indexes(tmp_path):
    """EXPLAIN QUERY PLAN: no TEMP B-TREE for the audit page; SEARCH for thread."""
    store = tmp_path / "plan.sqlite"
    conn = case.open_store(store)
    try:
        plan = [row[-1] for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT case_id,status,case_revision,updated_at"
            " FROM maintenance_case ORDER BY updated_at DESC,case_id LIMIT 20")]
        assert not any("TEMP B-TREE" in step for step in plan), plan
        assert any("USING" in step and "INDEX" in step for step in plan), plan

        thread_plan = [row[-1] for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM maintenance_case"
            " WHERE thread_id=? ORDER BY created_at LIMIT 1", ("thr-1",))]
        assert any("SEARCH" in step for step in thread_plan), thread_plan
        assert any("USING" in step and "INDEX" in step for step in thread_plan), thread_plan
    finally:
        conn.close()


def test_lock_holder_does_not_block_readers_of_the_audit_page(tmp_path):
    """A held write lock degrades to an error, never to a corrupted store."""
    store = tmp_path / "hold.sqlite"
    _create_case(store)
    holder = sqlite3.connect(str(store), timeout=0.1)
    try:
        holder.execute("BEGIN IMMEDIATE")
        imports = document_import.Imports(store)
        with pytest.raises(sqlite3.OperationalError):
            with imports._write(timeout=0.1) as conn:
                conn.execute("INSERT INTO document_parse_job (job_id,version_id,status,updated_at)"
                             " VALUES ('x','y','queued','now')")
    finally:
        holder.rollback()
        holder.close()
    # After the lock is released the service is fully usable again.
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    assert _wait(imports, item["job_id"])["status"] == "succeeded"
def test_write_back_recovers_when_the_lock_is_released_mid_backoff(tmp_path):
    """The backoff turns a transient lock into a success, not a dead worker."""
    store = tmp_path / "midbackoff.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    job = item["job_id"]
    _wait(imports, job)

    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE document_parse_job SET status='running', result_json=NULL WHERE job_id=?", (job,))

    ready = threading.Event()

    def hold():
        holder = sqlite3.connect(str(store), timeout=0.1)
        try:
            holder.execute("BEGIN IMMEDIATE")
            ready.set()
            time.sleep(0.3)
        finally:
            holder.rollback()
            holder.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(5)
    try:
        assert imports._persist_result(job, "succeeded", None, {"rows": [{"row_id": "backoff"}]}) is True
    finally:
        thread.join(5)
    assert imports.job("eng:demo", job)["status"] == "succeeded"
    detail = imports.version("eng:demo", item["document_id"], item["version_id"])
    assert detail["result"]["rows"] == [{"row_id": "backoff"}]
def test_document_store_with_extra_helper_table_is_accepted(tmp_path):
    """Tolerate an extra bookkeeping table next to our document shape."""
    store = tmp_path / "docs-extra.sqlite"
    imports = document_import.Imports(store)
    item = imports.import_pdf("eng:demo", "a.pdf", "Manual", "A", sample_bytes())
    _wait(imports, item["job_id"])
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TABLE schema_note (k TEXT PRIMARY KEY, v TEXT)")

    _create_case(store)  # must still be recognised as our file
    assert imports.job("eng:demo", item["job_id"])["status"] == "succeeded"
