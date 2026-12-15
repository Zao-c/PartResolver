# -*- coding: utf-8 -*-
"""R04: draft requests, mock inventory, and the zero-draft-on-conflict rule."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import config, audit, case, inventory, request  # noqa: E402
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

    def conn(self):
        return request.ensure(sqlite3.connect(self.store))


class TestMockInventory(unittest.TestCase):
    def test_snapshot_is_marked_synthetic(self):
        self.assertTrue(inventory.summary()["synthetic"])

    def test_available(self):
        self.assertEqual(inventory.check("495765-0000", 1)["status"], "available")

    def test_insufficient(self):
        self.assertEqual(inventory.check("495765-0000", 999)["status"], "insufficient")

    def test_unknown_part_is_not_zero_stock(self):
        """An absence in a synthetic snapshot says nothing about real stock."""
        got = inventory.check("000000-0000", 1)
        self.assertEqual(got["status"], "unknown_part")

    def test_invalid_quantity_is_explicit(self):
        self.assertEqual(inventory.check("495765-0000", "x")["status"],
                         "invalid_quantity")


class TestP01Draft(_Base):
    def test_p01_creates_one_draft_with_evidence(self):
        out = self.run_case()
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        rid = out["request"]["request_id"]
        conn = self.conn()
        try:
            back = request.read_back(conn, rid)
        finally:
            conn.close()
        self.assertTrue(back["found"])
        self.assertEqual(len(back["lines"]), 1)
        line = back["lines"][0]
        self.assertEqual(line["part_number"], "495765-0000")
        self.assertEqual(line["bom_position"], "100")
        self.assertEqual(line["bom_quantity"], 4.0)
        self.assertEqual(line["request_quantity"], 1.0)
        self.assertEqual(line["pdf_page"], 481)
        self.assertTrue(line["evidence_id"].startswith("EVV:"))
        self.assertTrue(line["occurrence_id"].startswith("OCCV:"))
        self.assertEqual(line["document_id"], config.W3_DOCUMENT_ID)
        self.assertTrue(line["pdf_sha256"])

    def test_quantities_and_units_keep_their_own_sources(self):
        out = self.run_case()
        conn = self.conn()
        try:
            line = request.read_back(conn, out["request"]["request_id"])["lines"][0]
        finally:
            conn.close()
        self.assertEqual(line["bom_quantity_source"], "bom_row")
        self.assertEqual(line["request_quantity_source"], "engineer_confirmed")
        self.assertNotEqual(line["bom_quantity"], line["request_quantity"])

    def test_audit_row_exists_for_the_draft(self):
        out = self.run_case()
        conn = self.conn()
        try:
            rows = audit.events(conn, request_id=out["request"]["request_id"])
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_kind"], "request_drafted")
        self.assertEqual(rows[0]["actor_principal"], OPTS["principal_id"])
        self.assertEqual(rows[0]["payload"]["quantity"], 1)

    def test_same_operation_id_returns_the_same_request(self):
        """Idempotency is scoped to ONE case: a different case using the same key
        is a conflict, not a pointer to somebody else's request."""
        first = self.run_case(operation_id="OP-1")
        second = graph.build_graph(None, self.store).invoke(
            dict(OPTS, thread_id=self.thread,
                 requested_text="495765-0000 Pos 100", request_quantity=1,
                 operation_id="OP-1"))
        self.assertEqual(first["request"]["request_id"],
                         second["request"]["request_id"])
        conn = self.conn()
        try:
            rows = request.requests_for_case(conn, first["case_id"])
        finally:
            conn.close()
        self.assertEqual(len(rows), 1, "an operation must yield exactly one draft")


class TestF01ZeroDraft(_Base):
    def _drafts(self):
        conn = sqlite3.connect(self.store)
        try:
            row = conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                               " AND name='part_request'").fetchone()
            if row is None:
                return 0
            return conn.execute("SELECT COUNT(*) FROM part_request").fetchone()[0]
        finally:
            conn.close()

    def test_conflicting_configuration_creates_no_draft(self):
        out = self.run_case(text="2562330-0100 标牌模糊 口述配置 630451-0300")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIsNone(out.get("request"))
        self.assertEqual(self._drafts(), 0)

    def test_ambiguous_position_creates_no_draft(self):
        out = self.run_case(text="359241-0228")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIsNone(out.get("request"))
        self.assertEqual(self._drafts(), 0)

    def test_no_confirmation_creates_no_draft(self):
        out = graph.build_graph(None, self.store).invoke(
            dict(OPTS, thread_id=self.thread, requested_text="495765-0000 Pos 100",
                 confirmed_by=None, request_quantity=None))
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertEqual(self._drafts(), 0)

    def test_technician_cannot_confirm(self):
        out = self.run_case(confirmed_by="tech:demo")
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertIn("confirmation_must_be_the_acting_principal",
                      [r.get("code") for r in (out.get("reasons") or [])])
        self.assertEqual(self._drafts(), 0)

    def test_f01_recovers_after_the_position_is_supplied(self):
        blocked = self.run_case(text="359241-0228")
        self.assertNotEqual(blocked["status"], "REQUEST_DRAFTED")
        recovered = self.run_case(text="359241-0228", selected_position="A022.1")
        self.assertEqual(recovered["status"], "REQUEST_DRAFTED")
        conn = self.conn()
        try:
            line = request.read_back(
                conn, recovered["request"]["request_id"])["lines"][0]
        finally:
            conn.close()
        self.assertEqual(line["bom_position"], "A022.1")
        self.assertEqual(line["pdf_page"], 469)


class TestRequestStoreRules(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "s.sqlite")
        # Both schemas are needed: the case tables AND the request tables.
        self.conn = case.open_store(self.path)
        request.ensure(self.conn)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def _seed(self, status="REVIEW_PENDING", verdict="passed"):
        cid = case.create_case(self.conn, thread_id="T1", owner_principal="tech:demo")
        case.add_observation(self.conn, cid, "tech:demo", "x", expected_revision=1)
        case.update_revision(self.conn, cid, 1, status=status,
                             check={"verdict": verdict})
        return case.get_case(self.conn, cid), case.observations(self.conn, cid)[0]

    def _line(self, **over):
        base = {"part_number": "495765-0000", "assembly_number": "1349775-0101",
                "bom_position": "100", "bom_quantity": 4.0, "request_quantity": 1,
                "unit": "件", "occurrence_id": "OCCV:x", "evidence_id": "EVV:y",
                "pdf_page": 481, "pdf_sha256": "abc"}
        base.update(over)
        return base

    def test_refuses_when_check_did_not_pass(self):
        row, rev = self._seed(verdict="needs_evidence")
        with self.assertRaises(request.DraftRefused):
            request.create_draft(self.conn, row, rev, self._line(), "tech:demo",
                                 "eng:demo")

    def test_refuses_when_case_is_blocked(self):
        row, rev = self._seed(status="HUMAN_REVIEW", verdict="passed")
        with self.assertRaises(request.DraftRefused):
            request.create_draft(self.conn, row, rev, self._line(), "tech:demo",
                                 "eng:demo")

    def test_refuses_without_evidence(self):
        row, rev = self._seed()
        with self.assertRaises(request.DraftRefused):
            request.create_draft(self.conn, row, rev, self._line(evidence_id=None),
                                 "tech:demo", "eng:demo")

    def test_inventory_blocked_means_no_draft(self):
        """A failed inventory check must not leave a draft behind."""
        out = graph.build_graph(None, str(Path(self.folder) / "inv.sqlite")).invoke(
            dict(OPTS, thread_id="T-INV", requested_text="495765-0000 Pos 100",
                 request_quantity=9990))
        self.assertNotEqual(out["status"], "REQUEST_DRAFTED")
        self.assertEqual((out.get("inventory") or {}).get("status"), "insufficient")


class TestTraceChain(_Base):
    def test_one_chain_joins_text_candidate_verdict_actor_quantity_id_audit(self):
        out = self.run_case()
        conn = self.conn()
        try:
            chain = request.trace_chain(conn, out["case_id"])
        finally:
            conn.close()
        self.assertTrue(chain["found"])
        self.assertEqual(chain["observations"][0]["text"], "495765-0000 Pos 100")
        self.assertEqual(chain["observations"][0]["check"], "passed")
        self.assertEqual(len(chain["requests"]), 1)
        line = chain["requests"][0]["lines"][0]
        self.assertEqual(line["part_number"], "495765-0000")
        self.assertEqual(line["request_quantity"], 1.0)
        self.assertEqual(chain["requests"][0]["request"]["requested_by"],
                         OPTS["principal_id"])
        self.assertEqual(chain["requests"][0]["request"]["confirmed_by"],
                         OPTS["confirmed_by"])
        self.assertTrue(chain["audit"])
        self.assertEqual(chain["audit"][0]["event_kind"], "request_drafted")


if __name__ == "__main__":
    unittest.main()