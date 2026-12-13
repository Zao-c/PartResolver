# -*- coding: utf-8 -*-
"""Round 4: one BOM row -> one candidate + evidence; one contract for all entries."""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom, cli, config, evidence, replay, retrieve

OPTS = dict(document_version="issue-B", configuration="630451-0200")
DESC = "BLANK RIVET 3,2X6"


class TestSingleRecordSource(unittest.TestCase):
    def test_blank_rivet_pos_340_quantity_binding(self):
        """ACCEPTANCE3 real case: candidate said 16 while its EVV replayed 50."""
        got = retrieve.search(DESC + " Pos 340", **OPTS)
        self.assertEqual(got["status"], "answer")
        cand = got["candidates"][0]
        self.assertEqual(cand["bom_position"], "340")
        self.assertEqual(cand["quantity"], 50.0)
        back = replay.replay_by_evidence(cand["evidence_id"], "issue-B")
        self.assertEqual(back["quantity"], cand["quantity"])
        self.assertEqual(back["occurrence_id"], cand["occurrence_id"])
        self.assertEqual(back["bom_position"], cand["bom_position"])

    def test_sibling_positions_have_their_own_quantities(self):
        rows = bom.records_by_description(DESC, "issue-B")
        by_pos = {r["bom_position"]: r["quantity"] for r in rows}
        self.assertEqual(by_pos["300"], 16.0)
        self.assertEqual(by_pos["340"], 50.0)
        self.assertEqual(len({v for v in by_pos.values()}), 3)

    def test_bom_row_and_search_candidate_agree(self):
        full = evidence.full_bom("1349775-0101", "issue-B")
        got = retrieve.search("1349775-0101 的 BOM 清单", **OPTS)
        bom_pos = {l["bom_position"]: l["quantity"] for l in full["lines"]}
        cand_pos = {c["bom_position"]: c["quantity"] for c in got["candidates"]}
        self.assertEqual(bom_pos, cand_pos)

    def test_every_record_carries_full_evidence_identity(self):
        for rec in bom.records_by_description(DESC, "issue-B"):
            self.assertTrue(rec["document_id"])
            self.assertTrue(rec["pdf_sha256"])
            self.assertTrue(rec["occurrence_id"].startswith("OCCV:"))
            self.assertTrue(rec["evidence_id"].startswith("EVV:"))
            self.assertTrue(rec["evidence_completeness"]["complete"])


class TestSharedContractAcrossEntries(unittest.TestCase):
    def test_bom_candidates_have_document_and_sha(self):
        got = retrieve.search("1349775-0101 的 BOM 清单", **OPTS)
        for c in got["candidates"][:5]:
            self.assertTrue(c["document_id"])
            self.assertTrue(c["pdf_sha256"])
            self.assertTrue(c["evidence_completeness"]["complete"])
            self.assertTrue(c["version_binding"]["bound"])

    def test_size_claim_blocks_both_entries(self):
        direct = retrieve.search("495765-0000 Pos 100 M12x30", **OPTS)
        via_bom = retrieve.search("1349775-0101 的 BOM 清单 M12x30", **OPTS)
        self.assertEqual(direct["status"], "size_not_verifiable")
        self.assertEqual(via_bom["status"], "size_not_verifiable")

    def test_sha_conflict_detected_from_any_evidence_source(self):
        real = evidence.part_evidence

        def bad(*a, **k):
            got = real(*a, **k)
            for row in got["evidence"]:
                row["pdf_sha256"] = "f" * 64
            got["sha_mismatches"].append("x")
            return got

        with patch.object(evidence, "part_evidence", side_effect=bad):
            got = retrieve.search("495765-0000 Pos 100", **OPTS)
        self.assertEqual(got["status"], "evidence_sha_conflict")

    def test_evv_replay_reports_the_same_contract(self):
        got = retrieve.search("495765-0000 Pos 100", **OPTS)
        cand = got["candidates"][0]
        back = replay.replay_by_evidence(cand["evidence_id"], "issue-B")
        self.assertTrue(back["evidence_completeness"]["complete"])
        self.assertTrue(back["version_binding"]["bound"])
        self.assertIn("index_replay_passed", back)
        self.assertIn("physical_verification", back)


class TestColdStartAndPublish(unittest.TestCase):
    def test_negative_does_not_use_a_plain_connection(self):
        """ACCEPTANCE3: a cold negative run opened W3 through a plain path."""
        original = sqlite3.connect
        seen = []

        def deny(db, *a, **k):
            if str(db) == str(config.W3_VERSIONS_DB):
                seen.append(str(db))
                raise RuntimeError("plain path blocked")
            return original(db, *a, **k)

        with patch.object(sqlite3, "connect", side_effect=deny):
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.main(["negative"])
            except RuntimeError:
                pass
        self.assertEqual(seen, [])

    def test_published_drawing_flag_matches_summary(self):
        """ACCEPTANCE3: summary failed while evidence.drawing_verified said true."""
        correct = evidence.locate_drawing_page("1349775-0101", "issue-B")
        stub = dict(correct, drawing_pdf_page=1, candidates=[1])
        with patch.object(evidence, "locate_drawing_page", return_value=stub):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                cli.main(["case"])
        payload = json.loads(buffer.getvalue())
        self.assertFalse(payload["all_checks_passed"])
        self.assertFalse(payload["evidence"]["drawing_verified"])

    def test_anchors_page_probe_requires_sha(self):
        with patch.object(evidence, "version_sha", return_value="0" * 64):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                cli.main(["anchors"])
        payload = json.loads(buffer.getvalue())
        self.assertEqual([p.get("verified") for p in payload["pdf_page_probe"]],
                         [False, False, False])


if __name__ == "__main__":
    unittest.main()

