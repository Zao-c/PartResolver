# -*- coding: utf-8 -*-
"""Regression tests for the third R04 acceptance round (2026-11-22)."""
from __future__ import annotations

import hashlib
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
OPTS = dict(principal_id="eng:demo", requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8, confirmed_by="eng:demo")

BASE_LINE = dict(part_number="495765-0000", bom_position="100",
                 assembly_number="1349775-0101", bom_quantity=4.0,
                 request_quantity=1, unit="件", unit_source="engineer_confirmed",
                 occurrence_id="OCCV:14a9a04489879fe06e0d",
                 evidence_id="EVV:062a85ca63e33785ed8c",
                 document_id="TP-A1-SPC-85603-0106", document_version_id="issue-B",
                 pdf_page=481, pdf_sha256=SHA, evidence_digest="REALDIGEST",
                 confirmed_by="eng:demo")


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
                                    "evidence_digest": "REALDIGEST",
                                    "occurrence_ids": ["OCCV:14a9a04489879fe06e0d"]})
        req.record_confirmation(self.conn, cid, 1, "eng:demo",
                                "OCCV:14a9a04489879fe06e0d", 1, "件")
        self.case_row = case.get_case(self.conn, cid)
        self.rev = case.observations(self.conn, cid)[0]

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def draft(self, **over):
        line = dict(BASE_LINE); line.update(over)
        return req.create_draft(self.conn, self.case_row, self.rev, line,
                                "tech:demo", "eng:demo")


class TestCitationIsFieldByField(unittest.TestCase):
    """B: every cited field must equal the BOM record."""

    def setUp(self):
        _Base.setUp(self)

    tearDown = _Base.tearDown
    draft = _Base.draft

    def _assert_refused(self, **over):
        with self.assertRaises(req.DraftRefused) as ctx:
            self.draft(**over)
        return ctx.exception.code

    def test_wrong_page_refused(self):
        self.assertEqual(self._assert_refused(pdf_page=999),
                         "evidence_field_mismatch")

    def test_wrong_sha_refused(self):
        self.assertEqual(self._assert_refused(pdf_sha256="deadbeef"),
                         "evidence_field_mismatch")

    def test_wrong_document_refused(self):
        self.assertEqual(self._assert_refused(document_id="TP-WRONG"),
                         "evidence_field_mismatch")

    def test_wrong_part_refused(self):
        self.assertEqual(self._assert_refused(part_number="999999-9999"),
                         "evidence_field_mismatch")

    def test_wrong_position_refused(self):
        self.assertEqual(self._assert_refused(bom_position="999"),
                         "evidence_field_mismatch")

    def test_wrong_assembly_refused(self):
        self.assertEqual(self._assert_refused(assembly_number="9999999-9999"),
                         "evidence_field_mismatch")

    def test_spliced_digest_refused(self):
        self.assertEqual(self._assert_refused(evidence_digest="OTHERDIGEST"),
                         "evidence_digest_mismatch")

    def test_correct_citation_passes(self):
        made = self.draft()
        self.assertTrue(made["created"])


class TestPayloadIncludesUnit(unittest.TestCase):
    """C: the digest must cover every business field."""

    def setUp(self):
        _Base.setUp(self)

    tearDown = _Base.tearDown
    draft = _Base.draft

    def test_same_key_different_unit_conflicts(self):
        a = req.create_draft(self.conn, self.case_row, self.rev,
                             dict(BASE_LINE), "tech:demo", "eng:demo",
                             operation_id="OP-U")
        self.assertTrue(a["created"])
        line = dict(BASE_LINE, unit="箱")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.case_row, self.rev, line,
                             "tech:demo", "eng:demo", operation_id="OP-U")
        # The unit is now validated against the persisted confirmation before the
        # idempotency key is consulted, so the more precise reason wins.
        self.assertIn(ctx.exception.code,
                      ("confirmation_unit_mismatch", "operation_id_conflict"))

    def test_same_key_same_payload_is_idempotent(self):
        a = req.create_draft(self.conn, self.case_row, self.rev,
                             dict(BASE_LINE), "tech:demo", "eng:demo",
                             operation_id="OP-S")
        b = req.create_draft(self.conn, self.case_row, self.rev,
                             dict(BASE_LINE), "tech:demo", "eng:demo",
                             operation_id="OP-S")
        self.assertEqual(a["request_id"], b["request_id"])
        self.assertTrue(b.get("same_operation"))


class TestReadPathsDoNotCreateAuditTable(unittest.TestCase):
    """D: a store missing audit_event must be read without creating it."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        conn = case.open_store(self.path)
        cid = case.create_case(conn, thread_id="T1", owner_principal="tech:demo")
        case.add_observation(conn, cid, "tech:demo", "x", expected_revision=1)
        case.update_revision(conn, cid, 1, status="REVIEW_PENDING",
                             check={"verdict": "passed",
                                    "evidence_digest": "REALDIGEST",
                                    "occurrence_ids": ["OCCV:14a9a04489879fe06e0d"]})
        req.record_confirmation(conn, cid, 1, "eng:demo",
                                "OCCV:14a9a04489879fe06e0d", 1, "件")
        self.rid = req.create_draft(conn, case.get_case(conn, cid),
                                    case.observations(conn, cid)[0],
                                    dict(BASE_LINE), "tech:demo",
                                    "eng:demo")["request_id"]
        conn.execute("DROP TABLE audit_event")
        conn.commit()
        conn.close()
        self.conn = sqlite3.connect(self.path)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_read_back_does_not_recreate_the_audit_table(self):
        before = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        got = req.read_back(self.conn, self.rid)
        after = hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        self.assertTrue(got["found"])
        self.assertEqual(before, after, "reading must not change the file")

    def test_audit_table_stays_absent(self):
        req.read_back(self.conn, self.rid)
        row = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=? ",
            ("audit_event",)).fetchone()
        self.assertIsNone(row)


class TestSharedWriterAuthorisation(unittest.TestCase):
    """D: the shared writer must refuse an unauthorised lead itself."""

    def setUp(self):
        _Base.setUp(self)

    tearDown = _Base.tearDown

    def test_bracket_lead_refused_with_the_authorisation_reason(self):
        line = dict(BASE_LINE, part_number="1514907-0000")
        with self.assertRaises(req.DraftRefused) as ctx:
            req.create_draft(self.conn, self.case_row, self.rev, line,
                             "tech:demo", "eng:demo")
        # The reason must be authorisation, not a citation mismatch: the gate has
        # to be reachable, otherwise it is code that never runs.
        self.assertEqual(ctx.exception.code, "unauthorised_lead")


class TestPartialConfirmation(unittest.TestCase):
    """A: naming only the confirmer must not borrow the old position/quantity."""

    def test_partial_second_revision_writes_nothing(self):
        from runtime import checkpoint
        folder = tempfile.mkdtemp()
        store = os.path.join(folder, "s.sqlite")
        ckpt = os.path.join(folder, "c.sqlite")
        base = dict(OPTS, thread_id="T1",
                    requested_text="495765-0000 Pos 100", request_quantity=1,
                    selected_position="100")
        with checkpoint.make_saver(ckpt) as saver:
            app = graph.build_graph(saver, store)
            cfg = {"configurable": {"thread_id": "T1"}}
            first = app.invoke(dict(base), cfg)
            self.assertEqual(first["status"], "REQUEST_DRAFTED")
            second = app.invoke({"thread_id": "T1", "principal_id": "tech:demo",
                                 "requested_text": "495765-0000 Pos 100",
                                 "budget_left": 8, "confirmed_by": "eng:demo"}, cfg)
            self.assertNotEqual(second["status"], "REQUEST_DRAFTED")
            self.assertIsNone(second.get("request"),
                              "a refused run must not echo the old request id")
        conn = sqlite3.connect(store)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM part_request").fetchone()[0], 1)
        conn.close()


if __name__ == "__main__":
    unittest.main()