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
candidates to the first page ONLY when their digit-stripped text is
identical, and give raster sheets an explicit ``raster_page`` status.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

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
    """PR-MULTICANDIDATE-GUARD: convergence needs text AND vector equality."""

    T1 = ("Tetra Pak\n8-6\nELECTRICAL CABINET\nUsed in group:\n"
          "2562325-0100 Pos. 010\nDrawing file:  2562326-1_1_AB.hpgl")
    T2 = ("Tetra Pak\n8-8\nELECTRICAL CABINET\nUsed in group:\n"
          "2562325-0100 Pos. 010\nDrawing file:  2562326-1_1_AB.hpgl")

    def test_issue_b_p462_and_p464_carry_identical_vector_line_work(self):
        import fitz
        with fitz.open(str(config.W3_PDF_ISSUE_B)) as doc:
            d1 = evidence._page_vector_digest(doc[461])
            d2 = evidence._page_vector_digest(doc[463])
        self.assertEqual(d1, d2)

    def test_vector_digests_distinguish_different_sheets(self):
        import fitz
        with fitz.open(str(config.W3_PDF_ISSUE_B)) as doc:
            digests = {n: evidence._page_vector_digest(doc[n - 1])
                       for n in (400, 402, 462, 110)}
        self.assertEqual(len(set(digests.values())), len(digests))

    def test_same_text_and_same_graphics_converge(self):
        self.assertTrue(evidence._sheets_are_duplicates(
            [self.T1, self.T2], ["aa", "aa"]))

    def test_same_text_but_different_graphics_stay_a_human_pick(self):
        # The mis-confirmation guard: two DIFFERENT sheets that repeat the same
        # header text must NOT be confirmed as one drawing page.
        self.assertFalse(evidence._sheets_are_duplicates(
            [self.T1, self.T2], ["aa", "bb"]))

    def test_letter_level_differences_stay_a_human_pick(self):
        t2 = self.T2.replace("ELECTRICAL CABINET", "ELECTRICAL ENCLOSURE")
        self.assertFalse(evidence._sheets_are_duplicates(
            [self.T1, t2], ["aa", "aa"]))

    def test_single_page_is_never_called_a_duplicate(self):
        self.assertFalse(evidence._sheets_are_duplicates(["same"], ["aa"]))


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
