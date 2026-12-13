# -*- coding: utf-8 -*-
"""Regression tests for the 2026-11-21 code review findings.

Each test pins one defect that the earlier suites did not catch: the logic was
present but did not affect the outcome.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import approval, case, dispatch, request as req  # noqa: E402
from runtime import graph  # noqa: E402

V1 = "DV:34102060932f22cc3714"
OPTS = dict(principal_id="eng:demo", requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8, confirmed_by="eng:demo")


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

    def draft(self, **over):
        payload = dict(OPTS, thread_id=self.thread,
                       requested_text="495765-0000 Pos 100", request_quantity=1)
        payload.update(over)
        out = graph.build_graph(None, self.path).invoke(payload)
        return out, (out.get("request") or {}).get("request_id")

    def counts(self, table):
        return self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]


class TestNoEmptyWorkOrder(_Base):
    """A1: a request with no lines must not produce a work order."""

    def test_gate_refuses_a_request_without_lines(self):
        out, rid = self.draft()
        approval.approve(self.conn, rid, out["case_id"], "eng:demo", V1)
        self.conn.execute("DELETE FROM part_request_line WHERE request_id=?", (rid,))
        self.conn.commit()
        verdict = dispatch.gate(self.conn, rid, V1)
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "request_has_no_lines")

    def test_no_work_order_is_created(self):
        out, rid = self.draft()
        approval.approve(self.conn, rid, out["case_id"], "eng:demo", V1)
        self.conn.execute("DELETE FROM part_request_line WHERE request_id=?", (rid,))
        self.conn.commit()
        enq = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        self.assertFalse(enq["enqueued"])
        self.assertEqual(self.counts("work_order"), 0)


class TestApprovalVersionBinding(_Base):
    """A2: the approval must cite the version the request actually uses."""

    def test_fabricated_version_is_refused(self):
        out, rid = self.draft()
        with self.assertRaises(approval.ApprovalRefused) as ctx:
            approval.approve(self.conn, rid, out["case_id"], "eng:demo",
                             "DV:FABRICATED")
        self.assertEqual(ctx.exception.code, "approval_version_mismatch")

    def test_mismatch_reports_both_values(self):
        out, rid = self.draft()
        try:
            approval.approve(self.conn, rid, out["case_id"], "eng:demo", "DV:X")
        except approval.ApprovalRefused as exc:
            self.assertEqual(exc.detail["approved"], "DV:X")
            self.assertEqual(exc.detail["cited"], V1)

    def test_correct_version_still_approves(self):
        out, rid = self.draft()
        made = approval.approve(self.conn, rid, out["case_id"], "eng:demo", V1)
        self.assertEqual(made["decision"], "APPROVED")

    def test_approval_of_a_lineless_request_is_refused(self):
        out, rid = self.draft()
        self.conn.execute("DELETE FROM part_request_line WHERE request_id=?", (rid,))
        self.conn.commit()
        with self.assertRaises(approval.ApprovalRefused) as ctx:
            approval.approve(self.conn, rid, out["case_id"], "eng:demo", V1)
        self.assertEqual(ctx.exception.code, "request_has_no_lines")


class TestNoFabricatedEvidence(_Base):
    """A3: create_draft must resolve the citation, not just check it is set."""

    def _line(self, **over):
        base = {"part_number": "495765-0000", "bom_position": "100",
                "bom_quantity": 4.0, "request_quantity": 1, "unit": "件",
                "unit_source": "engineer_confirmed",
                "occurrence_id": "OCCV:14a9a04489879fe06e0d",
                "evidence_id": "EVV:062a85ca63e33785ed8c",
                "document_id": "TP-A1-SPC-85603-0106",
                "document_version_id": "issue-B", "pdf_page": 481,
                "pdf_sha256": "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0",
                "evidence_digest": "REALDIGEST",
                "confirmed_by": "eng:demo"}
        base.update(over)
        return base

    def _seed(self):
        cid = case.create_case(self.conn, thread_id="T-SEED",
                               owner_principal="tech:demo")
        case.add_observation(self.conn, cid, "tech:demo", "x", expected_revision=1)
        case.update_revision(self.conn, cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed",
                                    "evidence_digest": "REALDIGEST",
                                    "occurrence_ids": ["OCCV:14a9a04489879fe06e0d"]})
        req.record_confirmation(self.conn, cid, 1, "eng:demo",
                                "OCCV:14a9a04489879fe06e0d", 1, "件")
        return case.get_case(self.conn, cid), case.observations(self.conn, cid)[0]

    def test_fabricated_occurrence_is_refused(self):
        row, rev = self._seed()
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self._line(occurrence_id="OCCV:fake"),
                             "tech:demo", "eng:demo")
        self.assertIn(ctx.exception.code,
                      ("evidence_not_found", "unknown_document_version"))

    def test_mismatched_evidence_id_is_refused(self):
        row, rev = self._seed()
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self._line(evidence_id="EVV:wrong"),
                             "tech:demo", "eng:demo")
        # All citation fields now share one reason so a caller can see which field
        # disagreed; the specific field is in exc.detail["mismatched"].
        self.assertEqual(ctx.exception.code, "evidence_field_mismatch")
        fields = [m["field"] for m in ctx.exception.detail["mismatched"]]
        self.assertIn("evidence_id", fields)

    def test_real_citation_still_passes(self):
        row, rev = self._seed()
        made = req.create_draft(self.conn, row, rev, self._line(),
                                "tech:demo", "eng:demo")
        self.assertTrue(made["created"])


class TestTechnicianClaimStaysPending(_Base):
    """A4 (corrected): a technician's declaration is a CLAIM, never a binding.

    R03 acceptance: "技术员的首条配置请求记录为待确认主张；具备绑定权限的
    工程员写受信配置." An earlier draft of this review tried to let the first
    declaration bind; the independent regression suite caught it, and this test
    now pins the accepted semantics instead.
    """

    def test_first_declaration_is_recorded_as_pending_only(self):
        self.draft(principal_id="tech:demo")
        row = case.case_by_thread(self.conn, self.thread)
        self.assertIsNone(row["bound_configuration"])
        self.assertIsNone(row["bound_version"])
        self.assertEqual(row.get("pending_configuration"), "630451-0200")

    def test_engineer_writes_the_trusted_binding(self):
        out = graph.build_graph(None, self.path).invoke(
            dict(OPTS, thread_id=self.thread, principal_id="eng:demo",
                 requested_text="495765-0000 Pos 100",
                 requested_configuration="630451-0200", request_quantity=1))
        row = case.case_by_thread(self.conn, self.thread)
        self.assertEqual(row["bound_configuration"], "630451-0200")
        self.assertEqual(row["bound_version"], "issue-B")

    def test_technician_cannot_change_a_bound_value(self):
        graph.build_graph(None, self.path).invoke(
            dict(OPTS, thread_id=self.thread, principal_id="eng:demo",
                 requested_text="495765-0000 Pos 100",
                 requested_configuration="630451-0200", request_quantity=1))
        out = graph.build_graph(None, self.path).invoke(
            dict(OPTS, thread_id=self.thread, principal_id="tech:demo",
                 requested_text="495765-0000 Pos 100",
                 requested_configuration="630451-0300", request_quantity=1))
        row = case.case_by_thread(self.conn, self.thread)
        self.assertEqual(row["bound_configuration"], "630451-0200")
        self.assertEqual(row.get("pending_configuration"), "630451-0300")
        self.assertIn("binding_requires_engineer",
                      [r.get("code") for r in (out.get("reasons") or [])])


class TestCliErrorContract(unittest.TestCase):
    """A5: a bad store path must be a structured error, not a traceback.

    R09 note: these tests used the literal path "/nonexistent/x.sqlite" to mean
    "cannot be created". That is true on POSIX but FALSE on Windows, where it
    resolves to D:/nonexistent/x.sqlite -- a perfectly writable location. Once
    the process is allowed to create that directory, case._connect() succeeds and
    the command exits 0, so the test failed for an environment reason rather than
    a product regression. The path is now chosen so that it is uncreatable on the
    platform actually running the test.
    """

    # A store path whose PARENT cannot be created. On Windows a drive that does
    # not exist is the reliable choice; on POSIX, /proc is never writable.
    BAD_STORE = ("Z:/partresolver-no-such-drive/x.sqlite" if os.name == "nt"
                 else "/proc/partresolver-no-such-dir/x.sqlite")

    def _run(self, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(APP.parent))
        return subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=env)

    def test_submit_with_bad_path(self):
        proc = self._run("submit", "--store", self.BAD_STORE,
                         "--request-id", "R")
        self.assertEqual(proc.returncode, 4)
        self.assertIn("error", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)

    def test_approve_with_bad_path(self):
        proc = self._run("approve", "--store", self.BAD_STORE,
                         "--request-id", "R")
        self.assertEqual(proc.returncode, 4)
        self.assertNotIn("Traceback", proc.stderr)


class TestSharedSqlHelper(unittest.TestCase):
    """S1: one implementation instead of four copies."""

    def test_require_row_factory_sets_it(self):
        from partresolver import sqlutil
        conn = sqlite3.connect(":memory:")
        self.assertIs(sqlutil.require_row_factory(conn), conn)
        self.assertIs(conn.row_factory, sqlite3.Row)
        conn.close()

    def test_non_connection_raises_instead_of_passing(self):
        from partresolver import sqlutil

        class NotAConnection:
            pass

        with self.assertRaises(TypeError):
            sqlutil.require_row_factory(NotAConnection())


if __name__ == "__main__":
    unittest.main()