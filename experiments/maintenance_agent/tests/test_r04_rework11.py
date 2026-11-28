# -*- coding: utf-8 -*-
"""Regression tests for the eleventh round: unit fidelity and position carry-over."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import case, request as req  # noqa: E402
from runtime import checkpoint, graph  # noqa: E402

SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
P01_OCC = "OCCV:14a9a04489879fe06e0d"


class TestUnitCannotBeOmitted(unittest.TestCase):
    """A confirmed unit must land in the draft, not be silently dropped."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        self.conn = case.open_store(self.path)
        self.cid = case.create_case(self.conn, thread_id="T1",
                                    owner_principal="eng:demo")
        case.add_observation(self.conn, self.cid, "eng:demo", "x",
                             expected_revision=1)
        case.update_revision(self.conn, self.cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed", "evidence_digest": "D1",
                                    "occurrence_ids": [P01_OCC]})
        self.row = case.get_case(self.conn, self.cid)
        self.rev = case.observations(self.conn, self.cid)[0]
        req.record_confirmation(self.conn, self.cid, 1, "eng:demo",
                                P01_OCC, 1, "件")

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def line(self, **over):
        base = dict(part_number="495765-0000", bom_position="100",
                    assembly_number="1349775-0101", bom_quantity=4.0,
                    request_quantity=1, unit="件", unit_source="engineer_confirmed",
                    occurrence_id=P01_OCC,
                    evidence_id="EVV:062a85ca63e33785ed8c",
                    document_id="TP-A1-SPC-85603-0106",
                    document_version_id="issue-B", pdf_page=481,
                    pdf_sha256=SHA, evidence_digest="D1",
                    confirmed_by="eng:demo")
        base.update(over)
        return base

    def test_omitted_unit_is_refused(self):
        line = self.line()
        line.pop("unit")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev, line,
                             "eng:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "confirmation_unit_required")

    def test_null_unit_is_refused(self):
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev,
                             self.line(unit=None), "eng:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "confirmation_unit_required")

    def test_wrong_unit_still_refused(self):
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.row, self.rev,
                             self.line(unit="BOX"), "eng:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "confirmation_unit_mismatch")

    def test_correct_unit_is_accepted(self):
        made = req.create_draft(self.conn, self.row, self.rev, self.line(),
                                "eng:demo", "eng:demo")
        saved = req.read_back(self.conn, made["request_id"])["lines"][0]
        self.assertEqual(saved["unit"], "件")


class TestPositionDoesNotCarryOver(unittest.TestCase):
    """A position chosen in an earlier revision is not this revision's choice."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.store = str(Path(self.folder) / "s.sqlite")
        self.ckpt = str(Path(self.folder) / "c.sqlite")
        self.base = dict(thread_id="T-POS", principal_id="eng:demo",
                         confirmed_by="eng:demo", request_quantity=1,
                         requested_configuration="630451-0200",
                         requested_version="issue-B", budget_left=8)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_second_revision_without_a_position_is_refused(self):
        with checkpoint.make_saver(self.ckpt) as saver:
            app = graph.build_graph(saver, self.store)
            cfg = {"configurable": {"thread_id": "T-POS"}}
            first = app.invoke(dict(self.base, requested_text="359241-0228",
                                    selected_position="A022.1"), cfg)
            self.assertEqual(first["status"], "REQUEST_DRAFTED")
            second = app.invoke(dict(self.base, requested_text="359241-0228"), cfg)
            self.assertNotEqual(second["status"], "REQUEST_DRAFTED",
                                "a stale A022.1 must not be reused")
        conn = case.open_store(self.store)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM part_request").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 1, "only the first revision may draft")

    def test_position_supplied_this_run_is_used(self):
        with checkpoint.make_saver(self.ckpt) as saver:
            app = graph.build_graph(saver, self.store)
            cfg = {"configurable": {"thread_id": "T-POS"}}
            first = app.invoke(dict(self.base, requested_text="359241-0228",
                                    selected_position="A022.1"), cfg)
            self.assertEqual(first["status"], "REQUEST_DRAFTED")
            second = app.invoke(dict(self.base, requested_text="359241-0228",
                                    selected_position="A022.1"), cfg)
            self.assertEqual(second["status"], "REQUEST_DRAFTED")


class TestCaseWithoutTextIsRefused(unittest.TestCase):
    """A case that has no description must be described, not guessed."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.store = str(Path(self.folder) / "s.sqlite")
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8",
                        PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=".;src")
        conn = case.open_store(self.store)
        try:
            case.create_case(conn, requested_configuration="630451-0200",
                             requested_version="2003",
                             owner_principal="tech:demo",
                             thread_id="NO-OBSERVATIONS")
        finally:
            conn.close()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_supplement_without_text_is_refused(self):
        proc = subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", "request",
             "--store", self.store, "--principal", "eng:demo",
             "--confirmed-by", "eng:demo", "--position", "100", "--quantity", "1"],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=self.env)
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["code"], "text_required")

    def test_nothing_is_drafted(self):
        subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", "request",
             "--store", self.store, "--principal", "eng:demo",
             "--confirmed-by", "eng:demo", "--position", "100", "--quantity", "1"],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=self.env)
        import sqlite3
        conn = sqlite3.connect(self.store)
        try:
            # The table may not even exist yet: that is exactly "no draft".
            found = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name='part_request'").fetchone()
            rows = 0 if found is None else conn.execute(
                "SELECT COUNT(*) FROM part_request").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows, 0)


if __name__ == "__main__":
    unittest.main()