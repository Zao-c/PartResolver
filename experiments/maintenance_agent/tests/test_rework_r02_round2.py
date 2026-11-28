# -*- coding: utf-8 -*-
"""Rework round 2 tests: the six P1 items from ACCEPTANCE.md, one class each."""
from __future__ import annotations

import contextlib
import json
import sys
import unittest
from io import StringIO
from pathlib import Path
from tempfile import gettempdir
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom, cli, evidence, replay, retrieve, selfcheck, sources


def _cli(command):
    with contextlib.redirect_stdout(StringIO()) as captured:
        code = cli.main([command])
    return code, json.loads(captured.getvalue())


def _deny(*ids):
    registry = sources.load_registry()
    for item in registry["entries"]:
        if item["source_id"] in ids:
            item["permissions"]["read_local"] = "denied"
    sources.ActiveRegistry.set(registry)
    return registry


class TestR01ASourcesEverywhere(unittest.TestCase):
    def tearDown(self):
        sources.ActiveRegistry.clear()

    def test_selfcheck_does_not_hash_a_denied_pdf(self):
        """ACCEPTANCE: doctor still hashed the denied PDF."""
        _deny("DERIVED:W3-VERSIONS", "DOC:TP-A1-SPC-85603-0106:issue-B")
        with patch.object(sources, "sha256_file", return_value="probe") as hashed:
            selfcheck.check_assets()
            touched = [str(c.args[0]) for c in hashed.call_args_list]
        self.assertEqual(touched, [])

    def test_selfcheck_reports_fail_while_denied(self):
        _deny("DERIVED:W3-VERSIONS")
        self.assertEqual(selfcheck.check_readonly_open()["status"], selfcheck.FAIL)

    def test_knowledge_entry_denied_individually(self):
        """ACCEPTANCE: denying one entry still returned it via the shared file."""
        _deny("SYN:KNOWLEDGE:SIGN@1")
        with self.assertRaises(sources.SourceNotAuthorized):
            sources.knowledge_for(sources.ActiveRegistry.get(), "SYN-FK-SIGN@1")
        # the other entry must still work: denial is per-entry, not blanket
        self.assertEqual(
            sources.knowledge_for(sources.ActiveRegistry.get(), "SYN-FK-WASHER@1")["knowledge_id"],
            "SYN-FK-WASHER@1")

    def test_allowed_paths_still_work(self):
        self.assertEqual(len(evidence.version_rows()), 2)


class TestR01BExportRoot(unittest.TestCase):
    def test_caller_cannot_move_the_root(self):
        """ACCEPTANCE: --out-root redirected the writable root."""
        from run import resolve_output, OutputRefused
        with self.assertRaises(OutputRefused):
            resolve_output("x.json", root=gettempdir())

    def test_default_root_is_accepted(self):
        from run import resolve_output, DEFAULT_OUTPUT_ROOT
        got = resolve_output("x.json")
        self.assertEqual(got.parent, DEFAULT_OUTPUT_ROOT.resolve())

    def test_escape_is_refused(self):
        from run import resolve_output, OutputRefused
        with self.assertRaises(OutputRefused):
            resolve_output("../../evil.json")


class TestR01CDrawingVerification(unittest.TestCase):
    def test_stub_drawing_page_fails_case(self):
        """ACCEPTANCE: replacing the locator with page 1 still passed case."""
        with patch.object(evidence, "locate_drawing_page",
                          return_value={"found": True, "drawing_pdf_page": 1}):
            code, payload = _cli("case")
        self.assertFalse(payload["all_checks_passed"])

    def test_stub_drawing_page_fails_anchors(self):
        with patch.object(evidence, "locate_drawing_page",
                          return_value={"found": True, "drawing_pdf_page": 1}):
            _, payload = _cli("anchors")
        self.assertEqual([r["drawing_page_verified"] for r in payload["anchors"]], [False, False])

    def test_real_pages_are_verified(self):
        got = evidence.locate_drawing_page("1349775-0101", "issue-B")
        self.assertEqual(got["verification"], "verified")
        self.assertEqual(got["pdf_sha256"], got["expected_pdf_sha256"])

    def test_missing_expected_sha_is_not_verified(self):
        """ACCEPTANCE: a missing expected SHA still reported "verified".

        Asserting only found=False is too weak: dropping the explicit
        "no expectation" branch still yields found=False (via the != comparison),
        so the mutation survives. The REASON must name the missing expectation.
        """
        with patch.object(evidence, "version_sha", return_value=None):
            got = evidence.locate_drawing_page("1349775-0101", "issue-B")
        self.assertFalse(got["found"])
        self.assertEqual(got["verification"], "pending")
        self.assertIsNone(got["drawing_pdf_page"])
        self.assertIn("expected sha256", got["reason"])
        self.assertIsNone(got["expected_pdf_sha256"])


class TestR02AConstraintConsistency(unittest.TestCase):
    def test_unfamiliar_prefix_configuration_is_refused(self):
        """ACCEPTANCE: 888888-9999 was treated as a part number and answered."""
        got = retrieve.search("495765-0000 适用于配置 888888-9999 吗", "issue-B")
        self.assertEqual(got["status"], "unknown_configuration")
        self.assertEqual(got["candidates"], [])

    def test_unsupported_size_is_pending(self):
        """ACCEPTANCE: M12x30 was silently dropped and answered."""
        got = retrieve.search("495765-0000 Pos 100 M12x30", "issue-B")
        self.assertEqual(got["status"], "size_not_verifiable")
        self.assertEqual(got["candidates"], [])

    def test_known_part_without_size_still_answers(self):
        got = retrieve.search("495765-0000 Pos 100", "issue-B")
        self.assertEqual(got["status"], "answer")

    def test_bom_branch_does_not_bypass_position_check(self):
        got = retrieve.search("630407-0100 的 BOM 清单 Pos 999", "issue-B")
        # the BOM enumeration is by assembly; a Pos claim must still be checked
        self.assertIn(got["status"], ("position_not_found", "answer_assembly_bom"))


class TestR02BWindowIndependence(unittest.TestCase):
    QUERIES = ("螺母", "垫圈", "螺栓", "进料机构垫圈缺损")

    def test_every_query_keeps_its_verdict_across_windows(self):
        """ACCEPTANCE: limit=1 answered what limit=5 called several."""
        for query in self.QUERIES:
            statuses = {retrieve.search(query, "issue-B", limit=n)["status"]
                        for n in (1, 3, 5)}
            reasons = {retrieve.search(query, "issue-B", limit=n)["verdict_reason"]
                       for n in (1, 3, 5)}
            self.assertEqual(len(statuses), 1, (query, statuses))
            self.assertEqual(len(reasons), 1, (query, reasons))

    def test_verdict_records_the_pool_it_was_decided_on(self):
        got = retrieve.search("螺母", "issue-B", limit=1)
        verdict = next(s for s in got["trace"] if s["step"] == "verdict")
        self.assertEqual(verdict["decided_on_pool"], got["candidate_pool_size"])
        self.assertGreater(verdict["decided_on_pool"], 1)


class TestR02CEvidenceAndReplay(unittest.TestCase):
    def test_missing_evidence_is_not_an_answer(self):
        """ACCEPTANCE: a candidate with no EVV and no page still said answer."""
        # Round 4 moved candidate construction into partresolver.bom.records, so
        # the mock has to sit at THAT boundary: the pool says one candidate, but
        # the record lookup returns nothing citable.
        row = bom.records_by_part("495765-0000", "issue-B", "630451-0200")[0]
        candidate = dict(row, score=8)
        engine = retrieve.w6()
        with patch.object(engine, "retrieve",
                          return_value={"candidates": [candidate], "decision": "answer"}), \
             patch.object(bom, "record_by_occurrence", return_value=None):
            got = retrieve.search("垫圈", "issue-B")
        self.assertEqual(got["status"], "evidence_missing")
        self.assertEqual(got["candidates"], [])

    def test_replay_rejects_unknown_configuration(self):
        """ACCEPTANCE: replaying with a fake configuration returned ok."""
        got = replay.replay_occurrence("495765-0000", "issue-B", "630451-0999", 481)
        self.assertEqual(got["status"], "unknown_configuration")

    def test_replay_keeps_known_configuration_working(self):
        got = replay.replay_occurrence("495765-0000", "issue-B", "630451-0200", 481)
        self.assertEqual(got["status"], "ok")

    def test_roundtrip_still_holds(self):
        got = retrieve.search("495765-0000 Pos 100", "issue-B", "630451-0200")
        cand = got["candidates"][0]
        back = replay.replay_by_evidence(cand["evidence_id"], "issue-B")
        self.assertEqual(back["status"], "ok")
        self.assertEqual(back["occurrence_id"], cand["occurrence_id"])


if __name__ == "__main__":
    unittest.main()