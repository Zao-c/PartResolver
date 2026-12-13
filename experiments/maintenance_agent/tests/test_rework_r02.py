# -*- coding: utf-8 -*-
"""R02 rework tests: one class per P1 defect, before/after judged by behaviour."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import evidence, relations, replay, retrieve, sources


class TestR02AConstraints(unittest.TestCase):
    def test_unknown_structured_configuration_has_zero_candidates(self):
        """R02-A: the structured argument used to be ignored by the BOM shortcut."""
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0999")
        self.assertEqual(got["status"], "unknown_configuration")
        self.assertEqual(got["candidates"], [])

    def test_unknown_configuration_in_explicit_bom_has_zero_rows(self):
        """R02-A: an explicit BOM request with an unknown config answered 35 rows."""
        got = retrieve.search("630451-0999 配置 1349775-0101 的完整 BOM", "issue-B")
        self.assertEqual(got["status"], "unknown_configuration")
        self.assertEqual(got["candidates"], [])

    def test_version_named_in_text_is_honoured(self):
        """R02-A: 'use issue-B' used to be answered from the 2003 edition."""
        got = retrieve.search("请用 issue-B 查 1514907-0000 的数量")
        self.assertEqual(got["document_version_id"], evidence.VISSUEB)

    def test_position_claim_absent_is_pending_not_answered(self):
        """R02-A: 'Pos 999' used to return a confident Pos 100 answer."""
        got = retrieve.search("495765-0000 在 630451-0200 配置 Pos 999", "issue-B")
        self.assertEqual(got["status"], "position_not_found")
        self.assertEqual(got["candidates"], [])
        self.assertIn("pool_positions", got)

    def test_position_claim_present_is_answered(self):
        got = retrieve.search("495765-0000 在 630451-0200 配置 Pos 100", "issue-B")
        self.assertEqual(got["status"], "answer")
        self.assertEqual(got["candidates"][0]["bom_position"], "100")

    def test_configuration_scope_is_applied_to_the_query(self):
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0200")
        recall = next(s for s in got["trace"] if s["step"] == "recall")
        self.assertEqual(recall["applied_configuration"], "630451-0200")


class TestR02BSeparationBeforeWindow(unittest.TestCase):
    def test_limit_does_not_change_the_verdict(self):
        """R02-B: limit=5 clarified while limit=1 answered the same query."""
        five = retrieve.search("进料机构垫圈缺损", "issue-B", limit=5)
        one = retrieve.search("进料机构垫圈缺损", "issue-B", limit=1)
        self.assertEqual(five["status"], one["status"])
        self.assertEqual(five["verdict_reason"], one["verdict_reason"])

    def test_separation_is_judged_on_the_full_pool(self):
        got = retrieve.search("进料机构垫圈缺损", "issue-B", limit=1)
        step = next(s for s in got["trace"] if s["step"] == "score_separation")
        self.assertEqual(step["evaluated_on"], "full_pool")
        self.assertGreater(step["ties_at_top"], 1)

    def test_window_step_is_explicit(self):
        got = retrieve.search("495765-0000 在 630451-0200 配置 Pos 100", "issue-B", limit=1)
        steps = {s["step"] for s in got["trace"]}
        self.assertIn("window", steps)

    def test_identity_carries_position_and_occurrence(self):
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0200")
        ident = got["candidates"][0]["identity"]
        for key in ("document_version_id", "configuration_id",
                    "assembly_number", "bom_position", "occurrence_id"):
            self.assertIn(key, ident)


class TestR02CIdentityDiscipline(unittest.TestCase):
    def test_candidate_carries_evv_not_occurrence_as_evidence(self):
        """R02-C: evidence_id used to hold the OCCV id and could not be replayed."""
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0200")
        cand = got["candidates"][0]
        self.assertTrue(cand["evidence_id"].startswith("EVV:"))
        self.assertTrue(cand["occurrence_id"].startswith("OCCV:"))
        self.assertNotEqual(cand["evidence_id"], cand["occurrence_id"])

    def test_candidate_evidence_replays(self):
        """The round trip that would have caught R02-C immediately."""
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0200")
        cand = got["candidates"][0]
        replay_out = replay.replay_by_evidence(cand["evidence_id"], "issue-B")
        self.assertEqual(replay_out["status"], "ok")
        self.assertEqual(replay_out["part_number"], "495765-0000")
        self.assertEqual(replay_out["pdf_page"], 481)

    def test_occurrence_id_is_reported_as_wrong_kind(self):
        out = replay.replay_by_evidence("OCCV:14a9a04489879fe06e0d", "issue-B")
        self.assertEqual(out["status"], "wrong_id_kind")

    def test_replay_refuses_to_pick_among_three_positions(self):
        got = replay.replay_occurrence("359241-0228", "issue-B")
        self.assertEqual(got["status"], "ambiguous")
        self.assertEqual(got["occurrences"], 3)

    def test_replay_selects_by_position(self):
        a = replay.replay_occurrence("359241-0228", "issue-B", bom_position="A022.1")
        b = replay.replay_occurrence("359241-0228", "issue-B", bom_position="A023.1")
        self.assertEqual(a["status"], "ok")
        self.assertEqual(b["status"], "ok")
        self.assertEqual(a["pdf_page"], 469)
        self.assertEqual(b["pdf_page"], 471)

    def test_replay_page_selects_the_counterexample_position(self):
        got = replay.replay_occurrence("359241-0228", "issue-B", pdf_page=471)
        # two positions share page 471, so a page alone is still ambiguous
        self.assertEqual(got["status"], "ambiguous")
        self.assertEqual({p["bom_position"] for p in got["positions"]},
                         {"A023.1", "A025.1"})

    def test_replay_nonexistent_position_does_not_fall_back(self):
        got = replay.replay_occurrence("359241-0228", "issue-B", bom_position="A999.9")
        self.assertEqual(got["status"], "not_found")
        self.assertIn("available_positions", got)


class TestR02DPureAssembly(unittest.TestCase):
    def test_pure_assembly_bom_enumerates(self):
        """R02-D: this used to require the token to ALSO be a part number."""
        got = retrieve.search("630407-0100 的 BOM 清单", "issue-B")
        self.assertEqual(got["status"], "answer_assembly_bom")
        self.assertEqual(got["assembly_bom"]["row_count"], 56)
        self.assertTrue(got["assembly_bom"]["complete"])

    def test_pure_assembly_without_bom_intent_asks_for_intent(self):
        got = retrieve.search("630407-0100 的零件有哪些", "issue-B")
        self.assertEqual(got["status"], "assembly_needs_bom_intent")
        self.assertNotEqual(got["verdict_reason"], "no_candidate_in_version")

    def test_dual_role_assembly_bom_still_works(self):
        got = retrieve.search("1349775-0101 的 BOM 清单", "issue-B")
        self.assertEqual(got["status"], "answer_assembly_bom")
        self.assertEqual(got["assembly_bom"]["row_count"], 35)

    def test_dual_role_without_bom_intent_still_ambiguous(self):
        got = retrieve.search("1349775-0101 装配里的垫圈，Pos 100", "issue-B")
        self.assertEqual(got["status"], "ambiguous_identifier")


class TestR01ADenialBlocksEveryRead(unittest.TestCase):
    def _deny(self, *ids):
        reg = sources.load_registry()
        for item in reg["entries"]:
            if item["source_id"] in ids:
                item["permissions"]["read_local"] = "denied"
        sources.ActiveRegistry.set(reg)

    def tearDown(self):
        sources.ActiveRegistry.clear()

    def test_denied_db_blocks_all_read_paths(self):
        self._deny("DERIVED:W3-VERSIONS", "DOC:TP-A1-SPC-85603-0106:issue-B")
        for fn in (lambda: evidence.version_rows(),
                   lambda: evidence.part_evidence("495765-0000", "issue-B"),
                   lambda: relations.configurations("issue-B"),
                   lambda: replay.replay_occurrence("495765-0000", "issue-B"),
                   lambda: retrieve.search("495765-0000", "issue-B")):
            with self.assertRaises(sources.SourceNotAuthorized):
                fn()

    def test_denied_source_causes_zero_file_opens(self):
        """The gate must run BEFORE the handle exists, not after."""
        calls = {"n": 0}
        from partresolver import config as cfg
        original = cfg.readonly_uri

        def counting(path):
            calls["n"] += 1
            return original(path)

        cfg.readonly_uri = counting
        try:
            self._deny("DERIVED:W3-VERSIONS")
            with self.assertRaises(sources.SourceNotAuthorized):
                evidence.version_rows()
            self.assertEqual(calls["n"], 0)
        finally:
            cfg.readonly_uri = original

    def test_denied_fixture_blocks_inventory(self):
        self._deny("SYN:INVENTORY:SNAPSHOT-01")
        with self.assertRaises(sources.SourceNotAuthorized):
            sources.load_inventory()

    def test_allowed_source_still_reads(self):
        self.assertEqual(len(evidence.version_rows()), 2)


if __name__ == "__main__":
    unittest.main()
