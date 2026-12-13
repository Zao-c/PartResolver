# -*- coding: utf-8 -*-
"""Round 5: both entries decide "answer or not" from the SAME evidence check."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom, evidence, retrieve

OPTS = dict(document_version="issue-B", configuration="630451-0200")
NORMAL = "495765-0000 Pos 100"
LISTING = "1349775-0101 的 BOM 清单"


def _blank_evv(rec):
    return dict(rec, evidence_id=None)


def _blank_page(rec):
    return dict(rec, pdf_page=None)


def _blank_doc(rec):
    return dict(rec, document_id=None)


def _bad_sha(rec):
    return dict(rec, pdf_sha256="f" * 64)


def _no_sha(rec):
    return dict(rec, pdf_sha256=None)


class _Patched:
    """Run a query with the record builder mutated, for one entry at a time."""

    def __init__(self, entry, mutate):
        self.entry = entry
        self.mutate = mutate

    def __enter__(self):
        if self.entry == "search":
            real = bom.record_by_occurrence

            def patched(occ_id, version=None):
                got = real(occ_id, version)
                return self.mutate(got) if got else got

            self._patch = patch.object(bom, "record_by_occurrence", side_effect=patched)
        else:
            real = bom.records_by_assembly

            def patched(asm, version=None):
                return [self.mutate(r) for r in real(asm, version)]

            self._patch = patch.object(bom, "records_by_assembly", side_effect=patched)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False


ENTRIES = (("search", NORMAL), ("assembly_bom", LISTING))


class TestBothEntriesGateOnEvidence(unittest.TestCase):
    def test_missing_evv_blocks_both_entries(self):
        for entry, query in ENTRIES:
            with _Patched(entry, _blank_evv):
                got = retrieve.search(query, **OPTS)
            self.assertEqual(got["status"], "evidence_missing", entry)
            self.assertEqual(got["candidates"], [], entry)

    def test_missing_page_blocks_both_entries(self):
        for entry, query in ENTRIES:
            with _Patched(entry, _blank_page):
                got = retrieve.search(query, **OPTS)
            self.assertEqual(got["status"], "evidence_missing", entry)
            self.assertEqual(got["candidates"], [], entry)

    def test_missing_document_blocks_both_entries(self):
        for entry, query in ENTRIES:
            with _Patched(entry, _blank_doc):
                got = retrieve.search(query, **OPTS)
            self.assertEqual(got["status"], "evidence_missing", entry)
            self.assertEqual(got["candidates"], [], entry)

    def test_sha_conflict_blocks_both_entries(self):
        for entry, query in ENTRIES:
            with _Patched(entry, _bad_sha):
                got = retrieve.search(query, **OPTS)
            self.assertEqual(got["status"], "evidence_sha_conflict", entry)
            self.assertEqual(got["candidates"], [], entry)

    def test_absent_sha_is_not_treated_as_matching(self):
        for entry, query in ENTRIES:
            with _Patched(entry, _no_sha):
                got = retrieve.search(query, **OPTS)
            self.assertIn(got["status"], ("evidence_unbound", "evidence_missing"), entry)
            self.assertEqual(got["candidates"], [], entry)


class TestSameVerdictForSameDefect(unittest.TestCase):
    def test_both_entries_report_the_same_status_code(self):
        statuses = {}
        for entry, query in ENTRIES:
            with _Patched(entry, _blank_evv):
                statuses[entry] = retrieve.search(query, **OPTS)["status"]
        self.assertEqual(statuses["search"], statuses["assembly_bom"])

    def test_both_entries_report_the_same_reason_code(self):
        reasons = {}
        for entry, query in ENTRIES:
            with _Patched(entry, _bad_sha):
                reasons[entry] = retrieve.search(query, **OPTS)["verdict_reason"]
        self.assertEqual(reasons["search"], reasons["assembly_bom"])

    def test_gate_step_is_recorded_in_the_trace(self):
        for entry, query in ENTRIES:
            got = retrieve.search(query, **OPTS)
            steps = [s for s in got["trace"] if s["step"] == "evidence_gate"]
            self.assertEqual(len(steps), 1, entry)
            self.assertTrue(steps[0]["answerable"], entry)
            self.assertEqual(steps[0]["entry"], entry)


class TestLegitimatePositivesStillAnswer(unittest.TestCase):
    def test_normal_lookup_answers(self):
        got = retrieve.search(NORMAL, **OPTS)
        self.assertEqual(got["status"], "answer")
        cand = got["candidates"][0]
        self.assertEqual(cand["quantity"], 4.0)
        self.assertTrue(cand["evidence_id"].startswith("EVV:"))
        self.assertTrue(cand["evidence_completeness"]["complete"])
        self.assertTrue(cand["version_binding"]["bound"])

    def test_bom_listing_answers_with_every_row(self):
        got = retrieve.search(LISTING, **OPTS)
        self.assertEqual(got["status"], "answer_assembly_bom")
        self.assertEqual(len(got["candidates"]), 35)
        for c in got["candidates"]:
            self.assertTrue(c["evidence_id"])
            self.assertTrue(c["pdf_page"])
            self.assertTrue(c["document_id"])
            self.assertTrue(c["evidence_completeness"]["complete"])
            self.assertTrue(c["version_binding"]["bound"])

    def test_bom_listing_with_position_still_answers(self):
        got = retrieve.search(LISTING + "，Pos 100", **OPTS)
        self.assertEqual(got["status"], "answer_assembly_bom")
        self.assertEqual(len(got["candidates"]), 1)
        self.assertEqual(got["candidates"][0]["bom_position"], "100")

    def test_bom_listing_with_bad_position_still_refused(self):
        got = retrieve.search(LISTING + "，Pos 999", **OPTS)
        self.assertEqual(got["status"], "position_not_found")


if __name__ == "__main__":
    unittest.main()

