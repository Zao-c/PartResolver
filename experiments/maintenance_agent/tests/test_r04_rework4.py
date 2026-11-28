# -*- coding: utf-8 -*-
"""Regression tests for the fourth R04 acceptance round (2026-11-22).

Two groups were still open: currentness outside the write transaction, and
evidence not bound to the row the revision actually approved.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import case, request as req  # noqa: E402
from runtime import graph  # noqa: E402

SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"


class _Store(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        self.conn = case.open_store(self.path)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def seed(self, thread="T1", digest="REALDIGEST", occurrences=None):
        cid = case.create_case(self.conn, thread_id=thread,
                               owner_principal="tech:demo")
        case.add_observation(self.conn, cid, "tech:demo", "x", expected_revision=1)
        # A revision that recorded no occurrence cannot vouch for any citation,
        # so the default seed names the P01 occurrence.
        check = {"verdict": "passed", "evidence_digest": digest}
        check["occurrence_ids"] = (occurrences if occurrences is not None
                                   else ["OCCV:14a9a04489879fe06e0d"])
        case.update_revision(self.conn, cid, 1, status="REVIEW_PENDING",
                             check=check)
        req.record_confirmation(self.conn, cid, 1, "eng:demo",
                                check["occurrence_ids"][0], 1, "件")
        return case.get_case(self.conn, cid), case.observations(self.conn, cid)[0]

    def line(self, **over):
        base = dict(part_number="495765-0000", bom_position="100",
                    assembly_number="1349775-0101", bom_quantity=4.0,
                    request_quantity=1, unit="件",
                    unit_source="engineer_confirmed",
                    occurrence_id="OCCV:14a9a04489879fe06e0d",
                    evidence_id="EVV:062a85ca63e33785ed8c",
                    document_id="TP-A1-SPC-85603-0106",
                    document_version_id="issue-B", pdf_page=481,
                    pdf_sha256=SHA, evidence_digest="REALDIGEST",
                    confirmed_by="eng:demo")
        base.update(over)
        return base


class TestCurrentnessInsideTheWriter(_Store):
    """A: a newer revision appearing after the graph check must block the write."""

    def test_write_refused_when_a_newer_revision_exists(self):
        row, rev = self.seed()
        # a newer revision arrives BEFORE the write happens
        case.add_observation(self.conn, row["case_id"], "tech:demo",
                             "second observation", expected_revision=2)
        case.update_revision(self.conn, row["case_id"], 2,
                             status="NEEDS_EVIDENCE",
                             reasons=[{"code": "size_claim_has_no_evidence"}])
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self.line(), "tech:demo",
                             "eng:demo")
        self.assertEqual(ctx.exception.code, "revision_superseded_at_write")

    def test_nothing_is_written(self):
        row, rev = self.seed()
        case.add_observation(self.conn, row["case_id"], "tech:demo", "second",
                             expected_revision=2)
        case.update_revision(self.conn, row["case_id"], 2,
                             status="NEEDS_EVIDENCE")
        try:
            req.create_draft(self.conn, row, rev, self.line(), "tech:demo",
                             "eng:demo")
        except req.DraftRefused:
            pass
        for table in ("part_request", "part_request_line", "audit_event"):
            row2 = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()
            count = 0 if row2 is None else self.conn.execute(
                "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            self.assertEqual(count, 0, "%s must stay empty" % table)

    def test_single_revision_still_writes(self):
        row, rev = self.seed()
        made = req.create_draft(self.conn, row, rev, self.line(), "tech:demo",
                                "eng:demo")
        self.assertTrue(made["created"])


class TestEvidenceBoundToTheApprovedRow(_Store):
    """B: a genuine but unrelated citation must be refused."""

    def test_occurrence_outside_the_revision_is_refused(self):
        row, rev = self.seed(occurrences=["OCCV:14a9a04489879fe06e0d"])
        # a real F01 occurrence, but not the one this revision approved
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev,
                             self.line(part_number="359241-0228",
                                       bom_position="A022.1",
                                       assembly_number="2562330-0100",
                                       occurrence_id="OCCV:other",
                                       evidence_id="EVV:other"),
                             "tech:demo", "eng:demo")
        self.assertIn(ctx.exception.code,
                      ("occurrence_not_in_this_revision",
                       "evidence_field_mismatch", "evidence_not_found"))

    def test_missing_digest_is_refused(self):
        row, rev = self.seed()
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self.line(evidence_digest=None),
                             "tech:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "evidence_digest_required")

    def test_revision_without_digest_is_refused(self):
        row, rev = self.seed(digest=None)
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self.line(), "tech:demo",
                             "eng:demo")
        self.assertEqual(ctx.exception.code, "revision_has_no_digest")

    def test_digest_from_another_revision_is_refused(self):
        row, rev = self.seed(digest="REALDIGEST")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev,
                             self.line(evidence_digest="OTHERDIGEST"),
                             "tech:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "evidence_digest_mismatch")

    def test_bom_quantity_tampering_is_refused(self):
        row, rev = self.seed()
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, row, rev, self.line(bom_quantity=999),
                             "tech:demo", "eng:demo")
        self.assertEqual(ctx.exception.code, "evidence_field_mismatch")


class TestCheckSurvivesTheDraftNode(_Store):
    """The engineering verdict must not be erased by later node writes."""

    def test_check_is_persisted_after_a_full_run(self):
        out = graph.build_graph(None, self.path).invoke(dict(
            thread_id="T-CHK", principal_id="eng:demo",
            requested_text="495765-0000 Pos 100",
            requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8,
            confirmed_by="eng:demo", request_quantity=1,
            selected_position="100"))
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        conn = case.open_store_readonly(self.path)
        try:
            obs = case.latest_observation(conn, out["case_id"])
        finally:
            conn.close()
        check = obs.get("check") or {}
        self.assertEqual(check.get("verdict"), "passed")
        self.assertTrue(check.get("evidence_digest"),
                        "the verdict must keep its digest")
        self.assertTrue(check.get("occurrence_ids"),
                        "the verdict must record which occurrences it approved")


if __name__ == "__main__":
    unittest.main()