# -*- coding: utf-8 -*-
"""R03 tests: case/observation, engineering checks, graph, checkpoints, scenarios."""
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

from partresolver import bom, case, evidence, policy, retrieve  # noqa: E402
from runtime import graph, provider  # noqa: E402
from runtime import checkpoint as ckpt  # noqa: E402

OPTS = dict(requested_configuration="630451-0200", requested_version="issue-B",
            principal_id="tech:demo", budget_left=6)
NORMAL_TEXT = "495765-0000 Pos 100"


def _store():
    path = Path(tempfile.gettempdir()) / ("r03_test_%s.sqlite" % os.getpid())
    if path.exists():
        path.unlink()
    return case.open_store(path), path


class TestCaseStore(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _store()

    def tearDown(self):
        self.conn.close()
        if self.path.exists():
            self.path.unlink()

    def test_observations_are_append_only_revisions(self):
        cid = case.create_case(self.conn, requested_configuration="630451-0200",
                               owner_principal="tech:demo")
        a = case.add_observation(self.conn, cid, "tech:demo", "first")
        b = case.add_observation(self.conn, cid, "tech:demo", "second")
        self.assertEqual((a["revision"], b["revision"]), (1, 2))
        rows = case.observations(self.conn, cid)
        self.assertEqual([r["text_raw"] for r in rows], ["first", "second"])
        self.assertEqual(case.get_case(self.conn, cid)["case_revision"], 2)

    def test_status_must_be_a_declared_state(self):
        cid = case.create_case(self.conn)
        with self.assertRaises(ValueError):
            case.set_status(self.conn, cid, "DONE")

    def test_trace_is_append_only(self):
        cid = case.create_case(self.conn)
        case.record_trace(self.conn, cid, "gather", tool="search_candidates", ok=True,
                          payload={"n": 1})
        case.record_trace(self.conn, cid, "check", tool=None, ok=True,
                          payload={"verdict": "passed"})
        rows = case.trace(self.conn, cid)
        self.assertEqual([r["step"] for r in rows], ["gather", "check"])


class TestPrincipalIsServerSide(unittest.TestCase):
    def test_unknown_principal_has_no_permissions(self):
        got = policy.resolve_principal("nobody:at:all")
        self.assertFalse(got["known"])
        self.assertEqual(got["permissions"], [])

    def test_role_is_not_taken_from_input(self):
        """A caller that claims to be an engineer is still resolved by id."""
        with self.assertRaises(policy.NotAuthorised):
            policy.require("tech:demo", "check:approve")

    def test_engineer_may_approve(self):
        self.assertEqual(policy.require("eng:demo", "check:approve")["known"], True)


class TestEngineeringRules(unittest.TestCase):
    def _records(self, text=NORMAL_TEXT, configuration="630451-0200"):
        result = retrieve.search(text, "issue-B", configuration)
        recs = []
        for c in result["candidates"]:
            record = bom.record_by_occurrence(c.get("occurrence_id"), "issue-B")
            if record:
                recs.append(record)
        return result, recs

    def test_valid_case_passes(self):
        result, recs = self._records()
        verdict = policy.engineering_check(recs, result["constraints"], "issue-B")
        self.assertEqual(verdict["verdict"], "passed")
        self.assertEqual(verdict["blocks"], [])

    def test_unknown_configuration_blocks(self):
        result = retrieve.search("495765-0000", "issue-B", "888888-9999")
        verdict = policy.engineering_check([], result["constraints"], "issue-B")
        self.assertEqual(verdict["verdict"], "blocked")
        self.assertEqual(verdict["blocks"][0]["code"], "configuration_not_in_version")

    def test_size_claim_blocks(self):
        result = retrieve.search("495765-0000 Pos 100 M12x30", "issue-B", "630451-0200")
        verdict = policy.engineering_check([], result["constraints"], "issue-B")
        self.assertEqual(verdict["verdict"], "blocked")
        self.assertEqual(verdict["blocks"][0]["code"], "size_not_verifiable")

    def test_version_conflict_blocks(self):
        two = retrieve.search("495765-0000 比较 2003 和 issue-B 两版")
        verdict = policy.engineering_check([], two["constraints"], "issue-B")
        self.assertEqual(verdict["verdict"], "blocked")

    def test_evidence_missing_is_needs_evidence_not_blocked(self):
        result, recs = self._records()
        stripped = [dict(r, evidence_id=None) for r in recs]
        verdict = policy.engineering_check(stripped, result["constraints"], "issue-B")
        self.assertEqual(verdict["verdict"], "needs_evidence")
        self.assertEqual(verdict["blocks"][0]["code"], "evidence_missing")

    def test_state_mapping_is_single_sourced(self):
        self.assertEqual(policy.state_for_verdict("passed"), "REVIEW_PENDING")
        self.assertEqual(policy.state_for_verdict("needs_evidence"), "NEEDS_EVIDENCE")
        self.assertEqual(policy.state_for_verdict("blocked"), "HUMAN_REVIEW")


class TestGraphScenarios(unittest.TestCase):
    """Each test gets its own Case store and thread.

    Sharing one default store made cases accumulate, so a second test hit a
    revision conflict and came back HUMAN_REVIEW.
    """

    def setUp(self):
        self.store = Path(tempfile.gettempdir()) / ("r03_scen_%s_%s.sqlite"
                                                    % (os.getpid(), id(self)))
        if self.store.exists():
            self.store.unlink()
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        if self.store.exists():
            self.store.unlink()

    def _run(self, **overrides):
        payload = {"thread_id": self.thread, "requested_text": NORMAL_TEXT}
        payload.update(OPTS)
        payload.update(overrides)
        return graph.build_graph(None, str(self.store)).invoke(payload)

    def test_normal_case_reaches_review_pending(self):
        out = self._run()
        self.assertEqual(out["status"], "REVIEW_PENDING")
        self.assertEqual((out.get("check") or {}).get("verdict"), "passed")
        self.assertEqual([t["step"] for t in out["trace"]], ["intake", "gather", "check"])

    def test_insufficient_evidence_creates_a_pending_state(self):
        """A retrieval-level refusal stops BEFORE any verdict is produced."""
        out = self._run(requested_configuration="888888-9999")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(out.get("check"), "a refused retrieval must not yield a verdict")
        self.assertIn("configuration_not_present_in_version",
                      [r.get("code") for r in out["reasons"]])

    def test_out_of_order_observation_is_flagged(self):
        """The case must already exist with an applied revision before a stale
        revision can be detected -- otherwise it is simply a new case."""
        first = self._run()
        self.assertEqual(first["status"], "REVIEW_PENDING")
        applied = first["applied_revision"]
        out = self._run(applied_revision=applied, incoming_revision=max(1, applied - 1))
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertEqual(out["out_of_order"],
                         [{"incoming": max(1, applied - 1), "applied": applied}])
        self.assertEqual(out["applied_revision"], applied,
                         "stale input must not advance the case")

    def test_tool_failure_does_not_complete_the_case(self):
        original = graph.TOOLS["search_candidates"]

        def boom(**kwargs):
            raise RuntimeError("simulated outage")

        graph.TOOLS["search_candidates"] = boom
        try:
            out = self._run()
        finally:
            graph.TOOLS["search_candidates"] = original
        self.assertTrue(out.get("tool_failed"))
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("tool_error", [r.get("code") for r in out["reasons"]])
        self.assertIsNone(out.get("check"), "a failed tool must not produce a verdict")

    def test_budget_exhaustion_stops_with_a_reason(self):
        # intake consumes one unit, leaving zero for gather.
        out = self._run(budget_left=1)
        self.assertEqual(out["status"], "HUMAN_REVIEW")
        self.assertTrue(out.get("budget_exhausted"))
        self.assertIn("budget_exhausted", [r.get("code") for r in out["reasons"]])

    def test_unknown_principal_is_refused(self):
        out = self._run(principal_id="nobody:x")
        self.assertEqual(out["status"], "HUMAN_REVIEW")
        self.assertIn("not_authorised", [r.get("code") for r in out["reasons"]])

    def test_read_only_whitelist_refuses_unknown_tools(self):
        with self.assertRaises(graph.ToolNotAllowed):
            graph.call_tool("delete_part", {"budget_left": 3}, occurrence_id="x")


class TestCheckpointAcrossProcesses(unittest.TestCase):
    """The acceptance criterion: a NEW PROCESS resumes the same case."""

    def test_resume_and_append_a_revision_in_a_second_process(self):
        path = Path(tempfile.gettempdir()) / ("r03_ckpt_%s.sqlite" % os.getpid())
        if path.exists():
            path.unlink()
        store = Path(tempfile.gettempdir()) / ("r03_cpstore_%s.sqlite" % os.getpid())
        if store.exists():
            store.unlink()
        writer = (
            "import sys; sys.path.insert(0, %r)\n"
            "from runtime import graph, checkpoint\n"
            "cfg={'configurable':{'thread_id':'T1'}}\n"
            "with checkpoint.make_saver(%r) as saver:\n"
            "    app=graph.build_graph(saver, %r)\n"
            "    out=app.invoke({'thread_id':'T1','principal_id':'tech:demo',"
            "'requested_text':'495765-0000 Pos 100','requested_configuration':'630451-0200',"
            "'requested_version':'issue-B','budget_left':6}, cfg)\n"
            "    print(out['status'], out.get('applied_revision'))\n"
        ) % (str(APP), str(path), str(store))
        reader = (
            "import sys; sys.path.insert(0, %r)\n"
            "from runtime import graph, checkpoint\n"
            "cfg={'configurable':{'thread_id':'T1'}}\n"
            "with checkpoint.make_saver(%r) as saver:\n"
            "    app=graph.build_graph(saver, %r)\n"
            "    st=app.get_state(cfg).values\n"
            "    print('recovered', st.get('status'), st.get('applied_revision'))\n"
            "    out=app.invoke({'thread_id':'T1','principal_id':'tech:demo',"
            "'requested_text':'supplement','budget_left':6}, cfg)\n"
            "    print('after', out['status'], out.get('applied_revision'))\n"
        ) % (str(APP), str(path), str(store))

        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(APP.parent))
        first = subprocess.run([sys.executable, "-B", "-c", writer], capture_output=True,
                               text=True, encoding="utf-8", cwd=str(APP), env=env)
        second = subprocess.run([sys.executable, "-B", "-c", reader], capture_output=True,
                                text=True, encoding="utf-8", cwd=str(APP), env=env)
        try:
            self.assertIn("REVIEW_PENDING 1", first.stdout)
            self.assertIn("recovered REVIEW_PENDING 1", second.stdout)
            # The supplement carries no part number, so the second revision is
            # correctly NOT an answer. Revision 1 remains readable.
            self.assertIn("after NEEDS_EVIDENCE 2", second.stdout)
        finally:
            for p in (path, store):
                if p.exists():
                    p.unlink()


class TestScriptedProvider(unittest.TestCase):
    def test_valid_suggestion_passes_schema(self):
        got = provider.suggest("495765-0000 Pos 100")
        self.assertTrue(got["ok"])
        self.assertEqual(got["suggestion"]["intent"], "lookup_part")

    def test_unknown_field_is_rejected(self):
        with self.assertRaises(provider.SchemaError):
            provider.validate({"intent": "clarify", "claims": {}, "surprise": 1})

    def test_bad_intent_is_rejected(self):
        with self.assertRaises(provider.SchemaError):
            provider.validate({"intent": "delete_everything", "claims": {}})

    def test_bom_intent_is_not_demoted(self):
        got = provider.suggest("1349775-0101 的 BOM 清单")
        self.assertEqual(got["suggestion"]["intent"], "list_bom")

    def test_claims_do_not_override_server_authority(self):
        """A high-confidence suggestion still needs the server to allow it."""
        suggestion = provider.scripted("配置 888888-9999")
        merged = provider.apply_claims({}, suggestion, "tech:demo")
        self.assertEqual(merged.get("argument_configuration"), "888888-9999")
        with self.assertRaises(policy.NotAuthorised):
            policy.require("tech:demo", "case:bind_configuration")


class TestCheckpointAvailability(unittest.TestCase):
    def test_backend_status_is_reported_honestly(self):
        got = ckpt.available()
        self.assertTrue(got["langgraph"])
        self.assertTrue(got["sqlite_saver"])
        self.assertFalse(got["postgres_saver"],
                         "no PostgreSQL on this host; the report must say so")


if __name__ == "__main__":
    unittest.main()