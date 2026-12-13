# -*- coding: utf-8 -*-
"""Regression tests for the second R04 acceptance round (2026-11-22).

Each test pins one P1 that the earlier suites could not see because the logic
existed but did not affect the observable outcome.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import audit, case, dispatch, request as req  # noqa: E402
from runtime import graph  # noqa: E402

V1 = "DV:34102060932f22cc3714"
OPTS = dict(principal_id="eng:demo", requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8, confirmed_by="eng:demo")

LINE = dict(part_number="495765-0000", bom_position="100", bom_quantity=4.0,
            request_quantity=1, unit="件", unit_source="engineer_confirmed",
            occurrence_id="OCCV:14a9a04489879fe06e0d",
            evidence_id="EVV:062a85ca63e33785ed8c",
            document_id="TP-A1-SPC-85603-0106", document_version_id="issue-B",
            pdf_page=481,
            pdf_sha256="a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0",
            evidence_digest="REALDIGEST",
            confirmed_by="eng:demo")


def _counts(conn):
    out = {}
    for t in ("part_request", "part_request_line", "audit_event"):
        row = conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                           " AND name=?", (t,)).fetchone()
        out[t] = 0 if row is None else conn.execute(
            "SELECT COUNT(*) FROM %s" % t).fetchone()[0]
    return out


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "store.sqlite")
        self.conn = case.open_store(self.path)
        dispatch.ensure(self.conn)
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def seed_case(self, thread=None):
        cid = case.create_case(self.conn, thread_id=thread or self.thread,
                               owner_principal="tech:demo")
        case.add_observation(self.conn, cid, "tech:demo", "x", expected_revision=1)
        case.update_revision(self.conn, cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed",
                                    "evidence_digest": "REALDIGEST",
                                    "occurrence_ids": ["OCCV:14a9a04489879fe06e0d"]})
        req.record_confirmation(self.conn, cid, 1, "eng:demo",
                                "OCCV:14a9a04489879fe06e0d", 1, "件")
        return case.get_case(self.conn, cid), case.observations(self.conn, cid)[0]


class TestAuditFailureIsAtomic(_Base):
    """R04-C: a real SQLite trigger must roll everything back."""

    def test_trigger_failure_leaves_no_rows(self):
        row, rev = self.seed_case()
        self.conn.executescript(
            "CREATE TRIGGER block_audit BEFORE INSERT ON audit_event "
            "BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END;")
        self.conn.commit()
        with self.assertRaises(Exception):
            req.create_draft(self.conn, row, rev, LINE, "tech:demo", "eng:demo")
        self.assertEqual(_counts(self.conn),
                         {"part_request": 0, "part_request_line": 0,
                          "audit_event": 0})

    def test_retry_after_failure_succeeds_once(self):
        row, rev = self.seed_case()
        self.conn.executescript(
            "CREATE TRIGGER block_audit BEFORE INSERT ON audit_event "
            "BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END;")
        self.conn.commit()
        try:
            req.create_draft(self.conn, row, rev, LINE, "tech:demo", "eng:demo")
        except Exception:
            pass
        self.conn.executescript("DROP TRIGGER block_audit;")
        self.conn.commit()
        made = req.create_draft(self.conn, row, rev, LINE, "tech:demo", "eng:demo")
        self.assertTrue(made["created"])
        self.assertEqual(_counts(self.conn),
                         {"part_request": 1, "part_request_line": 1,
                          "audit_event": 1})

    def test_audit_record_does_not_run_ddl(self):
        """record() must not call ensure(); executescript commits implicitly."""
        conn = sqlite3.connect(":memory:")
        audit.ensure(conn)
        conn.execute("BEGIN")
        audit.record(conn, "C1", "tech:demo", "test_event", commit=False)
        # still inside the transaction: nothing committed yet
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0], 1)
        conn.rollback()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0], 0)
        conn.close()


class TestConcurrentSameKey(_Base):
    """R04-C: two connections race for one operation key."""

    def test_only_one_request_survives(self):
        row, rev = self.seed_case()
        results = []

        def worker():
            c2 = case.open_store(self.path)
            try:
                got = req.create_draft(c2, row, rev, LINE, "tech:demo", "eng:demo",
                                       operation_id="OP-RACE")
                results.append((got["request_id"], got["created"]))
            except Exception as exc:
                results.append((type(exc).__name__, getattr(exc, "code", "")))
            finally:
                c2.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        count = self.conn.execute("SELECT COUNT(*) FROM part_request").fetchone()[0]
        self.assertEqual(count, 1, "the key must persist exactly one request")
        ids = {r[0] for r in self.conn.execute(
            "SELECT request_id FROM part_request").fetchall()}
        self.assertEqual(len(ids), 1)


class TestReadPathsNeverWrite(_Base):
    """R04-D: the shared read functions must be pure queries."""

    def _unrelated(self):
        p = Path(self.folder) / "unrelated.sqlite"
        conn = sqlite3.connect(str(p))
        conn.execute("CREATE TABLE employee (id INTEGER)")
        conn.commit()
        conn.close()
        return p

    def test_read_back_does_not_touch_a_foreign_database(self):
        p = self._unrelated()
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        conn = sqlite3.connect(str(p))
        got = req.read_back(conn, "MISSING")
        conn.close()
        self.assertFalse(got["found"])
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before)

    def test_requests_for_case_does_not_touch_a_foreign_database(self):
        p = self._unrelated()
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        conn = sqlite3.connect(str(p))
        self.assertEqual(req.requests_for_case(conn, "C1"), [])
        conn.close()
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before)

    def test_trace_chain_does_not_touch_a_foreign_database(self):
        p = self._unrelated()
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        conn = sqlite3.connect(str(p))
        got = req.trace_chain(conn, "C1")
        conn.close()
        self.assertFalse(got["found"])
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before)

    def test_foreign_database_keeps_only_its_own_table(self):
        p = self._unrelated()
        conn = sqlite3.connect(str(p))
        req.read_back(conn, "MISSING")
        conn.close()
        check = sqlite3.connect(str(p))
        tables = {r[0] for r in check.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        check.close()
        self.assertEqual(tables, {"employee"})


class TestConfirmationDoesNotCarryOver(unittest.TestCase):
    """R04-A: a new revision must not spend the previous confirmation."""

    def test_second_revision_without_confirmation_writes_nothing(self):
        from runtime import checkpoint
        folder = tempfile.mkdtemp()
        store = os.path.join(folder, "s.sqlite")
        ckpt = os.path.join(folder, "c.sqlite")
        base = dict(OPTS, thread_id="T1",
                    requested_text="495765-0000 Pos 100", request_quantity=1)
        with checkpoint.make_saver(ckpt) as saver:
            app = graph.build_graph(saver, store)
            cfg = {"configurable": {"thread_id": "T1"}}
            first = app.invoke(dict(base), cfg)
            self.assertEqual(first["status"], "REQUEST_DRAFTED")
            second = app.invoke({"thread_id": "T1", "principal_id": "tech:demo",
                                 "requested_text": "495765-0000 Pos 100",
                                 "budget_left": 8}, cfg)
            self.assertNotEqual(second["status"], "REQUEST_DRAFTED")
        conn = sqlite3.connect(store)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM part_request").fetchone()[0], 1)
        conn.close()


class TestEvidenceDigestIsRecorded(_Base):
    """R04-B: the draft must cite the evidence the check actually used."""

    def test_draft_carries_a_digest(self):
        row, rev = self.seed_case()
        made = req.create_draft(self.conn, row, rev, LINE, "tech:demo", "eng:demo")
        line = self.conn.execute(
            "SELECT evidence_digest FROM part_request_line WHERE request_id=?",
            (made["request_id"],)).fetchone()
        self.assertTrue(line["evidence_digest"])

    def test_digest_changes_with_the_evidence(self):
        from partresolver import policy
        a = policy.evidence_digest([dict(occurrence_id="O1", evidence_id="E1",
                                         pdf_page=1, pdf_sha256="aa")])
        b = policy.evidence_digest([dict(occurrence_id="O1", evidence_id="E1",
                                         pdf_page=2, pdf_sha256="aa")])
        self.assertNotEqual(a, b)


if __name__ == "__main__":
    unittest.main()