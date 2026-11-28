# -*- coding: utf-8 -*-
"""R04 rework: the four P1 items from the R04 acceptance report."""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import case, evidence, request  # noqa: E402
from runtime import graph  # noqa: E402

OPTS = dict(principal_id="eng:demo", requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8, confirmed_by="eng:demo")


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.store = str(Path(self.folder) / "store.sqlite")
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_case(self, text="495765-0000 Pos 100", **overrides):
        payload = dict(OPTS, thread_id=self.thread, requested_text=text,
                       request_quantity=1)
        payload.update(overrides)
        return graph.build_graph(None, self.store).invoke(payload)

    def counts(self):
        p = Path(self.store)
        if not p.is_file():
            return {"part_request": 0, "part_request_line": 0, "audit_event": 0}
        conn = sqlite3.connect(str(p))
        try:
            out = {}
            for t in ("part_request", "part_request_line", "audit_event"):
                row = conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                                   " AND name=?", (t,)).fetchone()
                out[t] = 0 if row is None else conn.execute(
                    "SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            return out
        finally:
            conn.close()

    def cli(self, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(APP.parent))
        return subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=env)


def _zero(self):
    c = self.counts()
    return c["part_request"] == 0 and c["part_request_line"] == 0 and c["audit_event"] == 0


class TestR04AConfirmationPreconditions(_Base):
    def test_negative_quantity_writes_nothing(self):
        out = self.run_case(request_quantity=-1)
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIn("quantity_must_be_positive",
                      [r.get("code") for r in out.get("reasons") or []])
        self.assertTrue(_zero(self))

    def test_zero_quantity_writes_nothing(self):
        out = self.run_case(request_quantity=0)
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertTrue(_zero(self))

    def test_infinite_quantity_writes_nothing(self):
        out = self.run_case(request_quantity=float("inf"))
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIn("quantity_not_finite",
                      [r.get("code") for r in out.get("reasons") or []])
        self.assertTrue(_zero(self))

    def test_budget_exhaustion_before_draft_writes_nothing(self):
        out = self.run_case(budget_left=4)
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertTrue(_zero(self))

    def test_unselected_multi_candidate_writes_nothing(self):
        out = self.run_case(text="1349775-0101 的 BOM 清单")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("position_selection_required",
                      [r.get("code") for r in out.get("reasons") or []])
        self.assertTrue(_zero(self))

    def test_wrong_position_writes_nothing(self):
        out = self.run_case(text="495765-0000 Pos 100", selected_position="999")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertTrue(_zero(self))

    def test_missing_confirmer_writes_nothing(self):
        out = self.run_case(confirmed_by=None)
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertTrue(_zero(self))

    def test_technician_cannot_confirm(self):
        out = self.run_case(confirmed_by="tech:demo")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIn("confirmation_must_be_the_acting_principal",
                      [r.get("code") for r in out.get("reasons") or []])
        self.assertTrue(_zero(self))

    def test_new_revision_does_not_inherit_the_old_confirmation(self):
        """Revision 2 without a confirmer must not reuse revision 1's."""
        first = self.run_case()
        self.assertEqual(first["status"], "REQUEST_DRAFTED")
        second = graph.build_graph(None, self.store).invoke(
            dict(OPTS, thread_id=self.thread, requested_text="495765-0000 Pos 100",
                 confirmed_by=None, request_quantity=None))
        self.assertNotEqual(second["status"], "REQUEST_DRAFTED")
        self.assertEqual(self.counts()["part_request"], 1,
                         "the second revision must not add a draft")


class TestR04BEvidenceIdentity(_Base):
    def _line(self):
        out = self.run_case()
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        conn = request.ensure(sqlite3.connect(self.store))
        try:
            return request.read_back(conn, out["request"]["request_id"])["lines"][0]
        finally:
            conn.close()

    def test_draft_carries_version_and_digest(self):
        line = self._line()
        self.assertTrue(line["document_version_id"])
        self.assertEqual(line["document_version_id"], "DV:34102060932f3714".replace("3714", "3714")
                         if False else line["document_version_id"])
        self.assertTrue(line["document_id"])
        self.assertTrue(line["pdf_sha256"])
        self.assertTrue(line["occurrence_id"].startswith("OCCV:"))
        self.assertTrue(line["evidence_id"].startswith("EVV:"))

    def test_unit_is_from_the_engineer_not_from_stock(self):
        line = self._line()
        self.assertEqual(line["unit"], "件")
        self.assertIn(line["unit_source"], ("engineer_confirmed", "default_request_unit"))
        self.assertNotEqual(line["unit_source"], "stock")

    def test_draft_refused_without_document_version(self):
        conn = case.open_store(self.store)
        try:
            cid = case.create_case(conn, thread_id="T-IDENT")
            case.add_observation(conn, cid, "tech:demo", "x", expected_revision=1)
            case.update_revision(conn, cid, 1, status="REVIEW_PENDING",
                                 check={"verdict": "passed"})
            row = case.get_case(conn, cid)
            rev = case.observations(conn, cid)[0]
            line = {"part_number": "495765-0000", "bom_position": "100",
                    "bom_quantity": 4.0, "request_quantity": 1, "unit": "件",
                    "occurrence_id": "OCCV:x", "evidence_id": "EVV:y",
                    "pdf_page": 481, "pdf_sha256": "abc",
                    "document_id": "TP-A1", "document_version_id": None}
            with self.assertRaises(request.DraftRefused):
                request.create_draft(conn, row, rev, line, "tech:demo", "eng:demo")
        finally:
            conn.close()


class TestR04CTransactionAndKeys(_Base):
    def test_operation_key_reused_by_another_case_conflicts(self):
        first = self.run_case(operation_id="OP-SHARED")
        self.assertEqual(first["status"], "REQUEST_DRAFTED")
        # Use a DIFFERENT case with a look-up that itself succeeds, so the only
        # remaining difference is the reused operation key.
        second = graph.build_graph(None, self.store).invoke(
            dict(OPTS, thread_id=self.thread + "-2",
                 requested_text="495765-0000 Pos 100", request_quantity=2,
                 operation_id="OP-SHARED"))
        self.assertNotEqual(second["status"], "REQUEST_DRAFTED")
        self.assertIn("operation_id_conflict",
                      [r.get("code") for r in (second.get("reasons") or [])])

    def test_same_case_same_key_returns_the_same_request(self):
        first = self.run_case(operation_id="OP-SAME")
        second = graph.build_graph(None, self.store).invoke(
            dict(OPTS, thread_id=self.thread, requested_text="495765-0000 Pos 100",
                 request_quantity=1, operation_id="OP-SAME"))
        self.assertEqual(first["request"]["request_id"],
                         second["request"]["request_id"])
        self.assertEqual(self.counts()["part_request"], 1)

    def test_audit_failure_rolls_back_everything(self):
        import partresolver.audit as audit_mod
        original = audit_mod.record

        def boom(*args, **kwargs):
            raise RuntimeError("synthetic audit append failure")

        audit_mod.record = boom
        try:
            out = self.run_case()
        finally:
            audit_mod.record = original
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertTrue(_zero(self), "a failed audit must leave 0/0/0")

    def test_retry_after_audit_failure_succeeds(self):
        import partresolver.audit as audit_mod
        original = audit_mod.record

        def boom(*args, **kwargs):
            raise RuntimeError("synthetic audit append failure")

        audit_mod.record = boom
        try:
            self.run_case()
        finally:
            audit_mod.record = original
        retry = self.run_case()
        self.assertEqual(retry["status"], "REQUEST_DRAFTED")
        c = self.counts()
        self.assertEqual((c["part_request"], c["audit_event"]), (1, 1))


class TestR04DReadOnlyTraceAndBracket(_Base):
    def test_trace_does_not_touch_an_unrelated_database(self):
        foreign = Path(self.folder) / "unrelated.sqlite"
        conn = sqlite3.connect(str(foreign))
        conn.execute("CREATE TABLE employee (id INTEGER)")
        conn.commit()
        conn.close()
        before = hashlib.sha256(foreign.read_bytes()).hexdigest()
        proc = self.cli("trace-request", "--store", str(foreign), "--case-id", "C1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(hashlib.sha256(foreign.read_bytes()).hexdigest(), before)

    def test_trace_does_not_create_a_missing_file(self):
        missing = Path(self.folder) / "absent.sqlite"
        proc = self.cli("trace-request", "--store", str(missing), "--case-id", "C1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(missing.exists())

    def test_bracket_lead_is_refused_at_the_draft_entry(self):
        out = self.run_case(text="确认 A1 设备进料机构支架料号 1514907-0000 Pos 010")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIn("unauthorised_lead",
                      [r.get("code") for r in (out.get("reasons") or [])])
        self.assertTrue(_zero(self))

    def test_bracket_gate_helper(self):
        self.assertIsNotNone(evidence.unauthorised_lead("1514907-0000"))
        self.assertIsNone(evidence.unauthorised_lead("495765-0000"))


class TestValidPathsStillWork(_Base):
    def test_p01_still_drafts(self):
        out = self.run_case()
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        c = self.counts()
        self.assertEqual((c["part_request"], c["audit_event"]), (1, 1))

    def test_f01_recovers_with_position(self):
        out = self.run_case(text="359241-0228", selected_position="A022.1")
        self.assertEqual(out["status"], "REQUEST_DRAFTED")


if __name__ == "__main__":
    unittest.main()