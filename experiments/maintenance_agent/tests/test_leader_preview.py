# -*- coding: utf-8 -*-
"""PR-DRAWING-LEADER-02: read-only leader preview bound to one BOM occurrence.

The positive case is the reviewed P01 geometry: drawing page 480, BOM page 481,
position 100, part 495765-0000, leader from the bubble to the arrow head.
The counter-examples matter more: a table cell keeps its page-level fallback,
a foreign identity is refused, and an EDITED annotation is rejected before it
is parsed -- the gap PR-DRAWING-LEADER-01 acceptance found in the runner.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import evidence, leader, leader_preview, sources  # noqa: E402

P01_OCCURRENCE = "OCCV:14a9a04489879fe06e0d"
F01_OCCURRENCE = "OCCV:7673cc94024fd49b2157"
ROLLER_A = "OCCV:c8a8af1e54e6f690fde6"
ROLLER_B = "OCCV:e42eb7544ba22affb596"


class TestPositivePreview(unittest.TestCase):
    def setUp(self):
        self.result = leader_preview.preview(occurrence_id=P01_OCCURRENCE)

    def test_status_is_matched_and_marked_candidate(self):
        self.assertEqual(self.result["status"], "matched")
        self.assertEqual(self.result["overlay_is"], "candidate")
        self.assertEqual(self.result["trace_status"], "matched")

    def test_identity_matches_the_approved_anchor(self):
        r = self.result
        self.assertEqual(r["assembly_number"], "1349775-0101")
        self.assertEqual(r["position"], "100")
        self.assertEqual(r["part_number"], "495765-0000")
        self.assertEqual(r["drawing_pdf_page"], 480)
        self.assertEqual(r["bom_pdf_page"], 481)
        self.assertEqual(r["occurrence_id"], P01_OCCURRENCE)
        self.assertEqual(r["evidence_id"], "EVV:062a85ca63e33785ed8c")

    def test_leader_reaches_the_reviewed_landing(self):
        leader = self.result["leader"]
        self.assertIsNotNone(leader)
        path = leader["path"]
        self.assertGreaterEqual(len(path), 2)
        # Reviewed landing from the prototype pilot (2 pt tolerance).
        self.assertLess(abs(path[-1][0] - 368.817), 2)
        self.assertLess(abs(path[-1][1] - 237.276), 2)
        self.assertEqual(leader["landing"], path[-1])

    def test_box_and_page_rect_are_reported(self):
        self.assertEqual(self.result["bbox"], [440.37, 76.67, 464.58, 100.51])
        self.assertEqual(self.result["page_rect"], [0.0, 0.0, 842.0, 595.0])

    def test_pdf_identity_is_verified(self):
        r = self.result
        self.assertEqual(r["pdf_sha256"], leader_preview.ISSUE_B_SHA)
        self.assertEqual(r["expected_pdf_sha256"], leader_preview.ISSUE_B_SHA)


class TestCounterExamples(unittest.TestCase):
    def test_table_cell_falls_back_to_the_page(self):
        r = leader_preview.preview(occurrence_id=F01_OCCURRENCE)
        self.assertEqual(r["status"], "page_fallback")
        self.assertIsNone(r["leader"])
        self.assertEqual(r["reason"], "table_cell")
        # The page-level answer survives, which is what the workbench shows.
        self.assertEqual(r["drawing_pdf_page"], 468)
        self.assertEqual(r["bom_pdf_page"], 469)

    def test_unbound_occurrence_is_refused(self):
        r = leader_preview.preview(occurrence_id="OCCV:0000000000000000000f")
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])

    def test_position_alone_does_not_identify_an_occurrence(self):
        r = leader_preview.preview(position="100")
        self.assertEqual(r["status"], "input_missing")
        self.assertIn("occurrence id", r["reason"])

    def test_missing_input_is_reported(self):
        r = leader_preview.preview()
        self.assertEqual(r["status"], "input_missing")

    def test_other_version_is_refused(self):
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE, version="2003")
        self.assertEqual(r["status"], "refused")
        self.assertIn("version_not_supported", r["reason"])

    def test_mismatched_position_is_an_identity_mismatch(self):
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE, position="999")
        self.assertEqual(r["status"], "identity_mismatch")
        self.assertIsNone(r["leader"])


class TestAuthorizationBoundary(unittest.TestCase):
    """Blocker 3: refusals are structured and no PDF is read without permission."""

    def test_unregistered_pdf_is_refused_without_reading(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "unregistered.pdf"
            outside.write_bytes(b"%PDF-1.4\n%%EOF\n")
            r = leader_preview.preview(occurrence_id=P01_OCCURRENCE, pdf_path=outside)
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])
        self.assertIn("source_not_authorized", r["reason"])
        # The gate runs before any read, so the counter never advances.
        self.assertEqual(r.get("reads"), 0)

    def test_revoked_permission_is_refused_without_reading(self):
        registry = sources.load_registry()
        for entry in registry["entries"]:
            if entry.get("path") and "issue-B.pdf" in entry["path"]:
                entry["permissions"]["read_local"] = "revoked"
        sources.ActiveRegistry.set(registry)
        try:
            r = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        finally:
            sources.ActiveRegistry.clear()
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])
        self.assertEqual(r.get("reads"), 0)

    def test_authorised_call_reports_exactly_one_read(self):
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        self.assertEqual(r["status"], "matched")
        # Location and trace share ONE snapshot, so the counter is 1.
        self.assertEqual(r.get("reads"), 1)


class TestW3VersionRegistration(unittest.TestCase):
    """The W3 registration must also agree, not just the product constant."""

    def setUp(self):
        import shutil
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        # The preview has ONE database entry point, so the isolation is done by
        # pointing that entry point at a copy -- not by threading a second path
        # through a parameter. This is the same wiring a clean checkout uses:
        # copy the authorised W3 database into the isolated data directory.
        self.iso = self.tmpdir / "w3_versions.sqlite"
        shutil.copyfile(evidence.config.W3_VERSIONS_DB, self.iso)
        self._orig_db = evidence.config.W3_VERSIONS_DB
        evidence.config.W3_VERSIONS_DB = self.iso
        registry = sources.load_registry()
        registry["entries"].append({
            "source_id": "ISO:W3",
            "title": "isolated W3 copy",
            "path": str(self.iso),
            "kind": "derived_sqlite",
            "synthetic": True,
            "permissions": {"read_local": "authorized", "public_demo": "authorized"},
        })
        sources.ActiveRegistry.set(registry)

    def tearDown(self):
        sources.ActiveRegistry.clear()
        evidence.config.W3_VERSIONS_DB = self._orig_db
        self._tmp.cleanup()

    def _shift(self, value):
        import sqlite3

        conn = sqlite3.connect(str(self.iso))
        try:
            conn.execute(
                "UPDATE source_document_version SET source_sha256=? "
                "WHERE document_version_id=?",
                (value, leader_preview.ISSUE_B_VERSION),
            )
            conn.commit()
        finally:
            conn.close()

    def test_shifted_w3_registration_yields_zero_leader(self):
        self._shift("deadbeef" * 8)
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        self.assertEqual(r["status"], "page_fallback")
        self.assertIsNone(r["leader"])
        self.assertIn("W3 registered version sha", r["reason"])
        self.assertEqual(r["registered_version_sha"], "deadbeef" * 8)
        # The PDF is untouched and still read exactly once.
        self.assertEqual(r["pdf_sha256"], leader_preview.ISSUE_B_SHA)
        self.assertEqual(r["reads"], 1)

    def test_unmodified_copy_restores_matched(self):
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        self.assertEqual(r["status"], "matched")
        self.assertIsNotNone(r["leader"])
        self.assertEqual(r["drawing_pdf_page"], 480)
        self.assertEqual(r["bom_pdf_page"], 481)
        self.assertEqual(r["registered_version_sha"], leader_preview.ISSUE_B_SHA)

    def test_missing_registration_is_reported(self):
        import sqlite3

        # source_sha256 is NOT NULL, so "missing registration" is modelled by
        # removing the version row itself, not by nulling the column.
        conn = sqlite3.connect(str(self.iso))
        try:
            conn.execute(
                "DELETE FROM source_document_version WHERE document_version_id=?",
                (leader_preview.ISSUE_B_VERSION,),
            )
            conn.commit()
        finally:
            conn.close()
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        self.assertEqual(r["status"], "page_fallback")
        self.assertIsNone(r["leader"])
        self.assertIn("no source_sha256 registered", r["reason"])


class TestWorkbenchAdapter(unittest.TestCase):
    """PR-DRAWING-WORKBENCH: the browser path must answer, never throw."""

    def test_adapter_returns_the_same_verdict_as_the_core(self):
        from workbench import adapters

        core = leader_preview.preview(occurrence_id=P01_OCCURRENCE)
        via = adapters.leader_preview(P01_OCCURRENCE, "issue-B")
        self.assertEqual(via["status"], core["status"])
        self.assertEqual(via["leader"], core["leader"])
        self.assertEqual(via["drawing_pdf_page"], 480)
        self.assertEqual(via["bom_pdf_page"], 481)

    def test_table_cell_stays_a_page_fallback_through_the_adapter(self):
        from workbench import adapters

        r = adapters.leader_preview(F01_OCCURRENCE, "issue-B")
        self.assertEqual(r["status"], "page_fallback")
        self.assertIsNone(r["leader"])
        self.assertEqual(r["drawing_pdf_page"], 468)
        self.assertEqual(r["bom_pdf_page"], 469)

    def test_rollers_keep_separate_evidence_through_the_adapter(self):
        from workbench import adapters

        a = adapters.leader_preview(ROLLER_A, "issue-B")
        b = adapters.leader_preview(ROLLER_B, "issue-B")
        self.assertNotEqual(a["evidence_id"], b["evidence_id"])
        self.assertEqual(a["drawing_pdf_page"], b["drawing_pdf_page"])

    def test_unknown_occurrence_returns_a_reason_not_an_exception(self):
        from workbench import adapters

        r = adapters.leader_preview("OCCV:0000000000000000000f", "issue-B")
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])
        self.assertTrue(r.get("reason"))


class TestWorkbenchDemoPermission(unittest.TestCase):
    """The overlay must obey the SAME public_demo gate as the sheet itself."""

    def test_revoked_public_demo_refuses_the_overlay(self):
        from workbench import adapters

        registry = sources.load_registry()
        for entry in registry["entries"]:
            if entry.get("path") and "issue-B.pdf" in entry["path"]:
                entry["permissions"]["read_local"] = "authorized"
                entry["permissions"]["public_demo"] = "revoked"
        sources.ActiveRegistry.set(registry)
        try:
            r = adapters.leader_preview(P01_OCCURRENCE, "issue-B", "eng:demo")
        finally:
            sources.ActiveRegistry.clear()
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])
        self.assertIsNone(r["bbox"])
        self.assertIn("public_demo_not_authorised", r["reason"])

    def test_revoked_public_demo_also_refuses_the_sheet(self):
        """Same identity, same gate: the two answers must agree."""
        from workbench import adapters

        registry = sources.load_registry()
        for entry in registry["entries"]:
            if entry.get("path") and "issue-B.pdf" in entry["path"]:
                entry["permissions"]["read_local"] = "authorized"
                entry["permissions"]["public_demo"] = "revoked"
        sources.ActiveRegistry.set(registry)
        try:
            with self.assertRaises(Exception):
                adapters.render_page("issue-B", 480, 72, "eng:demo")
        finally:
            sources.ActiveRegistry.clear()

    def test_authorised_public_demo_still_matches(self):
        from workbench import adapters

        r = adapters.leader_preview(P01_OCCURRENCE, "issue-B", "eng:demo")
        self.assertEqual(r["status"], "matched")
        self.assertIsNotNone(r["leader"])


class TestRollerIsolation(unittest.TestCase):
    def test_two_occurrences_keep_separate_bom_evidence(self):
        a = leader_preview.preview(occurrence_id=ROLLER_A)
        b = leader_preview.preview(occurrence_id=ROLLER_B)
        self.assertEqual(a["status"], "matched")
        self.assertEqual(b["status"], "matched")
        self.assertNotEqual(a["occurrence_id"], b["occurrence_id"])
        self.assertNotEqual(a["evidence_id"], b["evidence_id"])
        self.assertNotEqual(a["part_number"], b["part_number"])
        # Shared sheet, separate BOM evidence.
        self.assertEqual(a["drawing_pdf_page"], b["drawing_pdf_page"])
        self.assertEqual(a["bom_pdf_page"], b["bom_pdf_page"])


class TestAnnotationGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.original = leader_preview.ANNOTATION_PATH.read_bytes()

    def tearDown(self):
        self._tmp.cleanup()

    def test_pinned_sha_matches_the_shipped_annotation(self):
        actual = hashlib.sha256(self.original).hexdigest()
        self.assertEqual(actual, leader_preview.ANNOTATION_SHA256)

    def test_annotation_ships_inside_the_application(self):
        """A clean checkout must carry its own annotation (blocker 1)."""
        path = leader_preview.ANNOTATION_PATH
        self.assertTrue(path.is_file(), "annotation fixture missing: %s" % path)
        self.assertEqual(path.parent.name, "fixtures")
        self.assertNotIn("pr_pdf_leader", str(path))

    def test_appended_byte_is_refused_before_parsing(self):
        tampered = self.tmpdir / "cases-appended.json"
        tampered.write_bytes(self.original + b"\n")
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE, annotation_path=tampered)
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])
        self.assertIn("sha256 mismatch", r["reason"])

    def test_edited_box_is_refused(self):
        data = json.loads(self.original.decode("utf-8"))
        data["cases"][0]["bbox"] = [0, 0, 10, 10]
        edited = self.tmpdir / "cases-edited.json"
        edited.write_text(json.dumps(data, indent=2), encoding="utf-8")
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE, annotation_path=edited)
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])

    def test_caller_cannot_supply_an_expected_sha(self):
        """The expectation is a product constant, not a parameter.

        LEADER-02 acceptance showed a caller could pair an edited box with its
        own recomputed hash and still get ``matched``. The override is gone.
        """
        import inspect

        self.assertNotIn("annotation_sha", inspect.signature(leader_preview.preview).parameters)
        self.assertNotIn("expected_sha",
                         inspect.signature(leader_preview.load_annotation).parameters)

    def test_missing_annotation_file_is_refused(self):
        r = leader_preview.preview(occurrence_id=P01_OCCURRENCE,
                                  annotation_path=self.tmpdir / "nope.json")
        self.assertEqual(r["status"], "refused")
        self.assertIsNone(r["leader"])


class TestWideBareLabel(unittest.TestCase):
    def test_issue_b_1212_2_reaches_its_own_arrow(self):
        result = leader_preview.preview(occurrence_id="OCCV:1fa0894db1c3a82498ef")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["drawing_pdf_page"], 110)
        self.assertEqual(result["bom_pdf_page"], 111)
        self.assertEqual(result["part_number"], "315400-0001")
        landing = result["leader"]["landing"]
        self.assertLessEqual(math.dist(landing, (483.50, 325.20)), 2.0)

    def test_wide_label_retry_excludes_neighbouring_rows_and_short_strokes(self):
        box = (10, 10, 40, 18)
        for start, tip in [((12, 9.5), (-48, 9.5)), ((12, 14), (-6, 14))]:
            with self.subTest(start=start, tip=tip):
                tracer = leader.Tracer(
                    [leader.Segment(start, tip, 1)],
                    [leader.Arrow(tip, (tip[0] + 4, tip[1]), 2)],
                )
                result = tracer.trace(box, "bare")
                self.assertEqual(result["status"], "label_only")
                self.assertEqual(result["candidates"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
