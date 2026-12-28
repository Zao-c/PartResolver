# -*- coding: utf-8 -*-
"""One-page BOM extraction from the original catalogue PDF.

Scope (PR-BOM-PAGE-01)
-----------------------
Read ONE physical page of an authorised local PDF and return candidate BOM
lines built from that page's own text and coordinates. Nothing here decides
what is TRUE: rows are marked ``candidate`` and every row carries the page box
it came from, so a reviewer can walk the coordinates back to the sheet.

Deliberate non-goals
--------------------
* No OCR and no image handling: a page without a text layer is reported as
  ``no_text_layer`` instead of being guessed at.
* No fallback to the frozen W3 database: if the page is not a BOM page the
  answer is zero rows plus an observable reason, never another source's rows.
* No writes. The PDF is opened read-only through the same ``sources`` gate the
  rest of the application uses, and the byte identity is checked against the
  version SHA before any text is trusted.

Why column anchors instead of splitting on whitespace
-----------------------------------------------------
The sheet is a ruled table whose cells are separate text lines. Reading order
is not row order, so ``get_text()`` alone interleaves columns. Grouping spans
by their vertical baseline restores the physical row, and the x position says
which column a span belongs to. That is what makes the row box meaningful.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import evidence, sources

# A BOM position is three digits (100) or an alpha position (A022.1). Anything
# else that happens to sit in the left column is page furniture, not a row.
POSITION_RE = re.compile(r"^(?:\d{3}|[A-Z]\d{3}(?:\.\d+)?)$")

# A part number is an optional letter prefix, digits, a hyphen, four digits.
# Header text ("Group number:", "106197 - 20020626") cannot match this.
PART_NUMBER_RE = re.compile(r"^[A-Z]?\d+-\d{4}$")

# Known editions and the bytes that identify them. The PDF is chosen by the
# RECORDED version SHA rather than by a label, so the file we extract from is
# the same file whose identity we then verify.
KNOWN_PDFS = (
    ("W3_PDF_ISSUE_B",
     "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"),
    ("W3_PDF_2003",
     "5360c5c1f26c80c2ad57d800e5ceb21b5cdd2893648bd80726dc320e0eea0831"),
)


def _pdf_for_version(version: str, db_path=None) -> Path:
    """Pick the PDF whose recorded SHA matches this document version."""
    sha = evidence.version_sha(version, db_path)
    for attr, known_sha in KNOWN_PDFS:
        if known_sha != sha:
            continue
        return Path(getattr(evidence.config, attr))
    raise ValueError("no local PDF is recorded for document version %r" % version)

# Column bands, in unrotated PDF points, measured on the issue-B BOM sheet.
# A band is (name, x_min, x_max); the first band whose range holds the span
# start wins. These are geometry, not content, so they stay valid for any
# page laid out with the same ruled template.
COLUMNS = (
    ("pos", 10.0, 45.0),
    ("part_number", 45.0, 130.0),
    ("sp", 130.0, 175.0),
    ("quantity", 175.0, 200.0),
    ("description", 200.0, 390.0),
    ("page_no", 390.0, 430.0),
)

# Row band tolerance: spans whose baselines differ by less than this belong to
# the same physical row. Measured from the sheet's own line pitch (~10.5 pt).
ROW_TOLERANCE = 3.0

BOM_HEADER_MARKERS = ("Part No", "UN Qty")


def _column_for(x0: float) -> str | None:
    for name, lo, hi in COLUMNS:
        if lo <= x0 < hi:
            return name
    return None


def _page_lines(page) -> list:
    """Every non-empty text line on the page, with its box and column."""
    out = []
    data = page.get_text("dict")
    for block in data.get("blocks") or []:
        if block.get("type") != 0:
            continue
        for line in block.get("lines") or []:
            text = "".join(span.get("text", "") for span in line.get("spans") or []).strip()
            if not text:
                continue
            x0, y0, x1, y1 = (float(v) for v in line["bbox"])
            out.append({"text": text, "bbox": [x0, y0, x1, y1], "column": _column_for(x0)})
    return out


def _group_rows(lines: list) -> list:
    """Cluster lines by baseline so one physical row becomes one record."""
    ordered = sorted(lines, key=lambda item: (round(item["bbox"][1], 1), item["bbox"][0]))
    rows = []
    for line in ordered:
        if rows and abs(line["bbox"][1] - rows[-1]["_y"]) <= ROW_TOLERANCE:
            rows[-1]["cells"].append(line)
            rows[-1]["_y"] = min(rows[-1]["_y"], line["bbox"][1])
        else:
            rows.append({"_y": line["bbox"][1], "cells": [line]})
    for row in rows:
        boxes = [cell["bbox"] for cell in row["cells"]]
        row["bbox"] = [
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        ]
        row["cells"].sort(key=lambda cell: cell["bbox"][0])
    return rows


def _cell(row, column):
    for cell in row["cells"]:
        if cell["column"] == column:
            return cell
    return None


def _looks_like_bom_page(text: str) -> bool:
    """A BOM sheet prints the ruled table headers; a drawing sheet does not."""
    flat = " ".join(text.split())
    return all(marker in flat for marker in BOM_HEADER_MARKERS)


def _table_rows(sheet):
    """Split parallel tables before grouping by baseline; keep original page boxes."""
    lines = _page_lines(sheet)
    words = sheet.get_text("words")
    for pos in sorted((w for w in words if w[4] == "Pos"), key=lambda w: w[1]):
        header = sorted((w[0], w[4]) for w in words if abs(w[1] - pos[1]) <= ROW_TOLERANCE)
        starts = [x for x, label in header if label == "Pos"]
        tables = []
        for left, right in zip(starts, starts[1:] + [float("inf")]):
            fields = {label: x for x, label in header if left <= x < right}
            required = ("Part", "UN", "Qty", "Description")
            if not all(k in fields for k in required):
                break
            if not left < fields["Part"] < fields["UN"] < fields["Qty"] < fields["Description"]:
                break
            anchors = [(left, "pos"), (fields["Part"], "part_number"),
                       (fields["UN"], "unit"), (fields["Qty"], "quantity"),
                       (fields["Description"], "description")]
            if "SP" in fields:
                anchors.append((fields["SP"], "sp"))
            if "Page" in fields:
                anchors.append((fields["Page"], "page_no"))
            cells = []
            for line in lines:
                x, y = line["bbox"][:2]
                if left - 4 <= x < right - 4 and y > pos[1] + ROW_TOLERANCE:
                    column = min(anchors, key=lambda a: abs(x - a[0]))[1]
                    cells.append(dict(line, column=column))
            tables.extend(_group_rows(cells))
        else:
            return tables
    return _group_rows(lines)


def _row_record(row, page_number: int, notes: list) -> dict | None:
    """Turn one physical row into a candidate, or None when it is not a BOM line."""
    pos = _cell(row, "pos")
    part = _cell(row, "part_number")
    qty = _cell(row, "quantity")
    if pos is None or part is None:
        return None
    pos_text = pos["text"].strip()
    part_text = part["text"].strip()
    if not POSITION_RE.match(pos_text):
        return None
    if not PART_NUMBER_RE.match(part_text):
        return None
    quantity = None
    quantity_state = "pending_review"
    if qty is not None:
        raw = qty["text"].strip()
        if raw.isdigit():
            quantity = int(raw)
            quantity_state = "extracted"
        else:
            notes.append("quantity %r at position %s is not a plain count" % (raw, pos_text))
    else:
        notes.append("quantity column empty at position %s" % pos_text)
    description = _cell(row, "description")
    sp = _cell(row, "sp")
    return {
        "candidate": True,
        "pdf_page": page_number,
        "position": pos_text,
        "part_number": part_text,
        "quantity": quantity,
        "quantity_state": quantity_state,
        "sp": (sp["text"].strip() if sp else None),
        "description": (description["text"].strip() if description else None),
        "row_bbox": [round(v, 2) for v in row["bbox"]],
        "cells": [
            {
                "column": cell["column"],
                "text": cell["text"],
                "bbox": [round(v, 2) for v in cell["bbox"]],
            }
            for cell in row["cells"]
        ],
        "review_state": "candidate_extracted",
    }


def extract_sheet(sheet, page_number):
    """Parse a sheet from an already authorized PDF snapshot."""
    text = sheet.get_text()
    result = {"page_text_chars": len(text), "lines": [], "notes": []}
    if not text.strip():
        return dict(result, status="no_text_layer", reason="page carries no extractable text layer")
    if not _looks_like_bom_page(text):
        return dict(result, status="not_a_bom_page",
                    reason="page does not print the BOM table headers %s" % (BOM_HEADER_MARKERS,))
    notes = []
    lines = []
    for row in _table_rows(sheet):
        record = _row_record(row, page_number, notes)
        if record is not None:
            lines.append(record)
    return dict(result, status="extracted" if lines else "no_candidates",
                candidate_count=len(lines), lines=lines, notes=notes,
                reason=None if lines else "no row matched the position/part-number columns")


def extract_page(document_version=None, page=None, pdf_path=None, db_path=None) -> dict:
    """Extract candidate BOM lines from ONE physical page.

    Returns a payload that always states the version, the PDF SHA-256, the
    physical page and an explicit verdict, so a zero-row answer is auditable
    rather than ambiguous.
    """
    version = evidence.resolve_version(document_version)
    pdf = Path(pdf_path) if pdf_path else _pdf_for_version(version, db_path)

    base = {
        "document_version_id": version,
        "pdf_path": str(pdf),
        "requested_page": page,
        "source": "original_pdf_page_text",
        "candidates_are": "candidate",
        "lines": [],
    }

    # The read gate runs BEFORE the file is opened: a denied source does no I/O.
    try:
        sources.require_path(pdf, "read_local", "bom_page_extract")
    except sources.SourceNotAuthorized as exc:
        return dict(base, status="refused", pdf_sha256=None, page_count=None,
                    reason="source_not_authorized: %s" % exc, notes=[str(exc)])

    # L2: ONE read. The bytes we hash are the bytes we parse.
    #
    # The earlier version hashed the file by path and then let fitz.open() read
    # the path again. A file replaced between those two reads let the payload
    # name the OLD sha while returning rows parsed from the NEW bytes -- the
    # evidence identity and the content did not close. The snapshot below is
    # taken once, verified against the recorded version sha, and then handed to
    # the parser as a stream, so no second read of the path can occur.
    expected = evidence.version_sha(version, db_path)
    try:
        snapshot = pdf.read_bytes()
    except OSError as exc:
        return dict(base, status="needs_review", pdf_sha256=None,
                    expected_pdf_sha256=expected, page_count=None, notes=[],
                    reason="pdf could not be read: %s" % exc)
    digest = hashlib.sha256(snapshot).hexdigest()
    base = dict(base, pdf_sha256=digest, expected_pdf_sha256=expected,
                pdf_bytes=len(snapshot))

    if expected is None:
        return dict(base, status="needs_review", page_count=None, notes=[],
                    reason="no expected sha256 recorded for this version")
    if digest != expected:
        return dict(base, status="needs_review", page_count=None, notes=[],
                    reason="pdf_sha256 does not match the recorded version sha")

    try:
        import fitz
    except ImportError:
        return dict(base, status="needs_review", page_count=None, notes=[],
                    reason="PyMuPDF not available")

    # Parsing the verified snapshot itself: stream= consumes these exact bytes.
    with fitz.open(stream=snapshot, filetype="pdf") as doc:
        page_count = doc.page_count
        base = dict(base, page_count=page_count)
        if not isinstance(page, int) or isinstance(page, bool):
            return dict(base, status="bad_page", notes=[],
                        reason="page must be an integer physical page number")
        if page < 1 or page > page_count:
            return dict(base, status="bad_page", notes=[],
                        reason="page %r is outside 1..%d" % (page, page_count))

        return dict(base, **extract_sheet(doc[page - 1], page))
