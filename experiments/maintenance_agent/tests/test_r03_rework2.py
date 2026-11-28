# -*- coding: utf-8 -*-
"""R03 rework round 2: the four P1s from the second acceptance report."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import case  # noqa: E402
from runtime import graph, provider  # noqa: E402

BASE = dict(principal_id="tech:demo", requested_text="495765-0000 Pos 100",
            requested_configuration="630451-0200", requested_version="issue-B",
            budget_left=6)


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.store = Path(self.folder) / "store.sqlite"
        self.ckpt = Path(self.folder) / "ck.sqlite"
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_graph(self, **overrides):
        payload = dict(BASE, thread_id=self.thread)
        payload.update(overrides)
        return graph.build_graph(None, str(self.store)).invoke(payload)

    def conn(self):
        return case.open_store(self.store)

    def cli(self, *args):
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(APP.parent))
        proc = subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py",
             "case-flow", *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=env)
        return proc


def _sha(path):
    p = Path(path)
    if not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


class TestR03ARefusalBeforeIO(_Base):
    def _seed(self):
        proc = self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                        "--thread", self.thread, "--case-id", "CASE-SEED",
                        "--version", "2003", "--text", "495765-0000 Pos 100")
        self.assertEqual(proc.returncode, 0, proc.stderr[-300:])
        return _sha(self.store), _sha(self.ckpt)

    def test_unknown_principal_is_refused_without_side_effects(self):
        store_sha, ckpt_sha = self._seed()
        proc = self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                        "--thread", self.thread, "--resume",
                        "--principal", "nobody:demo", "--text", "x")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("CASE-SEED", proc.stdout,
                         "a refusal must not disclose the old case")
        self.assertEqual(_sha(self.store), store_sha)
        self.assertEqual(_sha(self.ckpt), ckpt_sha)

    def test_wrong_case_id_is_refused(self):
        store_sha, ckpt_sha = self._seed()
        proc = self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                        "--thread", self.thread, "--resume",
                        "--case-id", "CASE-OTHER", "--text", "x")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(_sha(self.store), store_sha)
        self.assertEqual(_sha(self.ckpt), ckpt_sha)

    def test_existing_case_on_unbound_thread_is_refused(self):
        """A new thread cannot append to a case that belongs to another thread."""
        self._seed()
        proc = self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                        "--thread", "T-UNBOUND", "--case-id", "CASE-SEED",
                        "--text", "x")
        self.assertNotEqual(proc.returncode, 0)
        conn = self.conn()
        try:
            rows = case.observations(conn, "CASE-SEED")
        finally:
            conn.close()
        self.assertEqual(len(rows), 1, "the foreign thread must not append")

    def test_resume_without_checkpoint_is_refused(self):
        self._seed()
        proc = self.cli("--store", str(self.store), "--thread", self.thread,
                        "--resume", "--text", "x")
        self.assertNotEqual(proc.returncode, 0)

    def test_unrelated_database_is_refused_and_unchanged(self):
        foreign = Path(self.folder) / "unrelated.sqlite"
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE employee (id INTEGER)")
        conn.commit()
        conn.close()
        before = _sha(foreign)
        proc = self.cli("--store", str(foreign), "--thread", "T9", "--text", "x")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(_sha(foreign), before, "the foreign database must be untouched")

    def test_correct_resume_still_works_after_a_refusal(self):
        self._seed()
        self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                 "--thread", self.thread, "--resume", "--principal", "nobody:demo",
                 "--text", "x")
        proc = self.cli("--store", str(self.store), "--checkpoint", str(self.ckpt),
                        "--thread", self.thread, "--resume", "--text", "supplement")
        self.assertEqual(proc.returncode, 0, proc.stderr[-300:])


class TestR03BValidAnswerAndIdentity(_Base):
    def test_bom_listing_is_an_answer(self):
        """R02 answers a listing with status answer_assembly_bom, not answer."""
        out = self.run_graph(requested_text="1349775-0101 的 BOM 清单")
        self.assertEqual(out["status"], "REVIEW_PENDING")
        self.assertEqual(len(out["candidate_refs"]), 35)

    def test_normal_lookup_still_answers(self):
        out = self.run_graph()
        self.assertEqual(out["status"], "REVIEW_PENDING")

    def test_missing_position_is_not_a_pass(self):
        out = self.run_graph(requested_text="495765-0000 Pos 999")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(out.get("check"))

    def test_ambiguous_label_is_not_a_pass(self):
        out = self.run_graph(requested_text="359241-0228")
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIsNone(out.get("check"))

    def test_identity_mismatch_from_evidence_lookup_is_refused(self):
        original = graph.TOOLS["get_evidence"]

        def swap_evv(**kwargs):
            got = original(**kwargs)
            return dict(got, evidence_id="EVV:00000000000000000000")

        graph.TOOLS["get_evidence"] = swap_evv
        try:
            out = self.run_graph()
        finally:
            graph.TOOLS["get_evidence"] = original
        self.assertNotEqual(out["status"], "REVIEW_PENDING")
        self.assertIn("evidence_identity_mismatch",
                      [r.get("code") for r in (out.get("reasons") or [])])

    def test_identity_mismatch_on_occurrence(self):
        original = graph.TOOLS["get_evidence"]

        def swap_occ(**kwargs):
            got = original(**kwargs)
            return dict(got, occurrence_id="OCCV:00000000000000000000")

        graph.TOOLS["get_evidence"] = swap_occ
        try:
            out = self.run_graph()
        finally:
            graph.TOOLS["get_evidence"] = original
        self.assertIn("evidence_identity_mismatch",
                      [r.get("code") for r in (out.get("reasons") or [])])

    def test_identity_mismatch_on_version(self):
        original = graph.TOOLS["get_evidence"]

        def swap_ver(**kwargs):
            got = original(**kwargs)
            return dict(got, document_version_id="DV:2743b9ae7cd5e41c529c")

        graph.TOOLS["get_evidence"] = swap_ver
        try:
            out = self.run_graph()
        finally:
            graph.TOOLS["get_evidence"] = original
        self.assertIn("evidence_identity_mismatch",
                      [r.get("code") for r in (out.get("reasons") or [])])


class TestR03CPerRevisionState(_Base):
    def test_tool_trace_is_per_revision(self):
        app = graph.build_graph(None, str(self.store))
        app.invoke(dict(BASE, thread_id=self.thread))
        original = graph.TOOLS["search_candidates"]

        def boom(**kwargs):
            raise RuntimeError("synthetic")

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
        rev1 = [t["tool"] for t in rows[0]["tool_calls"]]
        rev2 = [t["tool"] for t in rows[1]["tool_calls"]]
        self.assertIn("get_evidence", rev1)
        self.assertNotIn("get_evidence", rev2,
                         "rev 2 must not inherit rev 1's tool calls")
        self.assertEqual(rev2, ["search_candidates"])

    def test_failed_revision_has_no_candidates(self):
        app = graph.build_graph(None, str(self.store))
        app.invoke(dict(BASE, thread_id=self.thread))
        original = graph.TOOLS["search_candidates"]

        def boom(**kwargs):
            raise RuntimeError("synthetic")

        graph.TOOLS["search_candidates"] = boom
        try:
            out = app.invoke(dict(BASE, thread_id=self.thread))
        finally:
            graph.TOOLS["search_candidates"] = original
        self.assertEqual(out["candidate_refs"], [])
        self.assertIsNone(out.get("check"))

    def test_stale_revision_cannot_rewrite_the_case_summary(self):
        conn = self.conn()
        try:
            cid = case.create_case(conn, thread_id="T-LATE")
            case.add_observation(conn, cid, "tech:demo", "one", expected_revision=1)
            case.add_observation(conn, cid, "tech:demo", "two", expected_revision=2)
            case.update_revision(conn, cid, 2, status="HUMAN_REVIEW")
            case.update_revision(conn, cid, 1, status="REVIEW_PENDING")
            final = case.get_case(conn, cid)["status"]
        finally:
            conn.close()
        self.assertEqual(final, "HUMAN_REVIEW",
                         "a late older revision must not roll the case back")


class TestR03DSchemaAndAuthority(_Base):
    def test_note_must_be_a_string(self):
        with self.assertRaises(provider.SchemaError):
            provider.validate(dict(provider.scripted("495765-0000"), note=42))

    def test_confidence_must_not_be_bool(self):
        with self.assertRaises(provider.SchemaError):
            provider.validate(dict(provider.scripted("495765-0000"), confidence=True))

    def test_confidence_must_not_be_null(self):
        with self.assertRaises(provider.SchemaError):
            provider.validate(dict(provider.scripted("495765-0000"), confidence=None))

    def test_invalid_suggestion_has_no_side_effects(self):
        real = provider.scripted
        provider.scripted = lambda text: dict(real(text), confidence=None)
        calls = {"n": 0}
        original = graph.TOOLS["search_candidates"]

        def counting(**kwargs):
            calls["n"] += 1
            return original(**kwargs)

        graph.TOOLS["search_candidates"] = counting
        try:
            out = self.run_graph()
        finally:
            graph.TOOLS["search_candidates"] = original
            provider.scripted = real
        self.assertEqual(out["status"], "NEEDS_EVIDENCE")
        self.assertIn("provider_schema_invalid", [r.get("code") for r in out["reasons"]])
        self.assertEqual(calls["n"], 0)

    def test_technician_cannot_overwrite_an_existing_binding(self):
        """A trusted rebinding needs the permission; a claim only becomes pending."""
        app = graph.build_graph(None, str(self.store))
        app.invoke(dict(BASE, thread_id=self.thread, principal_id="eng:demo"))
        out = app.invoke(dict(BASE, thread_id=self.thread,
                              requested_version="2003"))
        conn = self.conn()
        try:
            row = case.case_by_thread(conn, self.thread)
        finally:
            conn.close()
        # The AUTHORITATIVE binding must not move; the claim is kept as pending.
        self.assertEqual(row["bound_version"], "issue-B",
                         "a technician must not rewrite the trusted binding")
        self.assertEqual(row.get("pending_version"), "2003",
                         "the claim is recorded for engineering review")
        self.assertIn(out["status"], ("REVIEW_PENDING", "NEEDS_EVIDENCE"),
                      "the claim must not itself decide the case")


if __name__ == "__main__":
    unittest.main()
