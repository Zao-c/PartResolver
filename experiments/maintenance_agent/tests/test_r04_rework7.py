# -*- coding: utf-8 -*-
"""Regression tests for the seventh round: persisted confirmation + context.

Two acceptance items left open after round 6:
  D  a confirmation must be a persisted fact, not a request field
  C  supplement context must inherit thread, configuration and version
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

from partresolver import case, request as req  # noqa: E402

SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
P01_OCC = "OCCV:14a9a04489879fe06e0d"


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        self.conn = case.open_store(self.path)
        self.cid = case.create_case(self.conn, thread_id="T1",
                                    owner_principal="tech:demo")
        case.add_observation(self.conn, self.cid, "tech:demo", "x",
                             expected_revision=1)
        case.update_revision(self.conn, self.cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed",
                                    "evidence_digest": "D1",
                                    "occurrence_ids": [P01_OCC]})
        self.row = case.get_case(self.conn, self.cid)
        self.rev = case.observations(self.conn, self.cid)[0]

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def line(self, **over):
        base = dict(part_number="495765-0000", bom_position="100",
                    assembly_number="1349775-0101", bom_quantity=4.0,
                    request_quantity=1, unit="件",
                    unit_source="engineer_confirmed",
                    occurrence_id=P01_OCC,
                    evidence_id="EVV:062a85ca63e33785ed8c",
                    document_id="TP-A1-SPC-85603-0106",
                    document_version_id="issue-B", pdf_page=481,
                    pdf_sha256=SHA, evidence_digest="D1",
                    confirmed_by="eng:demo")
        base.update(over)
        return base


class TestConfirmationIsAPersistedFact(_Base):
    """D: a name in the request must never stand in for a confirmation."""

    def test_without_a_confirmation_row_the_write_is_refused(self):
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev, self.line(),
                             "tech:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "confirmation_not_recorded")

    def test_with_a_confirmation_row_the_write_succeeds(self):
        req.record_confirmation(self.conn, self.cid, 1, "eng:demo",
                                P01_OCC, 1, "件")
        made = req.create_draft(self.conn, self.row, self.rev, self.line(),
                                "tech:demo", "eng:demo")
        self.assertTrue(made["created"])

    def test_naming_a_different_engineer_is_refused(self):
        req.record_confirmation(self.conn, self.cid, 1, "eng:demo",
                                P01_OCC, 1, "件")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev,
                             self.line(confirmed_by="someone:else"),
                             "tech:demo", "someone:else")
        self.assertEqual(ctx.exception.code, "confirmation_mismatch")

    def test_confirmation_for_another_occurrence_is_refused(self):
        req.record_confirmation(self.conn, self.cid, 1, "eng:demo",
                                "OCCV:other", 1, "件")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev, self.line(),
                             "tech:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "confirmation_occurrence_mismatch")

    def test_the_graph_persists_the_confirmation_itself(self):
        from runtime import graph
        out = graph.build_graph(None, self.path).invoke(dict(
            thread_id="T-GRAPH", principal_id="eng:demo",
            requested_text="495765-0000 Pos 100",
            requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8,
            confirmed_by="eng:demo", request_quantity=1,
            selected_position="100"))
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        row = self.conn.execute(
            "SELECT confirmed_by, occurrence_id FROM revision_confirmation"
            " WHERE case_id=?", (out["case_id"],)).fetchone()
        self.assertIsNotNone(row, "the confirm node must persist a confirmation")
        self.assertEqual(row["confirmed_by"], "eng:demo")


class TestSupplementContext(unittest.TestCase):
    """C: a supplement inherits the case thread, configuration and version."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8",
                        PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=".;src")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_cli(self, *args):
        import json
        proc = subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", "request",
             "--store", self.path] + list(args),
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=self.env)
        try:
            return json.loads(proc.stdout)
        except Exception:
            return {"_stderr": proc.stderr[-200:]}

    def test_a_2003_case_keeps_its_version_when_only_a_position_is_added(self):
        first = self.run_cli("--principal", "eng:demo", "--confirmed-by", "eng:demo", "--position", "100",
                             "--quantity", "1", "--version", "2003",
                             "--text", "495765-0000 Pos 100")
        self.assertEqual(first["status"], "REQUEST_DRAFTED")
        second = self.run_cli("--principal", "eng:demo", "--confirmed-by", "eng:demo",
                              "--position", "100", "--quantity", "1")
        self.assertEqual(second["status"], "REQUEST_DRAFTED")
        self.assertEqual(second["case_id"], first["case_id"],
                         "a supplement must stay on the same case")
        line = (second.get("readback") or {}).get("lines", [{}])[0]
        self.assertEqual(line.get("document_version_id"),
                         "DV:2743b9ae7cd5e41c529c",
                         "the 2003 edition must not switch to issue-B")

    def test_month_text_only_version_resolves_for_the_draft_lookup(self):
        out = self.run_cli("--thread", "T-TEXT", "--principal", "eng:demo", "--confirmed-by", "eng:demo",
                           "--text", "495765-0000 Pos 100 issue-B",
                           "--position", "100", "--quantity", "1")
        self.assertEqual(out["status"], "REQUEST_DRAFTED",
                         "a version named only in text must reach the lookup")
        line = (out.get("readback") or {}).get("lines", [{}])[0]
        self.assertEqual(line.get("document_version_id"),
                         "DV:34102060932f22cc3714")


if __name__ == "__main__":
    unittest.main()
