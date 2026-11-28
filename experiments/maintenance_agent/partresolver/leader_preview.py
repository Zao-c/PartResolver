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

# The reviewed boxes the LIVE preview needs travel WITH the product.
#
# PR-DRAWING-LEADER-02 acceptance found the default path pointed into the
# prototype directory, which is git-ignored: a clean checkout could not read
# its own annotation, so every default call returned ``refused``. The fixture
# below is committed with the application, so the checkout carries it.
ANNOTATION_PATH = (Path(__file__).resolve().parents[1]
                   / "fixtures" / "leader_positions.reviewed.json")

# Pinned expectation, owned by the product. The caller CANNOT supply its own:
# acceptance showed a caller could pair an edited box with its own recomputed
# hash and still get ``matched``. Trust for the live entry point is this
# constant, and nothing else.
ANNOTATION_SHA256 = "d0f8aa630195ec4d523b8831607b556712d253fc42b9f81bcc794707e7ddbca0"

ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
ISSUE_B_VERSION = "DV:34102060932f22cc3714"


class AnnotationRefused(RuntimeError):
    """The reviewed annotation file is missing or its bytes changed."""


def load_annotation(path=None) -> dict:
    """Verify the annotation bytes against the PRODUCT pin, then parse.

    The expected hash is a module constant and is deliberately NOT a
    parameter. PR-DRAWING-LEADER-02 acceptance showed that a caller-supplied
    expectation let an edited box plus its own recomputed hash still return
    ``matched``: the caller became the trust anchor. There is no override
    here for the same reason a lock does not ship with a spare key.

    Offline experiments that need a different expectation keep their own
    loader in the comparison tool; this one belongs to the live entry point.
    """
    target = Path(path) if path else ANNOTATION_PATH
    expected = ANNOTATION_SHA256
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


def _locate_in_snapshot(snapshot: bytes, assembly_number: str, version: str) -> dict:
    """Locate the drawing page INSIDE the verified snapshot.

    ``evidence.locate_drawing_page`` re-reads the PDF by path, which would be
    a second read of a file that may have changed since it was verified. This
    helper applies the same three rules (whole-token reference match, BOM page
    excluded, exactly one candidate) to the bytes already in hand.
    """
    meta = evidence.bom_page_metadata(assembly_number, version)
    if not meta:
        return {"assembly_number": assembly_number, "found": False,
                "reason": "assembly has no BOM page in this version"}
    reference = meta[0]["drawing_reference"]
    bom_page = meta[0]["pdf_page"]
    base = {"assembly_number": assembly_number, "drawing_reference": reference,
            "bom_pdf_page": bom_page}

    try:
        import fitz
    except ImportError:
        return dict(base, found=False, drawing_pdf_page=None, candidates=[],
                    verification="unverified", reason="PyMuPDF not available")

    candidates, rejected = [], []
    with fitz.open(stream=snapshot, filetype="pdf") as doc:
        lo = max(1, bom_page - 4)
        hi = min(doc.page_count, bom_page + 4)
        for number in range(lo, hi + 1):
            text = doc[number - 1].get_text()
            verdict = evidence._drawing_sheet_verdict(text, reference)
            if verdict["reference_in_drawing_field"] and not verdict["is_bom_page"]:
                candidates.append(number)
            elif reference in text and verdict["is_bom_page"]:
                rejected.append({"pdf_page": number, "why": "bom_page_not_drawing"})

    found = len(candidates) == 1
    return dict(base,
                drawing_pdf_page=candidates[0] if found else None,
                candidates=candidates,
                rejected=rejected,
                found=found,
                verification="verified" if found else "pending",
                reason=None if found else (
                    "no drawing sheet prints this reference" if not candidates
                    else "several pages print this reference; needs human pick"))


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
            pdf_path=None) -> dict:
    """Trace the leader for one bound occurrence. Read-only.

    ``occurrence_id`` is the primary key. ``position`` alone is refused: a BOM
    position is not unique across assemblies.

    There is deliberately NO ``annotation_sha`` parameter. The expected hash
    is the product constant; letting a caller supply it would make the caller
    the trust anchor (see ``load_annotation``).
    """
    resolved = evidence.resolve_version(version or "issue-B")
    base = _base(resolved)

    if resolved != ISSUE_B_VERSION:
        return dict(base, status="refused", reason="version_not_supported: %s" % resolved)

    # Gate 1: annotation bytes must match the pinned SHA before parsing.
    try:
        annotation = load_annotation(annotation_path)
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

    base = dict(base,
                assembly_number=row.get("assembly_number"),
                position=row.get("bom_position"),
                part_number=row.get("part_number"),
                bom_pdf_page=row.get("pdf_page"),
                occurrence_id=row.get("occurrence_id"),
                evidence_id=row.get("evidence_id"))

    pdf = Path(pdf_path) if pdf_path else Path(evidence.config.W3_PDF_ISSUE_B)

    # Gate 2: authorise BEFORE any read. Acceptance found an unregistered path
    # escaped as an uncaught SourceNotAuthorized (exit 1, no JSON) because the
    # locator ran first. The gate is now the first thing that touches the path,
    # and its refusal is structured like every other answer.
    try:
        sources.require_path(pdf, "read_local", "leader_preview")
    except sources.SourceNotAuthorized as exc:
        return dict(base, status="refused",
                    reason="source_not_authorized: %s" % exc,
                    pdf_sha256=None, expected_pdf_sha256=ISSUE_B_SHA,
                    reads=0)

    # Gate 3: ONE snapshot. Hash it, then use those same bytes for BOTH the
    # drawing-page location and the leader trace. Reading the path twice would
    # let a swapped file describe one document and be parsed as another.
    snapshot = pdf.read_bytes()
    digest = hashlib.sha256(snapshot).hexdigest()

    # Gate 4: the CURRENT W3 registration must agree with the snapshot too.
    #
    # Until this was added the preview compared the bytes only against the
    # product constant, so a W3 row re-pointed at different bytes would still
    # have produced a confident overlay: the database that the BOM evidence was
    # read from never got a vote on which document this is.
    #
    # This deliberately uses the SAME configured database as the BOM row and
    # the page metadata above. There is no ``db_path`` parameter: acceptance
    # showed that letting a caller point the version check at one database
    # while the BOM row still came from another produced a ``matched`` answer
    # stitched together from two different registries. One entry point, one
    # database, no mixing.
    registered = evidence.version_sha(resolved)
    base = dict(base, pdf_sha256=digest,
                expected_pdf_sha256=ISSUE_B_SHA,
                registered_version_sha=registered, reads=1)

    if not registered:
        return dict(base, status="page_fallback",
                    reason="no source_sha256 registered for this version in W3")
    if digest != registered:
        return dict(base, status="page_fallback",
                    reason="pdf_sha256 does not match the W3 registered version sha")
    if digest != ISSUE_B_SHA:
        return dict(base, status="page_fallback",
                    reason="pdf_sha256 does not match the reviewed drawing sha")

    located = _locate_in_snapshot(snapshot, row.get("assembly_number"), resolved)
    page_number = located.get("drawing_pdf_page")
    base = dict(base, drawing_pdf_page=page_number,
                drawing_reference=located.get("drawing_reference"))

    if not located.get("found"):
        return dict(base, status="page_fallback",
                    reason="drawing page could not be verified: %s" % located.get("reason"))
    if located.get("verification") != "verified":
        return dict(base, status="page_fallback",
                    reason="drawing page verification is %s" % located.get("verification"))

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
