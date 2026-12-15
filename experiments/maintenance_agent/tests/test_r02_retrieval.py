# -*- coding: utf-8 -*-
"""R02 tests: relation graph, retrieval trace, order independence, replay.

Ground truth is the frozen W3 projection plus the issue-B PDF. Every asserted
number can be traced to a row or a page; nothing here re-derives an expectation
in a way that would pass regardless of the implementation.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import config, evidence, relations, replay, retrieve  # noqa: E402


class TestRelationGraph(unittest.TestCase):
    def test_only_one_configuration_exists(self):
        # A measured fact, not an assumption: it limits what R02 can claim.
        self.assertEqual(relations.configurations("issue-B"), ["630451-0200"])
        self.assertEqual(relations.configurations("2003"), ["630451-0200"])

    def test_known_configuration_has_rows(self):
        got = relations.version_for_configuration("630451-0200", "issue-B")
        self.assertTrue(got["known"])
        self.assertEqual(got["present_in"]["DV:34102060932f22cc3714"], 5835)

    def test_unknown_configuration_is_not_known(self):
        got = relations.version_for_configuration("630451-0999", "issue-B")
        self.assertFalse(got["known"])
        self.assertEqual(got["present_in"], {})

    def test_assembly_number_can_also_be_a_part_number(self):
        """The collision that made W6 answer an assembly question with a part row."""
        got = relations.resolve_identifier("1349775-0101", "issue-B")
        self.assertEqual(got["kinds"], ["assembly", "part_number"])
        self.assertTrue(got["ambiguous"])
        self.assertEqual(got["assembly_rows"], 35)
        self.assertEqual(got["part_rows"], 1)

    def test_plain_part_number_is_not_ambiguous(self):
        got = relations.resolve_identifier("495765-0000", "issue-B")
        self.assertEqual(got["kinds"], ["part_number"])
        self.assertFalse(got["ambiguous"])

    def test_binding_conflict_is_reported(self):
        inst = relations.equipment_instance("A1-DEMO-0200", "630451-0200")
        inst["bindings"].append({"configuration_id": "630451-0300",
                                 "from": "2026-01-01T00:00:00+00:00", "to": None})
        got = relations.binding_at(inst, "2026-06-01T00:00:00+00:00")
        self.assertEqual(got["status"], "conflict")

    def test_binding_absent_before_start(self):
        inst = relations.equipment_instance("A1-DEMO-0200", "630451-0200",
                                            bound_from="2026-01-01T00:00:00+00:00")
        got = relations.binding_at(inst, "2025-06-01T00:00:00+00:00")
        self.assertEqual(got["status"], "no_binding")


class TestRetrievalDiscipline(unittest.TestCase):
    def test_ambiguous_identifier_is_clarified_not_guessed(self):
        r = retrieve.search("1349775-0101 装配里的垫圈缺损，Pos 100", "issue-B")
        self.assertEqual(r["status"], "ambiguous_identifier")
        self.assertEqual(r["candidates"], [])
        self.assertEqual(r["clarification"]["policy"], "ambiguous_role_never_guessed")

    def test_flat_scores_are_not_presented_as_ranking(self):
        """38 parts scoring 3.394 must not be dressed up as a ranked answer."""
        r = retrieve.search("进料机构垫圈缺损", "issue-B")
        self.assertEqual(r["status"], "clarify")
        self.assertEqual(r["verdict_reason"], "ranking_not_separated")
        step = next(s for s in r["trace"] if s["step"] == "score_separation")
        self.assertFalse(step["separated"])
        self.assertGreater(step["ties_at_top"], 1)

    def test_explicit_bom_intent_wins_over_part_reading(self):
        r = retrieve.search("1349775-0101 的 BOM 清单", "issue-B")
        self.assertEqual(r["status"], "answer_assembly_bom")
        self.assertEqual(r["assembly_bom"]["row_count"], 35)
        self.assertEqual(r["assembly_bom"]["returned"], 35)
        self.assertTrue(r["assembly_bom"]["complete"])
        self.assertFalse(r["assembly_bom"]["truncated"])

    def test_exact_part_single_candidate_with_page(self):
        r = retrieve.search("495765-0000 在 630451-0200 配置里", "issue-B")
        self.assertEqual(r["status"], "answer")
        self.assertEqual(len(r["candidates"]), 1)
        self.assertEqual(r["candidates"][0]["pdf_page"], 481)
        self.assertEqual(r["candidates"][0]["document_id"], config.W3_DOCUMENT_ID)

    def test_multi_position_part_is_not_silently_chosen(self):
        r = retrieve.search("359241-0228 在 630451-0200 配置里", "issue-B")
        self.assertEqual(r["status"], "clarify")
        self.assertEqual(r["verdict_reason"], "part_exists_at_multiple_positions")

    def test_two_clarify_reasons_are_not_conflated(self):
        """One part at 3 positions != 38 parts tied; the remedies differ."""
        multi_pos = retrieve.search("359241-0228 在 630451-0200 配置里", "issue-B")
        tied = retrieve.search("进料机构垫圈缺损", "issue-B")
        self.assertEqual(multi_pos["verdict_reason"], "part_exists_at_multiple_positions")
        self.assertEqual(tied["verdict_reason"], "ranking_not_separated")
        self.assertNotEqual(multi_pos["verdict_reason"], tied["verdict_reason"])
        # R02-B rework: a clarifying answer carries no candidates at all, so the
        # distinction is carried by the reason AND by an explicit payload.
        self.assertEqual(multi_pos["candidates"], [])
        self.assertEqual(tied["candidates"], [])
        positions = {(p[0], p[1]) for p in multi_pos["positions"]}
        self.assertEqual(len(positions), 3)

    def test_unknown_configuration_alone_stops(self):
        r = retrieve.search("359241-0228 在 630451-0999 下用几个？", "issue-B")
        self.assertEqual(r["status"], "unknown_configuration")
        self.assertEqual(r["candidates"], [])

    def test_trace_has_readable_steps(self):
        r = retrieve.search("495765-0000 在 630451-0200 配置里", "issue-B")
        steps = [s["step"] for s in r["trace"]]
        # R02-A rework: the single guard step is now "constraints", decided
        # before any retrieval, and a "window" step makes truncation explicit.
        for required in ("parse", "constraints", "recall",
                         "score_separation", "evidence", "verdict"):
            self.assertIn(required, steps)


class TestOrderIndependence(unittest.TestCase):
    def test_reversing_configurations_keeps_the_verdict(self):
        from partresolver.cli import order_result
        got = order_result("issue-B")
        self.assertTrue(got["checks"]["order_actually_reversed"])
        self.assertTrue(got["checks"]["same_verdict"])
        self.assertTrue(got["checks"]["same_reason"])
        self.assertTrue(got["checks"]["conflict_preserved"])
        self.assertTrue(got["all_checks_passed"])

    def test_order_check_would_fail_if_scope_were_ordered(self):
        """Guard against a trivially-true order test: ensure order really differs."""
        from partresolver.cli import order_result
        got = order_result("issue-B")
        self.assertNotEqual(got["requested_order_a"], got["requested_order_b"])


class TestReplay(unittest.TestCase):
    def test_replay_returns_archived_text_and_checks(self):
        got = replay.replay_occurrence("495765-0000", "issue-B", "630451-0200")
        self.assertEqual(got["status"], "ok")
        self.assertTrue(got["all_checks_passed"])
        self.assertEqual(got["pdf_page"], 481)
        self.assertIn("495765-0000", got["text_raw"])
        self.assertEqual(got["drawing"]["drawing_pdf_page"], 480)

    def test_replay_page_mismatch_is_not_found(self):
        """R02-C rework: a page that does not carry the part is NOT_FOUND.

        The old behaviour selected the first occurrence and then reported
        page_matches_request=false, which looked like "you asked wrong" while
        actually returning a different page.
        """
        got = replay.replay_occurrence("495765-0000", "issue-B", "630451-0200",
                                       pdf_page=999)
        self.assertEqual(got["status"], "not_found")
        self.assertIn("available_pages", got)

    def test_cross_version_evidence_is_rejected(self):
        """A 2003 evidence id must not resolve inside issue-B."""
        got = replay.replay_by_evidence("EVV:34f3d77459610091928e", "issue-B")
        self.assertEqual(got["status"], "not_found")

    def test_missing_part_is_not_found_not_error(self):
        got = replay.replay_occurrence("999999-9999", "issue-B")
        self.assertEqual(got["status"], "not_found")


class TestWrongPartCounterExamples(unittest.TestCase):
    """The two counter-examples R02 explicitly requires."""

    def test_wrong_part_story_assembly_treated_as_part(self):
        """What W6 does: resolve 1349775-0101 as a part, answer pos A051 page 477."""
        r = retrieve.search("1349775-0101 装配里的垫圈缺损，Pos 100", "issue-B")
        self.assertEqual(r["status"], "ambiguous_identifier")
        # the row W6 would have returned is 1349775-0101 @ A051 p477, not the washer
        self.assertNotIn("A051", [c.get("bom_position") for c in r["candidates"]])

    def test_match_counter_example_washer_resolves_with_evidence(self):
        r = retrieve.search("495765-0000 在 630451-0200 配置里", "issue-B")
        cand = r["candidates"][0]
        self.assertEqual(cand["part_number"], "495765-0000")
        self.assertEqual(cand["assembly_number"], "1349775-0101")
        self.assertEqual(cand["bom_position"], "100")
        self.assertEqual(cand["pdf_page"], 481)


class TestCliR02(unittest.TestCase):
    def _run(self, *args):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run([sys.executable, "-B", "-m", "maintenance_agent", *args],
                              cwd=str(APP.parent), capture_output=True, text=True,
                              encoding="utf-8", env=env)

    def test_r02_all_gates(self):
        proc = self._run("r02")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["all_gates_passed"], payload["gates"])

    def test_map_command(self):
        proc = self._run("map")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["configurations"]["issue-B"], ["630451-0200"])

    def test_order_command(self):
        proc = self._run("order")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["all_checks_passed"])


if __name__ == "__main__":
    unittest.main()