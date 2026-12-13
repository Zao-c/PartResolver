# -*- coding: utf-8 -*-
"""R03 rework tests: the four P1s from the R03 acceptance report."""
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

from partresolver import case, evidence, policy  # noqa: E402
from runtime import graph, provider  # noqa: E402

BASE = dict(principal_id="tech:demo", requested_text="495765-0000 Pos 100",
            requested_configuration="630451-0200", requested_version="issue-B",
            budget_left=6)


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.store = Path(tempfile.gettempdir()) / ("r3rw_%s_%s.sqlite"
                                                    % (os.getpid(), id(self)))
        if self.store.exists():
            self.store.unlink()
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        if self.store.exists():
            self.store.unlink()

    def run_graph(self, **overrides):
        payload = dict(BASE, thread_id=self.thread)
        payload.update(overrides)
        return graph.build_graph(None, str(self.store)).invoke(payload)

    def conn(self):
        return case.open_store(self.store)


class TestR03ACaseIdentity(_StoreCase):
    """R03-A: a resumed case keeps its identity and its observations."""

    def test_resume_inherits_case_id_and_version(self):
        first = dict(BASE, case_id="CASE-AUDIT-R03", requested_version="2003",
                     thread_id=self.thread)
        created = graph.build_graph(None, str(self.store)).invoke(first)
        self.assertEqual(created["case_id"], "CASE-AUDIT-R03")
        self.assertEqual(created["requested_version"], "2003")

        # Second call omits case id, configuration and version entirely.
        second = graph.build_graph(None, str(self.store)).invoke(
            {"thread_id": self.thread, "principal_id": "tech:demo",
             "requested_text": "supplement observation", "budget_left": 6})
        self.assertEqual(second["case_id"], "CASE-AUDIT-R03",
                         "case id must come from the store, not a default")
        self.assertEqual(second["requested_version"], "2003",
                         "version must be inherited from the store")
        self.assertEqual(second["applied_revision"], 2)

    def test_store_holds_both_revisions_with_their_own_text(self):
        first = dict(BASE, case_id="CASE-AUDIT-R03", thread_id=self.thread)
        graph.build_graph(None, str(self.store)).invoke(first)
        graph.build_graph(None, str(self.store)).invoke(
            {"thread_id": self.thread, "principal_id": "tech:demo",
             "requested_text": "second observation", "budget_left": 6})
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
            rows = case.observations(conn, row["case_id"])
        finally:
            conn.close()
        self.assertEqual([r["revision"] for r in rows], [1, 2])
        self.assertEqual([r["text_raw"] for r in rows],
                         ["495765-0000 Pos 100", "second observation"])
        self.assertEqual(rows[0]["reporter_principal"], "tech:demo")

    def test_current_revision_carries_its_own_check_and_trace(self):
        graph.build_graph(None, str(self.store)).invoke(dict(BASE, thread_id=self.thread))
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
            rows = case.observations(conn, row["case_id"])
        finally:
            conn.close()
        self.assertEqual((rows[0]["check"] or {}).get("verdict"), "passed")
        self.assertTrue(rows[0]["tool_calls"], "the tool trace must be readable")

    def test_unknown_case_id_for_thread_is_refused(self):
        graph.build_graph(None, str(self.store)).invoke(dict(BASE, thread_id=self.thread))
        out = graph.build_graph(None, str(self.store)).invoke(
            dict(BASE, thread_id=self.thread, case_id="CASE-SOMEONE-ELSE"))
        self.assertEqual(out["status"], "HUMAN_REVIEW")
        self.assertIn("case_thread_mismatch", [r.get("code") for r in out["reasons"]])

    def test_unknown_principal_is_refused_before_writing(self):
        out = graph.build_graph(None, str(self.store)).invoke(
            dict(BASE, thread_id=self.thread, principal_id="nobody:x"))
        self.assertEqual(out["status"], "HUMAN_REVIEW")
        conn = self.conn()
        try:
            self.assertIsNone(case.case_by_thread(conn, self.thread),
                              "a refused principal must not create a case")
        finally:
            conn.close()

    def test_stale_revision_does_not_advance_the_case(self):
        first = graph.build_graph(None, str(self.store)).invoke(
            dict(BASE, thread_id=self.thread))
        applied = first["applied_revision"]
        out = graph.build_graph(None, str(self.store)).invoke(
            dict(BASE, thread_id=self.thread, incoming_revision=max(1, applied - 1)))
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertEqual(out["applied_revision"], applied)
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
            self.assertEqual(row["case_revision"], applied, "store must not advance")
        finally:
            conn.close()

    def test_concurrent_revision_is_rejected_not_silently_dropped(self):
        conn = self.conn()
        try:
            cid = case.create_case(conn, thread_id="T-RACE")
            case.add_observation(conn, cid, "tech:demo", "first", expected_revision=1)
            with self.assertRaises(case.RevisionConflict):
                case.add_observation(conn, cid, "tech:demo", "loser", expected_revision=1)
            rows = case.observations(conn, cid)
        finally:
            conn.close()
        self.assertEqual([r["text_raw"] for r in rows], ["first"])


class TestR03BValidCandidateRequired(_StoreCase):
    """R03-B: engineering pass requires a real, citable candidate."""

    def test_position_not_found_is_not_a_pass(self):
        out = self.run_graph(requested_text="495765-0000 Pos 999")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(out.get("check"))
        self.assertEqual(out.get("candidate_refs"), [])

    def test_clarify_is_not_a_pass(self):
        out = self.run_graph(requested_text="359241-0228")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(out.get("check"))

    def test_missing_evidence_is_not_a_pass(self):
        original = graph.TOOLS["get_evidence"]

        def blank(**kwargs):
            got = original(**kwargs)
            return dict(got, evidence_id=None)

        graph.TOOLS["get_evidence"] = blank
        try:
            out = self.run_graph()
        finally:
            graph.TOOLS["get_evidence"] = original
        self.assertNotEqual(out.get("status"), "REVIEW_PENDING")
        # The lookup returns an EVV that no longer matches the candidate, so the
        # identity check fires before the verdict is even computed. Either a
        # needs_evidence verdict or an identity refusal is acceptable; what is
        # NOT acceptable is passing.
        verdict = out.get("check") or {}
        self.assertNotEqual(verdict.get("verdict"), "passed")
        reasons = [r.get("code") for r in (out.get("reasons") or [])]
        self.assertTrue(
            verdict.get("verdict") == "needs_evidence"
            or "evidence_identity_mismatch" in reasons
            or "evidence_missing" in reasons,
            "missing evidence must block, got %r" % (reasons,))

    def test_same_version_written_two_ways_still_passes(self):
        out = self.run_graph(requested_text="please use issue-B: 495765-0000 Pos 100")
        self.assertEqual(out["status"], "REVIEW_PENDING")

    def test_true_version_conflict_still_blocks(self):
        out = self.run_graph(requested_text="495765-0000 比较 2003 和 issue-B 两版")
        self.assertNotEqual(out.get("status"), "REVIEW_PENDING")

    def test_valid_p01_binds_the_same_occurrence_and_evv(self):
        out = self.run_graph()
        self.assertEqual(out["status"], "REVIEW_PENDING")
        ref = out["candidate_refs"][0]
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
            rev = case.observations(conn, row["case_id"])[0]
        finally:
            conn.close()
        self.assertEqual(rev["check"]["verdict"], "passed")
        self.assertTrue(ref["occurrence_id"].startswith("OCCV:"))
        self.assertTrue(ref["evidence_id"].startswith("EVV:"))


class TestR03CPerRevisionState(_StoreCase):
    """R03-C: a failed revision must not display an older verdict."""

    def test_success_then_failure_then_budget_then_retry(self):
        app = graph.build_graph(None, str(self.store))

        ok = app.invoke(dict(BASE, thread_id=self.thread))
        self.assertEqual(ok["status"], "REVIEW_PENDING")

        original = graph.TOOLS["search_candidates"]

        def boom(**kwargs):
            raise RuntimeError("synthetic read error")

        graph.TOOLS["search_candidates"] = boom
        try:
            failed = app.invoke(dict(BASE, thread_id=self.thread))
        finally:
            graph.TOOLS["search_candidates"] = original
        self.assertEqual(failed["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(failed.get("check"), "a failed revision must not keep check=passed")
        self.assertEqual(failed.get("candidate_refs"), [])

        exhausted = app.invoke(dict(BASE, thread_id=self.thread, budget_left=1))
        self.assertEqual(exhausted["status"], "HUMAN_REVIEW")
        self.assertTrue(exhausted.get("budget_exhausted"))
        self.assertIsNone(exhausted.get("check"))

        retry = app.invoke(dict(BASE, thread_id=self.thread, budget_left=6))
        self.assertEqual(retry["status"], "REVIEW_PENDING")
        self.assertFalse(retry.get("budget_exhausted"),
                         "a recovered budget must clear the flag")
        self.assertEqual((retry.get("check") or {}).get("verdict"), "passed")

    def test_evidence_read_failure_is_a_tool_failure_not_an_escape(self):
        original = graph.TOOLS["get_evidence"]

        def boom(**kwargs):
            raise RuntimeError("synthetic evidence read error")

        graph.TOOLS["get_evidence"] = boom
        try:
            out = graph.build_graph(None, str(self.store)).invoke(
                dict(BASE, thread_id=self.thread))
        finally:
            graph.TOOLS["get_evidence"] = original
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("tool_error", [r.get("code") for r in out["reasons"]])

    def test_history_remains_readable_per_revision(self):
        app = graph.build_graph(None, str(self.store))
        app.invoke(dict(BASE, thread_id=self.thread))
        original = graph.TOOLS["search_candidates"]

        def boom(**kwargs):
            raise RuntimeError("synthetic read error")

        graph.TOOLS["search_candidates"] = boom
        try:
            app.invoke(dict(BASE, thread_id=self.thread))
        finally:
            graph.TOOLS["search_candidates"] = original
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
            rows = case.observations(conn, row["case_id"])
        finally:
            conn.close()
        self.assertEqual((rows[0]["check"] or {}).get("verdict"), "passed")
        self.assertIsNone(rows[1]["check"], "the failed revision carries no verdict")


class TestR03DProviderInFlow(_StoreCase):
    """R03-D: the normal flow actually validates provider suggestions."""

    def test_provider_is_called_by_the_graph(self):
        calls = {"n": 0}
        real = provider.suggest

        def spy(*args, **kwargs):
            calls["n"] += 1
            return real(*args, **kwargs)

        provider.suggest = spy
        try:
            graph.build_graph(None, str(self.store)).invoke(
                dict(BASE, thread_id=self.thread))
        finally:
            provider.suggest = real
        self.assertEqual(calls["n"], 1, "the flow must validate a suggestion")

    def test_invalid_intent_is_rejected_without_side_effects(self):
        real = provider.scripted
        provider.scripted = lambda text: dict(real(text), intent="delete_everything")
        tool_calls = {"n": 0}
        original = graph.TOOLS["search_candidates"]

        def counting(**kwargs):
            tool_calls["n"] += 1
            return original(**kwargs)

        graph.TOOLS["search_candidates"] = counting
        try:
            out = graph.build_graph(None, str(self.store)).invoke(
                dict(BASE, thread_id=self.thread))
        finally:
            graph.TOOLS["search_candidates"] = original
            provider.scripted = real
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("provider_schema_invalid", [r.get("code") for r in out["reasons"]])
        self.assertEqual(tool_calls["n"], 0, "an invalid suggestion must not run tools")

    def test_unknown_field_is_rejected(self):
        real = provider.scripted
        provider.scripted = lambda text: dict(real(text), surprise=1)
        try:
            out = graph.build_graph(None, str(self.store)).invoke(
                dict(BASE, thread_id=self.thread))
        finally:
            provider.scripted = real
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("provider_schema_invalid", [r.get("code") for r in out["reasons"]])

    def test_approval_state_is_read_from_the_service(self):
        out = graph.build_graph(None, str(self.store)).invoke(
            dict(BASE, thread_id=self.thread))
        approval = out.get("approval") or {}
        self.assertFalse(approval.get("approved"))
        self.assertEqual(approval.get("source"), "service_store")


class TestR03ACLIRefusesUnknownThread(unittest.TestCase):
    """R03-A: a missing thread must fail loudly and touch nothing."""

    def test_resume_of_unknown_thread_creates_no_tables(self):
        with tempfile.TemporaryDirectory() as folder:
            ckpt = Path(folder) / "ck.sqlite"
            store = Path(folder) / "store.sqlite"
            env = dict(os.environ, PYTHONIOENCODING="utf-8",
                       PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(APP.parent))
            proc = subprocess.run(
                [sys.executable, "-B", "experiments/maintenance_agent/run.py",
                 "case-flow", "--store", str(store), "--checkpoint", str(ckpt),
                 "--thread", "NOPE", "--resume", "--text", "x"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(APP.parents[1]), env=env)
            self.assertNotEqual(proc.returncode, 0, "a missing thread must not exit 0")
            self.assertFalse(store.exists(), "no business store may be created")


if __name__ == "__main__":
    unittest.main()