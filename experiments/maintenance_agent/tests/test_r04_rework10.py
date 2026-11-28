# -*- coding: utf-8 -*-
"""Regression tests for the tenth round: trace fidelity and thread ambiguity."""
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

from partresolver import case, request as req  # noqa: E402


class _Cli(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.store = str(Path(self.folder) / "s.sqlite")
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8",
                        PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=".;src")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def run_cli(self, *args):
        proc = subprocess.run(
            [sys.executable, "-B", "experiments/maintenance_agent/run.py", *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(APP.parents[1]), env=self.env)
        return proc

    def draft(self, thread, text, position, version="issue-B"):
        proc = self.run_cli("request", "--store", self.store, "--thread", thread,
                            "--principal", "eng:demo",
                            "--confirmed-by", "eng:demo",
                            "--text", text, "--position", position,
                            "--quantity", "1", "--version", version)
        return json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}


class TestTraceCarriesEvidence(_Cli):
    """The public trace must show what the revision actually did."""

    def test_trace_exposes_tools_digest_and_occurrences(self):
        made = self.draft("T-TRACE", "495765-0000 Pos 100", "100")
        self.assertEqual(made["status"], "REQUEST_DRAFTED")
        proc = self.run_cli("trace-request", "--store", self.store,
                            "--case-id", made["case_id"])
        chain = json.loads(proc.stdout)
        obs = chain["observations"][0]

        self.assertEqual(obs["check"], "passed")
        self.assertTrue(obs["evidence_digest"],
                        "the trace must carry the evidence digest")
        self.assertTrue(obs["approved_occurrences"],
                        "the trace must say which occurrences were approved")
        tools = [c["tool"] for c in obs["tool_calls"]]
        self.assertIn("search_candidates", tools)
        self.assertIn("get_evidence", tools)

    def test_tool_calls_record_their_arguments(self):
        made = self.draft("T-ARGS", "495765-0000 Pos 100", "100")
        proc = self.run_cli("trace-request", "--store", self.store,
                            "--case-id", made["case_id"])
        obs = json.loads(proc.stdout)["observations"][0]
        evidence_reads = [c for c in obs["tool_calls"] if c["tool"] == "get_evidence"]
        self.assertTrue(evidence_reads)
        self.assertIn("occurrence_id", evidence_reads[0]["arguments"])

    def test_the_bound_line_matches_the_approved_occurrence(self):
        made = self.draft("T-BIND", "495765-0000 Pos 100", "100")
        proc = self.run_cli("trace-request", "--store", self.store,
                            "--case-id", made["case_id"])
        chain = json.loads(proc.stdout)
        obs_occurrences = set(chain["observations"][0]["approved_occurrences"])
        line = chain["requests"][0]["lines"][0]
        self.assertIn(line["occurrence_id"], obs_occurrences,
                      "the drafted line must be one the check approved")
        self.assertEqual(line["evidence_digest"],
                         chain["observations"][0]["evidence_digest"])


class TestThreadAmbiguityIsReported(_Cli):
    """With several cases and no --thread, the caller must be told to choose."""

    def test_two_cases_then_omitted_thread_is_refused(self):
        self.draft("TA", "495765-0000 Pos 100", "100")
        self.draft("TB", "359241-0228", "A022.1")
        proc = self.run_cli("request", "--store", self.store,
                            "--principal", "eng:demo",
                            "--confirmed-by", "eng:demo",
                            "--position", "100", "--quantity", "1")
        self.assertNotEqual(proc.returncode, 0,
                            "an ambiguous store must not silently pick a case")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["code"], "thread_ambiguous")
        self.assertEqual(len(payload["threads"]), 2)
        self.assertNotIn("Traceback", proc.stderr)

    def test_explicit_thread_still_works(self):
        self.draft("TA", "495765-0000 Pos 100", "100")
        self.draft("TB", "359241-0228", "A022.1")
        out = self.draft("TA", "495765-0000 Pos 100", "100")
        self.assertEqual(out["status"], "REQUEST_DRAFTED")

    def test_single_case_needs_no_thread(self):
        made = self.draft("ONLY", "495765-0000 Pos 100", "100")
        thread = made["case_id"]
        proc = self.run_cli("request", "--store", self.store,
                            "--principal", "eng:demo",
                            "--confirmed-by", "eng:demo",
                            "--position", "100", "--quantity", "1")
        self.assertEqual(proc.returncode, 0,
                         "one case is unambiguous and must proceed")


if __name__ == "__main__":
    unittest.main()