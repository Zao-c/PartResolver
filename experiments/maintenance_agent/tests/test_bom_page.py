# -*- coding: utf-8 -*-
"""PR-BOM-PAGE-01: one-page BOM extraction from the original PDF.

The positive case is a MEASURED fact about the authorised issue-B sheet: page
481 prints P01 position 100 as part 495765-0000 with quantity 4. The negative
cases pin the behaviour that matters more: a drawing page, a bad page number
and an unauthorised file all return ZERO rows with an observable reason rather
than borrowing rows from another source.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom_page, config, sources  # noqa: E402

ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
BOM_PAGE = 481
DRAWING_PAGE = 480


class TestPositiveExtraction(unittest.TestCase):
    def setUp(self):
        self.result = bom_page.extract_page("issue-B", BOM_PAGE)

    def test_page_is_extracted_with_version_and_byte_identity(self):
        self.assertEqual(self.result["status"], "extracted")
        self.assertEqual(self.result["document_version_id"], "DV:34102060932f22cc3714")
        self.assertEqual(self.result["pdf_sha256"], ISSUE_B_SHA)
        self.assertEqual(self.result["expected_pdf_sha256"], ISSUE_B_SHA)
        self.assertEqual(self.result["requested_page"], BOM_PAGE)
        self.assertEqual(self.result["page_count"], 617)

    def test_p01_row_matches_the_approved_anchor(self):
        rows = [line for line in self.result["lines"] if line["position"] == "100"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["part_number"], "495765-0000")
        self.assertEqual(row["quantity"], 4)
        self.assertEqual(row["quantity_state"], "extracted")
        self.assertTrue(row["candidate"])
        self.assertEqual(row["pdf_page"], BOM_PAGE)

    def test_row_carries_a_page_box_that_can_be_walked_back(self):
        row = [line for line in self.result["lines"] if line["position"] == "100"][0]
        box = row["row_bbox"]
        self.assertEqual(len(box), 4)
        self.assertLess(box[0], box[2])
        self.assertLess(box[1], box[3])
        # The row box must contain every cell box it was assembled from.
        for cell in row["cells"]:
            self.assertGreaterEqual(cell["bbox"][0], box[0] - 0.01)
            self.assertGreaterEqual(cell["bbox"][1], box[1] - 0.01)
            self.assertLessEqual(cell["bbox"][2], box[2] + 0.01)
            self.assertLessEqual(cell["bbox"][3], box[3] + 0.01)

    def test_every_row_is_marked_candidate(self):
        self.assertTrue(self.result["lines"])
        for row in self.result["lines"]:
            self.assertTrue(row["candidate"])
            self.assertEqual(row["review_state"], "candidate_extracted")

    def test_candidates_are_position_ordered_without_duplicates(self):
        positions = [row["position"] for row in self.result["lines"]]
        self.assertEqual(len(positions), len(set(positions)))
        self.assertIn("010", positions)
        self.assertIn("100", positions)


class TestCounterExamples(unittest.TestCase):
    def test_drawing_page_returns_no_bom_rows(self):
        result = bom_page.extract_page("issue-B", DRAWING_PAGE)
        self.assertEqual(result["status"], "not_a_bom_page")
        self.assertEqual(result["lines"], [])
        self.assertIsNone(result.get("candidate_count"))
        self.assertIn("BOM table headers", result["reason"])

    def test_page_beyond_the_document_is_refused(self):
        result = bom_page.extract_page("issue-B", 9999)
        self.assertEqual(result["status"], "bad_page")
        self.assertEqual(result["lines"], [])
        self.assertIn("outside 1..", result["reason"])

    def test_page_zero_is_refused(self):
        result = bom_page.extract_page("issue-B", 0)
        self.assertEqual(result["status"], "bad_page")
        self.assertEqual(result["lines"], [])

    def test_non_integer_page_is_refused(self):
        result = bom_page.extract_page("issue-B", "481")
        self.assertEqual(result["status"], "bad_page")
        self.assertEqual(result["lines"], [])

    def test_unregistered_source_is_refused_before_any_read(self):
        outside = config.ROOT / "output" / "_unauthorised_probe.pdf"
        outside.parent.mkdir(parents=True, exist_ok=True)
        created = not outside.exists()
        if created:
            outside.write_bytes(b"%PDF-1.4\n%%EOF\n")
        try:
            result = bom_page.extract_page("issue-B", BOM_PAGE, pdf_path=outside)
        finally:
            if created:
                outside.unlink()
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["lines"], [])
        self.assertIn("source_not_authorized", result["reason"])

    def test_denied_registry_entry_blocks_the_extraction(self):
        registry = sources.load_registry()
        for item in registry["entries"]:
            if item.get("path") and "issue-B.pdf" in item["path"]:
                item["permissions"]["read_local"] = "denied"
        sources.ActiveRegistry.set(registry)
        try:
            result = bom_page.extract_page("issue-B", BOM_PAGE)
        finally:
            sources.ActiveRegistry.clear()
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["lines"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
