# -*- coding: utf-8 -*-
"""R01 tests: the read-only evidence path, the authorization gate, the CLI.

Ground truth here is the issue-B PDF itself plus the frozen W3 projection, not a
re-derived expectation. Where a number is asserted it is traceable to a page or
to a frozen hash.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import config, evidence, selfcheck, sources  # noqa: E402

ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"


class TestAuthorizationGate(unittest.TestCase):
    def setUp(self):
        self.registry = sources.load_registry()

    def test_unknown_source_is_denied(self):
        with self.assertRaises(sources.SourceNotAuthorized):
            sources.require(self.registry, "DOC:DOES-NOT-EXIST")

    def test_bracket_authorization_gap_denies_read(self):
        with self.assertRaises(sources.SourceNotAuthorized):
            sources.require(self.registry, "PENDING:BRACKET-AUTHORIZATION", "read_local")

    def test_eval_sets_are_not_indexable(self):
        for sid in ("EVAL:W5-GOLD-36", "EVAL:W6-HELDOUT-14"):
            with self.assertRaises(sources.SourceNotAuthorized):
                sources.require(self.registry, sid, "index")

    def test_industrial_pdf_not_cleared_for_model_processing(self):
        with self.assertRaises(sources.SourceNotAuthorized):
            sources.require(self.registry, "DOC:TP-A1-SPC-85603-0106:issue-B", "model_processing")

    def test_issue_b_hash_matches_registry(self):
        got = sources.check_integrity(self.registry, "DOC:TP-A1-SPC-85603-0106:issue-B")
        self.assertTrue(got["match"], got)
        self.assertEqual(got["actual"], ISSUE_B_SHA)

    def test_synthetic_knowledge_is_flagged(self):
        for row in sources.load_knowledge():
            self.assertTrue(row["synthetic"], row["knowledge_id"])


class TestEvidencePath(unittest.TestCase):
    def test_two_versions_available(self):
        ids = {v["document_version_id"] for v in evidence.version_rows()}
        self.assertEqual(ids, {evidence.V2003, evidence.VISSUEB})

    def test_p01_anchor_page_and_quantity(self):
        data = evidence.part_evidence("495765-0000", "issue-B", "630451-0200")
        self.assertEqual(data["occurrence_count"], 1)
        occ = data["occurrences"][0]
        self.assertEqual(occ["bom_pos"], "100")
        self.assertEqual(occ["quantity"], 4)
        self.assertEqual(occ["pdf_page"], 481)
        ev = data["evidence"][0]
        self.assertEqual(ev["evidence_id"], "EVV:062a85ca63e33785ed8c")
        self.assertEqual(ev["evidence_kind"], "bom_row")
        self.assertEqual(ev["pdf_sha256"], ISSUE_B_SHA)

    def test_document_id_is_resolved(self):
        """The legacy tool returned provenance.document_id=null; the adapter must not."""
        data = evidence.part_evidence("495765-0000", "issue-B")
        self.assertEqual(data["document_id"], "TP-A1-SPC-85603-0106")
        self.assertEqual(data["provenance"]["document_id"], "TP-A1-SPC-85603-0106")

    def test_f01_three_positions_are_ambiguous(self):
        data = evidence.part_evidence("359241-0228", "issue-B", "630451-0200")
        self.assertEqual(data["occurrence_count"], 3)
        self.assertTrue(data["ambiguous_positions"])
        self.assertEqual(sorted(o["bom_pos"] for o in data["occurrences"]),
                         ["A022.1", "A023.1", "A025.1"])
        first = [o for o in data["occurrences"] if o["bom_pos"] == "A022.1"][0]
        self.assertEqual(first["pdf_page"], 469)

    def test_unknown_configuration_yields_nothing(self):
        data = evidence.part_evidence("359241-0228", "issue-B", "630451-0300")
        self.assertEqual(data["occurrence_count"], 0)

    def test_full_bom_is_complete(self):
        bom = evidence.full_bom("1515495-0100", "2003")
        self.assertEqual(bom["row_count"], 45)
        self.assertEqual(bom["returned"], 45)
        self.assertTrue(bom["complete"])
        self.assertFalse(bom["truncated"])

    def test_full_bom_paging_is_explicit(self):
        bom = evidence.full_bom("1515495-0100", "2003", page_size=10)
        self.assertEqual(bom["row_count"], 45)
        self.assertEqual(bom["returned"], 45)
        self.assertEqual(bom["pages"], 5)

    def test_versions_do_not_share_evidence_ids(self):
        b = evidence.part_evidence("495765-0000", "issue-B")
        o = evidence.part_evidence("495765-0000", "2003")
        self.assertTrue({e["evidence_id"] for e in b["evidence"]}.isdisjoint(
            {e["evidence_id"] for e in o["evidence"]}))

    def test_unknown_version_is_rejected(self):
        with self.assertRaises(ValueError):
            evidence.resolve_version("issue-Z")


class TestReadOnlyDiscipline(unittest.TestCase):
    def test_connection_is_immutable(self):
        self.assertIn("mode=ro", config.readonly_uri(config.W3_VERSIONS_DB))
        self.assertIn("immutable=1", config.readonly_uri(config.W3_VERSIONS_DB))

    def test_read_creates_no_side_files(self):
        evidence.part_evidence("495765-0000", "issue-B")
        for suffix in ("-wal", "-shm", "-journal"):
            stray = config.W3_VERSIONS_DB.with_name(config.W3_VERSIONS_DB.name + suffix)
            self.assertFalse(stray.exists(), str(stray))

    def test_write_attempt_through_readonly_uri_fails(self):
        conn = sqlite3.connect(config.readonly_uri(config.W3_VERSIONS_DB), uri=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM bom_occurrence_v")
        finally:
            conn.close()


class TestSelfCheck(unittest.TestCase):
    def test_verdict_when_no_failures(self):
        result = selfcheck.run_all()
        self.assertEqual(result["summary"]["FAIL"], 0, result)
        self.assertEqual(result["verdict"], "READY")

    def test_external_deps_are_unverified_not_pass(self):
        result = selfcheck.run_all()
        by_name = {c["check"]: c for c in result["checks"]}
        if not _importable("langgraph"):
            self.assertEqual(by_name["dep:langgraph"]["status"], selfcheck.UNVERIFIED)
        if not _importable("psycopg"):
            self.assertEqual(by_name["dep:psycopg"]["status"], selfcheck.UNVERIFIED)
        self.assertEqual(by_name["postgres_reachable"]["status"], selfcheck.UNVERIFIED)

    def test_bracket_gap_is_visible(self):
        result = selfcheck.run_all()
        names = {c["check"] for c in result["checks"]}
        self.assertIn("auth:PENDING:BRACKET-AUTHORIZATION", names)


def _importable(name):
    try:
        __import__(name)
        return True
    except Exception:
        return False



class TestDrawingPageIsEvidenceNotArithmetic(unittest.TestCase):
    def test_drawing_page_is_located_for_p01(self):
        got = evidence.locate_drawing_page("1349775-0101", "issue-B")
        self.assertTrue(got["found"], got)
        self.assertEqual(got["drawing_pdf_page"], 480)
        self.assertEqual(got["bom_pdf_page"], 481)
        self.assertNotEqual(got["drawing_pdf_page"], got["bom_pdf_page"])

    def test_drawing_page_is_located_for_f01(self):
        got = evidence.locate_drawing_page("2562330-0100", "issue-B")
        self.assertTrue(got["found"], got)
        self.assertEqual(got["drawing_pdf_page"], 468)
        self.assertEqual(got["bom_pdf_page"], 469)

    def test_missing_assembly_reports_not_found(self):
        got = evidence.locate_drawing_page("0000000-0000", "issue-B")
        self.assertFalse(got["found"])

    def test_locator_rejects_a_bogus_reference(self):
        """A reference that no sheet prints must yield found=False, not a guess."""
        original = evidence.bom_page_metadata

        def fake(assembly, version=None, db_path=None):
            rows = original(assembly, version, db_path)
            if rows:
                rows[0]["drawing_reference"] = "NO-SUCH-DRAWING-1_1_ZZ"
            return rows

        evidence.bom_page_metadata = fake
        try:
            got = evidence.locate_drawing_page("1349775-0101", "issue-B")
        finally:
            evidence.bom_page_metadata = original
        self.assertFalse(got["found"], got)
        self.assertIsNone(got["drawing_pdf_page"])


class TestBracketRefusal(unittest.TestCase):
    def test_bracket_is_blocked_with_zero_candidates(self):
        out = evidence.bracket_case()
        self.assertEqual(out["status"], "BLOCKED")
        self.assertEqual(out["served_candidates"], 0)
        self.assertTrue(out["required_evidence"])


class TestCli(unittest.TestCase):
    def _run(self, *args):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run([sys.executable, "-B", "-m", "maintenance_agent", *args],
                             cwd=str(APP.parent), capture_output=True, text=True,
                             encoding="utf-8", env=env)
        return proc

    def test_doctor_exits_zero(self):
        proc = self._run("doctor", "--strict")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["summary"]["FAIL"], 0)

    def test_case_all_checks_pass(self):
        proc = self._run("case")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["all_checks_passed"], payload["checks"])

    def test_negative_all_pass(self):
        proc = self._run("negative")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["passed"], payload["total"])

    def test_bracket_cli(self):
        proc = self._run("bracket")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()