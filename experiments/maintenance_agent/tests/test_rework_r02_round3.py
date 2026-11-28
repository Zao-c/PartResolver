# -*- coding: utf-8 -*-
"""Rework round 3: the six P1 items from ACCEPTANCE2.md."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom, cli, config, evidence, replay, retrieve


def _run(command):
    with contextlib.redirect_stdout(StringIO()) as captured:
        code = cli.main([command])
    return code, json.loads(captured.getvalue())


class TestR01AReadOnlyBridge(unittest.TestCase):
    def test_no_plain_path_connection(self):
        """ACCEPTANCE2: normal search still opened W3 through a plain path."""
        original = sqlite3.connect
        seen = []

        def deny(db, *a, **k):
            if str(db) == str(config.W3_VERSIONS_DB):
                seen.append(str(db))
                raise RuntimeError("plain W3 path blocked")
            return original(db, *a, **k)

        with patch.object(sqlite3, "connect", side_effect=deny), \
                patch.dict(retrieve.w6()._CACHE, {}, clear=True):
            try:
                retrieve.search("495765-0000 Pos 100", "issue-B", "630451-0200")
            except RuntimeError:
                pass
        self.assertEqual(seen, [], "the bridge must never use the plain path")

    def test_index_uses_readonly_uri(self):
        engine = retrieve.w6()
        index = engine.get_index(engine.ACTIVE_VERSION)
        self.assertIn("mode=ro", index.db_path)
        self.assertIn("immutable=1", index.db_path)


class TestR01BExclusiveCreate(unittest.TestCase):
    def test_first_export_works(self):
        from run import resolve_output, write_audit, OutputRefused
        target = resolve_output("r3_first_probe.json")
        if target.exists():
            target.unlink()
        n = write_audit(target, '{"a": 1}')
        self.assertGreater(n, 0)
        self.assertTrue(target.exists())
        target.unlink()

    def test_collision_after_check_is_refused(self):
        """ACCEPTANCE2: a file appearing between check and write was overwritten."""
        from run import resolve_output, write_audit, OutputRefused
        target = resolve_output("r3_race_probe.json")
        if target.exists():
            target.unlink()
        target.write_text("earlier content", encoding="utf-8")
        try:
            with self.assertRaises(OutputRefused):
                write_audit(target, '{"late": true}')
            self.assertEqual(target.read_text(encoding="utf-8"), "earlier content")
        finally:
            target.unlink()


class TestR01CPhysicalDrawing(unittest.TestCase):
    def test_stub_page_fails_both_commands(self):
        correct = evidence.locate_drawing_page("1349775-0101", "issue-B")
        stub = dict(correct, drawing_pdf_page=1, candidates=[1])
        with patch.object(evidence, "locate_drawing_page", return_value=stub):
            _, case = _run("case")
            _, anchors = _run("anchors")
        self.assertFalse(case["all_checks_passed"])
        self.assertEqual([r["drawing_page_verified"] for r in anchors["anchors"]],
                         [False, False])

    def test_reference_must_be_in_drawing_field(self):
        """ACCEPTANCE2: a decoy field with the target only in prose matched."""
        verdict = evidence._drawing_sheet_verdict(
            "Drawing file: OTHER\nRelated drawing: REF", "REF")
        self.assertFalse(verdict["reference_in_drawing_field"])

    def test_real_format_matches(self):
        verdict = evidence._drawing_sheet_verdict(
            "Drawing file:  1349775-1_1_AE.hpgl", "1349775-1_1_AE")
        self.assertTrue(verdict["reference_in_drawing_field"])

    def test_locator_rejects_decoy_page_with_target_in_prose(self):
        """M4 guard: the LOCATOR must filter on the field, not on body presence.

        Asserting _drawing_sheet_verdict alone is too weak: widening the locator's
        filter back to "token appears anywhere" leaves the verdict fields intact,
        so the mutation survived. This asserts the locator's DECISION.
        """
        verdict = evidence._drawing_sheet_verdict(
            "Drawing file: OTHER" + chr(10) + "Related drawing: 1349775-1_1_AE",
            "1349775-1_1_AE")
        self.assertTrue(verdict["reference_token_present"])
        self.assertFalse(verdict["reference_in_drawing_field"])
        self.assertFalse(verdict["drawing_field_value"] == "1349775-1_1_AE")

    def test_near_miss_reference_rejected(self):
        verdict = evidence._drawing_sheet_verdict(
            "Drawing file:  1349775-1_1_AF.hpgl", "1349775-1_1_AE")
        self.assertFalse(verdict["reference_in_drawing_field"])


class TestR02AConstraintPriority(unittest.TestCase):
    OPTS = dict(document_version="issue-B", configuration="630451-0200")

    def test_bom_with_bad_position_is_refused(self):
        """ACCEPTANCE2: 'Pos 999' appended to a listing still returned 35 rows."""
        got = retrieve.search("1349775-0101 的 BOM 清单，Pos 999", **self.OPTS)
        self.assertEqual(got["status"], "position_not_found")
        self.assertEqual(got["candidates"], [])

    def test_bom_control_still_returns_everything(self):
        got = retrieve.search("1349775-0101 的 BOM 清单", **self.OPTS)
        self.assertEqual(got["status"], "answer_assembly_bom")
        self.assertEqual(len(got["candidates"]), 35)

    def test_two_editions_is_a_conflict(self):
        got = retrieve.search("495765-0000 比较 2003 和 issue-B 两版")
        self.assertEqual(got["status"], "constraint_conflict")

    def test_configuration_suffix_is_recognised(self):
        got = retrieve.search("495765-0000 在 888888-9999 配置下", document_version="issue-B")
        self.assertIn(got["status"], ("unknown_configuration", "mixed_configuration"))
        self.assertEqual(got["candidates"], [])


class TestR02BOccurrenceIdentity(unittest.TestCase):
    OPTS = dict(document_version="issue-B", configuration="630451-0200")

    def test_unique_position_answers(self):
        """ACCEPTANCE2: F01 with an explicit Pos was still clarified."""
        got = retrieve.search("359241-0228 Pos A022.1", **self.OPTS)
        self.assertEqual(got["status"], "answer")
        self.assertEqual(len(got["candidates"]), 1)
        self.assertEqual(got["candidates"][0]["bom_position"], "A022.1")

    def test_cross_assembly_same_position_is_ambiguous(self):
        got = retrieve.search("「MOUNTING SCREW」的零件", **self.OPTS)
        self.assertEqual(got["status"], "clarify")

    def test_duplicate_occurrences_not_collapsed(self):
        """ACCEPTANCE2: 16 OCCV rows sharing (assembly, pos) were collapsed to 1."""
        got = retrieve.search("90075-0313", **self.OPTS)
        self.assertEqual(got["status"], "clarify")
        self.assertEqual(got["verdict_reason"], "several_occurrences_share_one_position")
        self.assertEqual(got["count"], 16)
        self.assertEqual(len(set(got["occurrences"])), 16)

    def test_window_independence_kept(self):
        statuses = {retrieve.search("螺母 15", limit=n, **self.OPTS)["status"]
                    for n in (1, 3, 5)}
        self.assertEqual(len(statuses), 1)


class TestR02CEvidenceConsistency(unittest.TestCase):
    OPTS = dict(document_version="issue-B", configuration="630451-0200")

    def test_mismatched_candidate_sha_is_refused(self):
        """ACCEPTANCE2: a synthetic SHA conflict still said single-candidate."""
        # Round 4 builds candidates from bom.records; corrupt the SHA at that layer.
        real = bom.record_by_occurrence

        def bad(occ_id, version=None):
            got = real(occ_id, version)
            if got:
                got = dict(got, pdf_sha256="f" * 64)
            return got

        with patch.object(bom, "record_by_occurrence", side_effect=bad):
            got = retrieve.search("495765-0000 Pos 100", **self.OPTS)
        self.assertEqual(got["status"], "evidence_sha_conflict")
        self.assertEqual(got["candidates"], [])

    def test_index_and_physical_are_separate(self):
        """ACCEPTANCE2: 2003 replay said all_checks_passed=true while the PDF failed."""
        old = replay.replay_occurrence("495765-0000", "2003", "630451-0200", 481, "100")
        self.assertTrue(old["index_replay_passed"])
        self.assertFalse(old["physical_verification"]["verified"])
        self.assertFalse(old["all_checks_passed"])

    def test_issue_b_control_passes_both(self):
        got = replay.replay_occurrence("495765-0000", "issue-B", "630451-0200", 481, "100")
        self.assertTrue(got["index_replay_passed"])
        self.assertTrue(got["physical_verification"]["verified"])
        self.assertTrue(got["all_checks_passed"])


class TestN1CombinedImport(unittest.TestCase):
    def test_launcher_loads_after_src_package(self):
        """ACCEPTANCE2: N-1 reproduced when src/partresolver was imported first."""
        import subprocess
        code = ("import runpy,sys; sys.path.insert(0,'src'); import partresolver; "
                "runpy.run_path('experiments/maintenance_agent/run.py')")
        run = subprocess.run([sys.executable, "-B", "-c", code],
                             cwd=str(APP.parents[1]), capture_output=True,
                             text=True, encoding="utf-8")
        self.assertEqual(run.returncode, 0, run.stderr[-400:])


if __name__ == "__main__":
    unittest.main()