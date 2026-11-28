# -*- coding: utf-8 -*-
"""Regression tests for the sixth R04 acceptance round (2026-11-22).

Two blockers: the lock re-read only the revision NUMBER, and the approved
occurrence set still came from the caller argument.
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

SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
P01_OCC = "OCCV:14a9a04489879fe06e0d"


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        self.conn = case.open_store(self.path)
        cid = case.create_case(self.conn, thread_id="T1",
                               owner_principal="tech:demo")
        case.add_observation(self.conn, cid, "tech:demo", "x", expected_revision=1)
        case.update_revision(self.conn, cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed",
                                    "evidence_digest": "P01DIGEST",
                                    "occurrence_ids": [P01_OCC]})
        req.record_confirmation(self.conn, cid, 1, "eng:demo", P01_OCC, 1, "件")
        self.row = case.get_case(self.conn, cid)
        self.rev = case.observations(self.conn, cid)[0]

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
                    pdf_sha256=SHA, evidence_digest="P01DIGEST",
                    confirmed_by="eng:demo")
        base.update(over)
        return base

    def counts(self):
        out = {}
        for table in ("part_request", "part_request_line", "audit_event"):
            found = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()
            out[table] = 0 if found is None else self.conn.execute(
                "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        return out


class TestLockedPathReReadsTheVerdict(_Base):
    """A: flipping the SAME revision to blocked before the write must stop it."""

    def test_blocked_after_preview_writes_nothing(self):
        original = req._load_current_facts
        calls = {"n": 0}

        def flip(conn, case_id, revision):
            facts = original(conn, case_id, revision)
            calls["n"] += 1
            if calls["n"] == 1:
                # the revision number does NOT change, only its verdict
                case.update_revision(conn, case_id, revision,
                                     status="NEEDS_EVIDENCE")
            return facts

        req._load_current_facts = flip
        try:
            with self.assertRaises(req.DraftRefused) as ctx:
                req.create_draft(self.conn, self.row, self.rev, self.line(),
                                 "tech:demo", "eng:demo")
        finally:
            req._load_current_facts = original
        self.assertEqual(ctx.exception.code, "case_blocked_at_write")
        self.assertEqual(self.counts(),
                         {"part_request": 0, "part_request_line": 0,
                          "audit_event": 0})

    def test_unchanged_revision_still_writes(self):
        made = req.create_draft(self.conn, self.row, self.rev, self.line(),
                                "tech:demo", "eng:demo")
        self.assertTrue(made["created"])


class TestMembershipComesFromTheDatabase(_Base):
    """B: editing the caller-supplied occurrence list must not change the verdict."""

    def test_caller_swap_does_not_change_the_verdict(self):
        """Editing the argument must be irrelevant: the DB list still approves P01."""
        forged = dict(self.rev)
        forged["check"] = {"verdict": "passed", "evidence_digest": "P01DIGEST",
                           "occurrence_ids": ["OCCV:somewhere-else"]}
        # The P01 line IS the approved occurrence in the database, so the write
        # must succeed. A passing result here proves the argument was ignored.
        made = req.create_draft(self.conn, self.row, forged, self.line(),
                                "tech:demo", "eng:demo")
        self.assertTrue(made["created"])

    def test_caller_clearing_the_list_does_not_disable_the_check(self):
        forged = dict(self.rev)
        forged["check"] = {"verdict": "passed", "evidence_digest": "P01DIGEST"}
        # With the DB list intact and this line being the approved occurrence,
        # the write must succeed: clearing the ARGUMENT must not break it.
        made = req.create_draft(self.conn, self.row, forged, self.line(),
                                "tech:demo", "eng:demo")
        self.assertTrue(made["created"])

    def test_caller_cannot_widen_membership(self):
        """A real row that this revision did not approve must be refused."""
        forged = dict(self.rev)
        forged["check"] = {"verdict": "passed", "evidence_digest": "P01DIGEST",
                           "occurrence_ids": ["OCCV:0796137c9ebb2f2c6eda"]}
        other = dict(self.line(),
                     part_number="1515495-0100", bom_position="010",
                     occurrence_id="OCCV:0796137c9ebb2f2c6eda",
                     evidence_id="EVV:ca7463b6ff7518117a30")
        with self.assertRaises(req.DraftRefused):
            req.create_draft(self.conn, self.row, forged, other,
                             "tech:demo", "eng:demo")


class TestLegacyRevisionCannotMintDrafts(unittest.TestCase):
    """Ruling 2: read-back is allowed, new drafts need re-verification."""

    def test_revision_without_occurrence_list_is_refused(self):
        folder = tempfile.mkdtemp()
        path = str(Path(folder) / "s.sqlite")
        conn = case.open_store(path)
        try:
            cid = case.create_case(conn, thread_id="T1",
                                   owner_principal="tech:demo")
            case.add_observation(conn, cid, "tech:demo", "x", expected_revision=1)
            case.update_revision(conn, cid, 1, status="REVIEW_PENDING",
                                 check={"verdict": "passed",
                                        "evidence_digest": "D1"})
            row = case.get_case(conn, cid)
            rev = case.observations(conn, cid)[0]
            line = dict(part_number="495765-0000", bom_position="100",
                        assembly_number="1349775-0101", bom_quantity=4.0,
                        request_quantity=1, unit="件", unit_source="engineer_confirmed",
                        occurrence_id=P01_OCC,
                        evidence_id="EVV:062a85ca63e33785ed8c",
                        document_id="TP-A1-SPC-85603-0106",
                        document_version_id="issue-B", pdf_page=481,
                        pdf_sha256=SHA, evidence_digest="D1",
                        confirmed_by="eng:demo")
            with self.assertRaises(req.DraftRefused) as ctx:
                req.create_draft(conn, row, rev, line, "tech:demo", "eng:demo")
            self.assertEqual(ctx.exception.code, "reverification_required")
            # read-back must still work
            self.assertEqual(req.requests_for_case(conn, cid), [])
            self.assertEqual(case.latest_observation(conn, cid)["revision"], 1)
        finally:
            conn.close()
            import shutil
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()