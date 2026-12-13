# -*- coding: utf-8 -*-
"""PR-BOM-PAGE-01 L2: the verified bytes must be the parsed bytes.

The L1 blocker was a split read: ``extract_page`` hashed the file by path and
then let ``fitz.open(path)`` read the path a second time. A file replaced in
between let the payload name the OLD sha while returning rows parsed from the
NEW bytes -- the evidence identity and the parsed content did not close.

Why the fixtures are copies of the authorised original
-----------------------------------------------------
The version identity is pinned in the W3 database, so an invented synthetic PDF
can never match it -- which is itself correct behaviour, and is pinned below as
the sha-mismatch counter-example. To exercise the snapshot path honestly, the
positive fixtures are temporary COPIES of the authorised issue-B file: same
bytes, therefore same recorded SHA, but a path the test owns and may rewrite.
The original is only read, never modified.
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom_page, config, evidence, sources  # noqa: E402

ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
BOM_PAGE = 481


def synthetic_pdf(rows, *, header="Pos Part No UN Qty"):
    """A minimal one-page sheet, built with the same library the app uses."""
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    if header:
        page.insert_text((72, 100), header, fontsize=11)
    y = 130
    for position, part_number, quantity in rows:
        page.insert_text((72, y), "%s %s %s" % (position, part_number, quantity), fontsize=11)
        y += 18
    data = doc.tobytes()
    doc.close()
    return data


class SnapshotHarness(unittest.TestCase):
    """Register a temporary PDF path as an authorised source, then drop it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.pdf = self.tmpdir / "copy-of-issue-b.pdf"

    def tearDown(self):
        sources.ActiveRegistry.clear()
        self._tmp.cleanup()

    def copy_of_original(self):
        """A byte-identical copy of the authorised original at a path we own."""
        shutil.copyfile(str(config.W3_PDF_ISSUE_B), str(self.pdf))
        return self.pdf.read_bytes()

    def authorize(self, sha256, permission="authorized"):
        registry = sources.load_registry()
        registry["entries"].append({
            "source_id": "SYN:L2:%s" % self.pdf.name,
            "kind": "synthetic_pdf",
            "synthetic": True,
            "path": str(self.pdf),
            "sha256": sha256,
            "permissions": {"read_local": permission, "public_demo": permission},
        })
        sources.ActiveRegistry.set(registry)

    def extract(self, page=BOM_PAGE):
        return bom_page.extract_page("issue-B", page, pdf_path=self.pdf)


class TestSingleSnapshot(SnapshotHarness):
    def test_payload_sha_describes_the_parsed_bytes(self):
        data = self.copy_of_original()
        self.authorize(ISSUE_B_SHA)
        result = self.extract()
        self.assertEqual(result["status"], "extracted")
        self.assertEqual(result["pdf_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result["pdf_sha256"], ISSUE_B_SHA)
        self.assertEqual(result["pdf_bytes"], len(data))
        self.assertEqual(result["expected_pdf_sha256"], ISSUE_B_SHA)

    def test_rewrite_between_calls_is_refused_not_mixed(self):
        """The L1 shape: verified bytes and parsed bytes must be the same bytes.

        After the path is rewritten the next call sees bytes that no longer match
        the recorded version sha, so it must return zero rows. A split read could
        have reported the old sha next to rows parsed from the new file.
        """
        self.copy_of_original()
        self.authorize(ISSUE_B_SHA)
        first = self.extract()
        self.assertEqual(first["status"], "extracted")

        # Replace the file on disk with different bytes between two calls.
        self.pdf.write_bytes(synthetic_pdf([("100", "999999-9999", "9")]))
        second = self.extract()

        self.assertEqual(second["status"], "needs_review")
        self.assertEqual(second["lines"], [])
        self.assertIn("does not match", second["reason"])
        # The first payload still describes the bytes it actually parsed.
        self.assertEqual(first["pdf_sha256"], ISSUE_B_SHA)
        self.assertIn("495765-0000", [row["part_number"] for row in first["lines"]])

    def test_rows_never_come_from_unverified_bytes(self):
        """No row may be returned while the snapshot fails verification."""
        self.pdf.write_bytes(synthetic_pdf([("100", "999999-9999", "9")]))
        self.authorize(ISSUE_B_SHA)
        result = self.extract()
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["lines"], [])
        self.assertNotIn("999999-9999", [row["part_number"] for row in result["lines"]])

    def test_sha_mismatch_yields_zero_rows(self):
        """Bytes that differ from the recorded version sha are refused.

        The expectation comes from the W3 database, not from the registry pin, so
        the mismatch has to be in the FILE: a synthetic sheet whose bytes can
        never equal the recorded issue-B sha.
        """
        self.pdf.write_bytes(synthetic_pdf([("100", "495765-0000", "4")]))
        self.authorize(ISSUE_B_SHA)
        result = self.extract()
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["lines"], [])
        self.assertIn("does not match", result["reason"])
        self.assertNotEqual(result["pdf_sha256"], result["expected_pdf_sha256"])

    def test_unauthorised_source_yields_zero_rows(self):
        self.copy_of_original()
        self.authorize(ISSUE_B_SHA, permission="denied")
        result = self.extract()
        self.assertEqual(result["status"], "refused")
        self.assertEqual(result["lines"], [])

    def test_original_file_is_never_modified(self):
        before = sources.sha256_file(config.W3_PDF_ISSUE_B)
        self.copy_of_original()
        self.authorize(ISSUE_B_SHA)
        self.extract()
        after = sources.sha256_file(config.W3_PDF_ISSUE_B)
        self.assertEqual(before, after)
        self.assertEqual(after, ISSUE_B_SHA)


if __name__ == "__main__":
    unittest.main(verbosity=2)
