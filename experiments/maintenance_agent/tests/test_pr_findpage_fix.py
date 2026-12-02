# -*- coding: utf-8 -*-
"""PR-DRAWING-FINDPAGE-FIX: find-page repairs and raster-page awareness.

Three defects measured on the authorised issue-B catalogue (score report
PR-BARE-BUBBLE, contrast group):
* BOM sheets 7-35 / 7-37 print the "Assembly Drawing:" block in a layout the
  ingest parser does not cover, so their recorded drawing_reference is None
  and every locate for those assemblies crashed on ``re.escape(None)``
  (33 assemblies surfaced as "missing" in the whole-book sweep);
* pages 462/464 print the SAME Drawing file reference, so the locator refused
  to answer at all;
* sheet p400 embeds its drawing as a raster image, and the preview fell out
  of trace() as a silent label_only.

The repairs: recover the reference from the SAME verified BOM page header
(flagged via ``drawing_reference_source``), converge duplicate-sheet
candidates to the first page when their drawing content matches,
and give raster sheets an explicit ``raster_page`` status.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import config, evidence, leader, leader_preview  # noqa: E402


class TestReferenceRecovery(unittest.TestCase):
    """The recovered token is the sheet reference, nothing else in the block."""

    def test_p401_header_yields_its_sheet_reference(self):
        import fitz
        with fitz.open(str(config.W3_PDF_ISSUE_B)) as doc:
            text = doc[400].get_text()  # physical page 401
        self.assertEqual(
            evidence._recover_drawing_reference(text, "207637-0400"),
            "207637-3_1_AA")

    def test_p403_header_yields_its_sheet_reference(self):
        import fitz
        with fitz.open(str(config.W3_PDF_ISSUE_B)) as doc:
            text = doc[402].get_text()  # physical page 403
        self.assertEqual(
            evidence._recover_drawing_reference(text, "207638-0300"),
            "207638-4_1_AA")

    def test_ecm_line_and_assembly_number_never_match(self):
        header = ("Assembly Drawing:\r\n"
                  "122195 - 20021212\r\n"
                  "207637-0400\r\n"
                  "Machine Type")
        self.assertIsNone(
            evidence._recover_drawing_reference(header, "207637-0400"))

    def test_header_without_the_block_stays_none(self):
        self.assertIsNone(
            evidence._recover_drawing_reference("Part No | UN Qty", "X"))


class TestDuplicateSheetConvergence(unittest.TestCase):
    def test_same_drawing_file_on_different_sheets_stays_pending(self):
        import fitz

        reference = "2562326-1_1_AB"
        meta = [{"assembly_number": "2562326-0100", "pdf_page": 3,
                 "drawing_reference": reference}]
        for case in ("different_title", "different_vectors", "different_position",
                     "different_images"):
            with self.subTest(case=case), fitz.open() as doc:
                for index in range(2):
                    page = doc.new_page(width=842, height=595)
                    page.insert_text((55, 28), "Drawing file: " + reference + ".hpgl")
                    page.insert_text((805, 30), ("8-6", "8-8")[index])
                    title = ("Cabinet", "Enclosure")[index] if case == "different_title" else "Cabinet"
                    page.insert_text((55, 48), title)
                    position = ("010", "020")[index] if case == "different_position" else "010"
                    page.insert_text((120, 150), position)
                    endpoint = 240 + 20 * index if case == "different_vectors" else 240
                    page.draw_line((150, 147), (endpoint, 170))
                    if case == "different_images":
                        image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False)
                        image.clear_with(32 + 120 * index)
                        page.insert_image(fitz.Rect(150, 200, 300, 350), pixmap=image)
                doc.new_page()
                result = evidence._locate_drawing_core(meta, doc)
                self.assertEqual(result["candidates"], [1, 2])
                self.assertFalse(result["found"])
                self.assertEqual(result["verification"], "pending")
                self.assertIsNone(result["drawing_pdf_page"])
                self.assertEqual(result["disambiguation"],
                                 {"kind": "different_sheets", "candidates": [1, 2]})


class TestLocatedAssemblies(unittest.TestCase):
    """The three measured defects, located against the verified real bytes."""

    def test_p401_assembly_locates_p400_via_header_recovery(self):
        r = evidence.locate_drawing_page("207637-0400", "issue-B")
        self.assertTrue(r["found"])
        self.assertEqual(r["drawing_pdf_page"], 400)
        self.assertEqual(r["drawing_reference"], "207637-3_1_AA")
        self.assertEqual(r["drawing_reference_source"], "bom_page_header_recovery")
        self.assertEqual(r["candidates"], [400])

    def test_p403_assembly_locates_p402_via_header_recovery(self):
        r = evidence.locate_drawing_page("207638-0300", "issue-B")
        self.assertTrue(r["found"])
        self.assertEqual(r["drawing_pdf_page"], 402)
        self.assertEqual(r["drawing_reference"], "207638-4_1_AA")
        self.assertEqual(r["drawing_reference_source"], "bom_page_header_recovery")

    def test_duplicate_sheets_converge_to_the_first_page(self):
        r = evidence.locate_drawing_page("2562326-0100", "issue-B")
        self.assertTrue(r["found"])
        self.assertEqual(r["drawing_pdf_page"], 462)
        self.assertEqual(r["candidates"], [462, 464])
        self.assertEqual(r["disambiguation"],
                         {"kind": "duplicate_sheets", "picked": "first",
                          "candidates": [462, 464]})
        self.assertEqual(r["verification"], "verified")

    def test_metadata_path_is_untouched_and_flagged_as_metadata(self):
        r = evidence.locate_drawing_page("1349775-0101", "issue-B")
        self.assertTrue(r["found"])
        self.assertEqual(r["drawing_pdf_page"], 480)
        self.assertEqual(r["drawing_reference_source"], "bom_page_metadata")
        self.assertIsNone(r["disambiguation"])


class TestRasterSheetAwareness(unittest.TestCase):
    def test_blank_page_and_small_logo_are_not_raster_drawings(self):
        import fitz

        with fitz.open() as doc:
            page = doc.new_page()
            self.assertFalse(leader_preview._has_raster_drawing(page))
            logo = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False)
            logo.clear_with(32)
            page.insert_image(fitz.Rect(10, 10, 40, 40), pixmap=logo)
            self.assertFalse(leader_preview._has_raster_drawing(page))

    def test_issue_b_p400_carries_no_vector_line_work(self):
        import fitz
        with fitz.open(str(config.W3_PDF_ISSUE_B)) as doc:
            segments, arrows, _ = leader.extract(doc[399])  # physical page 400
        self.assertEqual(segments, [])
        self.assertEqual(arrows, [])

    def test_default_entry_reports_raster_page_without_a_reviewed_box(self):
        # PR-MULTICANDIDATE-GUARD: the raster notice now precedes the
        # reviewed-box lookup, so the DEFAULT entry (occurrence id only, no
        # reviewed case bound) states the real blocker for page 400.
        out = leader_preview.preview(occurrence_id="OCCV:2cc575d28fbc58a76380")
        self.assertEqual(out["status"], "page_fallback")
        self.assertEqual(out["trace_status"], "raster_page")
        self.assertIn("no_vector_content", out["reason"])
        self.assertEqual(out["drawing_pdf_page"], 400)
        self.assertNotIn("no reviewed position box", out.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
