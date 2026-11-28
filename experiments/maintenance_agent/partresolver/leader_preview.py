# -*- coding: utf-8 -*-
"""Read-only leader preview for ONE already-bound BOM occurrence.

Scope (PR-DRAWING-LEADER-02)
----------------------------
The caller supplies an occurrence identity. This module resolves it through
the existing BOM/evidence layer, checks the drawing page identity, and traces
the leader line from the REVIEWED position box. The overlay is a candidate.

Three independent gates, in this order
--------------------------------------
1. the read gate (``sources.require_path``) runs before any file is opened;
2. the annotation file is verified against a PINNED SHA-256 before it is
   parsed -- a modified annotation is refused, not silently used;
3. the PDF byte snapshot is hashed once and compared to the recorded version
   SHA; the same bytes are then parsed (the L2 rule from PR-BOM-PAGE-01).

What a caller gets when it cannot be traced
-------------------------------------------
A page-level fallback: the drawing page and its identity, zero overlay, and a
machine-readable reason. Never an invented line, never another page's rows.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import bom, evidence, leader, sources

# The reviewed annotation is an artefact of the prototype pilot. Its SHA is
# pinned here so a silently edited box cannot change a product answer.
# __file__ is <root>/experiments/maintenance_agent/partresolver/leader_preview.py,
# so parents[3] is the repository root.
ANNOTATION_PATH = (Path(__file__).resolve().parents[3] / "experiments"
                   / "pr_pdf_leader" / "cases.json")
ANNOTATION_SHA256 = "8ea30ff7d5c326850050b8e1b6ce3a0406c8a47aa79b1e0ab3fd56e51a8637d7"

ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
ISSUE_B_VERSION = "DV:34102060932f22cc3714"


class AnnotationRefused(RuntimeError):
    """The reviewed annotation file is missing or its bytes changed."""


def load_annotation(path=None, expected_sha=None) -> dict:
    """Verify the annotation bytes BEFORE parsing them.

    PR-DRAWING-LEADER-01 acceptance found that the comparison runner only
    recomputed this SHA and never compared it to a pinned value, so an edited
    annotation still ran. The check is now a gate, and it happens on the same
    bytes that are then parsed.
    """
    target = Path(path) if path else ANNOTATION_PATH
    expected = (expected_sha or ANNOTATION_SHA256).strip().lower()
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise AnnotationRefused("annotation could not be read: %s" % exc) from exc
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected:
        raise AnnotationRefused(
            "annotation sha256 mismatch: expected %s, got %s" % (expected, actual))
    return json.loads(raw.decode("utf-8"))


def _reviewed_box(annotation: dict, case_id: str):
    for case in annotation.get("cases") or []:
        if case.get("id") == case_id:
            return case
    return None


def _find_case(annotation: dict, row: dict, drawing_page: int):
    """Match the reviewed box to THIS occurrence, not just to a page."""
    for case in annotation.get("cases") or []:
        if case.get("page") != drawing_page:
            continue
        if case.get("assembly") != row.get("assembly_number"):
            continue
        if case.get("position") != row.get("bom_position"):
            continue
        allowed = case.get("part_numbers") or []
        if allowed and row.get("part_number") not in allowed:
            continue
        return case
    return None


def _row_for_occurrence(occurrence_id: str, version: str):
    """The bound BOM row for one occurrence, or None. Never invents a row."""
    return bom.record_by_occurrence(occurrence_id, version)


def _base(version: str) -> dict:
    return {
        "document_version_id": version,
        "source": "original_pdf_vector_leader",
        "overlay_is": "candidate",
        "leader": None,
        "bbox": None,
        "page_rect": None,
    }


def preview(occurrence_id=None, position=None, version=None, annotation_path=None,
            annotation_sha=None, pdf_path=None, db_path=None) -> dict:
    """Trace the leader for one bound occurrence. Read-only.

    ``occurrence_id`` is the primary key. ``position`` is accepted as a
    secondary selector for callers that hold a BOM position rather than an
    occurrence id, but the answer is still bound to a single occurrence.
    """
    resolved = evidence.resolve_version(version or "issue-B")
    base = _base(resolved)

    if resolved != ISSUE_B_VERSION:
        return dict(base, status="refused", reason="version_not_supported: %s" % resolved)

    # Gate 1: annotation bytes must match the pinned SHA before parsing.
    try:
        annotation = load_annotation(annotation_path, annotation_sha)
    except AnnotationRefused as exc:
        return dict(base, status="refused", reason=str(exc))

    if not occurrence_id and not position:
        return dict(base, status="input_missing",
                    reason="an occurrence id or a BOM position is required")

    row = None
    if occurrence_id:
        row = _row_for_occurrence(occurrence_id, resolved)
        if row is None:
            return dict(base, status="refused",
                        reason="occurrence not bound in this version: %s" % occurrence_id)
        if row.get("document_version_id") != resolved:
            return dict(base, status="identity_mismatch",
                        reason="occurrence belongs to another document version")
        if position and str(row.get("bom_position")) != str(position):
            return dict(base, status="identity_mismatch",
                        reason="position %s does not match the occurrence (%s)"
                               % (position, row.get("bom_position")))
    else:
        # A BOM position is not unique across assemblies, so it cannot select
        # an occurrence on its own. Refusing is the honest answer; guessing
        # would attach one assembly's leader to another's row.
        return dict(base, status="input_missing",
                    reason="position %s alone does not identify an occurrence; "
                           "pass the bound occurrence id" % position)

    located = evidence.locate_drawing_page(row.get("assembly_number"), resolved,
                                           pdf_path=pdf_path)
    page_number = located.get("drawing_pdf_page")
    base = dict(base,
                assembly_number=row.get("assembly_number"),
                position=row.get("bom_position"),
                part_number=row.get("part_number"),
                bom_pdf_page=row.get("pdf_page"),
                drawing_pdf_page=page_number,
                occurrence_id=row.get("occurrence_id"),
                evidence_id=row.get("evidence_id"),
                drawing_reference=located.get("drawing_reference"))

    if not located.get("found"):
        return dict(base, status="page_fallback",
                    reason="drawing page could not be verified: %s" % located.get("reason"))
    if located.get("verification") != "verified":
        return dict(base, status="page_fallback",
                    reason="drawing page verification is %s" % located.get("verification"))

    pdf = Path(pdf_path) if pdf_path else Path(evidence.config.W3_PDF_ISSUE_B)
    try:
        sources.require_path(pdf, "read_local", "leader_preview")
    except sources.SourceNotAuthorized as exc:
        return dict(base, status="refused", reason="source_not_authorized: %s" % exc)

    # Gate 3: one snapshot, hashed once, then parsed.
    snapshot = pdf.read_bytes()
    digest = hashlib.sha256(snapshot).hexdigest()
    base = dict(base, pdf_sha256=digest, expected_pdf_sha256=ISSUE_B_SHA)
    if digest != ISSUE_B_SHA:
        return dict(base, status="page_fallback",
                    reason="pdf_sha256 does not match the recorded version sha")

    case = _find_case(annotation, row, page_number)
    if case is None:
        return dict(base, status="page_fallback",
                    reason="no reviewed position box for this occurrence")

    style = case.get("style") or "bubble"
    box = case.get("bbox")
    if not box:
        return dict(base, status="page_fallback", reason="reviewed box is empty")

    try:
        import fitz
    except ImportError:
        return dict(base, status="page_fallback", reason="PyMuPDF not available")

    with fitz.open(stream=snapshot, filetype="pdf") as doc:
        if page_number < 1 or page_number > doc.page_count:
            return dict(base, status="page_fallback",
                        reason="drawing page is outside the document")
        sheet = doc[page_number - 1]
        segments, arrows, _ = leader.extract(sheet)
        tracer = leader.Tracer(segments, arrows)
        result = tracer.trace(tuple(box), style)
        page_rect = [round(v, 2) for v in sheet.rect]

    base = dict(base, page_rect=page_rect, bbox=[round(v, 2) for v in box], style=style)
    if result["status"] != "matched":
        return dict(base, status="page_fallback", trace_status=result["status"],
                    reason=result["reason"])

    best = result["candidates"][0]
    path = [[round(x, 2), round(y, 2)] for x, y in best["path"]]
    return dict(base, status="matched", trace_status="matched",
                leader={"path": path, "landing": path[-1], "score": best["score"],
                        "bridges": best["bridges"]})
