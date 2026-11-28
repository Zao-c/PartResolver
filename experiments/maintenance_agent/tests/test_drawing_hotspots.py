# -*- coding: utf-8 -*-
"""Drawing hotspot regression: six production-interface assertions.

Adapted from experiments/pr_pdf_hotspot_integration/test_hotspots.py into the
live application test suite so the first-release checkout runs it. The history
directory keeps its own probe as evidence; this copy uses the application's
own import convention (APP on sys.path, no sibling-directory hack).

Covers: P01 leader line identity with the real rendered PNG, F01 label-only
box, two rollers sharing geometry but keeping separate occurrences, wrong
identity gating, the hotspot switch, and source revocation falling back to
page lookup without hotspots.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from workbench import adapters  # noqa: E402

P01 = ("1349775-0101", "OCCV:14a9a04489879fe06e0d")
F01 = ("2562330-0100", "OCCV:7673cc94024fd49b2157")
ROLLER_A = ("2523930-0100", "OCCV:c8a8af1e54e6f690fde6")
ROLLER_B = ("2523930-0100", "OCCV:e42eb7544ba22affb596")


def drawing(key, version="issue-B"):
    assembly, occurrence = key
    return adapters.drawing_page(assembly, version, occurrence_id=occurrence)


class TestDrawingHotspots(unittest.TestCase):
    """Reviewed issue-B coordinates, observed through the production adapters."""

    def setUp(self):
        switch = patch.dict(os.environ, {"PARTRESOLVER_DRAWING_HOTSPOTS": "1"})
        switch.start()
        self.addCleanup(switch.stop)

    def test_p01_and_real_png_share_page_and_identity(self):
        result = drawing(P01)
        hotspot, = result["hotspots"]
        self.assertEqual((result["drawing_pdf_page"], result["occurrence_pdf_page"]), (480, 481))
        self.assertEqual(result["hotspot_status"], "LEADER")
        page = adapters.render_page("issue-B", 480, 72)
        self.assertTrue(page["sha_matches"])
        for key in ("pdf_sha256", "page_rect", "page"):
            self.assertEqual(page[key], hotspot[key])
        self.assertEqual(page["rotation"], 0)

    def test_f01_label_only(self):
        result = drawing(F01)
        hotspot, = result["hotspots"]
        self.assertEqual(result["hotspot_status"], "LABEL_ONLY")
        self.assertEqual((hotspot["page"], hotspot["position"], hotspot["leader"]),
                         (468, "A022.1", ()))

    def test_rollers_share_geometry_but_not_occurrence(self):
        a, = drawing(ROLLER_A)["hotspots"]
        b, = drawing(ROLLER_B)["hotspots"]
        self.assertEqual(a["leader"], b["leader"])
        self.assertEqual(a["bbox"], b["bbox"])
        self.assertNotEqual(a["occurrence_id"], b["occurrence_id"])

    def test_full_identity_gates(self):
        for key, version in ((P01, "2003"), ((P01[0], F01[1]), "issue-B"),
                             ((P01[0], "unknown"), "issue-B"), ((P01[0], None), "issue-B")):
            with self.subTest(key=key, version=version):
                result = drawing(key, version)
                self.assertEqual(result["hotspots"], [])
                self.assertIsNone(result["occurrence_pdf_page"])

    def test_switch_preserves_page_lookup(self):
        with patch.dict(os.environ, {"PARTRESOLVER_DRAWING_HOTSPOTS": "0"}):
            result = drawing(P01)
        self.assertEqual(result["hotspots"], [])
        self.assertEqual((result["drawing_pdf_page"], result["occurrence_pdf_page"]), (480, 481))

    def test_source_revocation_preserves_page_lookup(self):
        gate = adapters.sources.require_path

        def changed(source, entitlement, purpose):
            if entitlement == "public_demo":
                raise PermissionError("revoked for test")
            return gate(source, entitlement, purpose)

        with patch.object(adapters.sources, "require_path", changed):
            self.assertEqual(drawing(P01)["hotspots"], [])
            with self.assertRaises(adapters.WorkbenchRefused):
                adapters.render_page("issue-B", 480, 72)


if __name__ == "__main__":
    unittest.main(verbosity=2)
