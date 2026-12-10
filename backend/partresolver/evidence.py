# -*- coding: utf-8 -*-
"""Read-only evidence path: BOM row + drawing page + version hash.

Why this module exists at all
-----------------------------
The legacy W6 tools answer the question but two of their answers are unsafe to
build a business flow on:

  1. get_assembly_bom(..., limit=1) reports truncated=False while returning 1 of
     45 rows. A caller that trusts "truncated" silently loses 44 BOM lines.
  2. get_part_evidence(...).provenance.document_id is null, so a citation cannot
     name WHICH document the evidence came from.

This adapter keeps the read-only core and repairs the two contract holes at the
boundary, without editing the frozen W6 sources (they are protected assets).

Evidence sources are read-only. Optional comparison memoization uses a separate store.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from . import config, sources  # noqa: F401  (sources used by the read gate)
from .drawing_cache import SheetMatchKey, drawing_match_cache

V2003 = "DV:2743b9ae7cd5e41c529c"
VISSUEB = "DV:34102060932f22cc3714"

VERSION_LABELS = {
    "2003": V2003,
    V2003: V2003,
    "issue-B": VISSUEB,
    "issue_b": VISSUEB,
    VISSUEB: VISSUEB,
}


class TruncationError(RuntimeError):
    """Raised when a caller asked for a window smaller than the full BOM."""


def resolve_version(value) -> str:
    if value is None:
        return V2003
    key = str(value).strip()
    if key in VERSION_LABELS:
        return VERSION_LABELS[key]
    if key.lower() in VERSION_LABELS:
        return VERSION_LABELS[key.lower()]
    raise ValueError("unknown document version: %r" % value)


def _connect(db_path=None):
    path = db_path or config.W3_VERSIONS_DB
    # R01-A: authorise before opening. A denied source must produce zero I/O.
    conn = sqlite3.connect(config.guarded_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def version_rows(db_path=None) -> list:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT document_id, document_version_id, issue, lifecycle_state, "
            "source_sha256, page_count FROM source_document_version "
            "ORDER BY document_version_id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def full_bom(assembly_number, document_version=None, page_size=200, db_path=None) -> dict:
    """Return EVERY BOM line for one assembly, or say out loud that it could not.

    Round 4: rows are built by bom.records, so a BOM line and a search candidate
    are the SAME record shape -- quantity, unit, page and evidence come from the
    one row that produced them.
    """
    from . import bom
    version = resolve_version(document_version)
    assembly = str(assembly_number or "").strip().upper()
    if not assembly:
        raise ValueError("assembly_number is required")

    lines = bom.records_by_assembly(assembly, version)
    total = len(lines)
    if total == 0:
        return {"assembly_number": assembly, "document_version_id": version,
                "found": False, "row_count": 0, "returned": 0,
                "complete": True, "truncated": False, "lines": []}

    for line in lines:
        line["bom_pos"] = line["bom_position"]
    returned = len(lines)
    pages = (total + page_size - 1) // page_size
    return {
        "assembly_number": assembly,
        "document_version_id": version,
        "found": True,
        "row_count": total,
        "returned": returned,
        "complete": returned == total,
        "truncated": returned != total,
        "page_size": page_size,
        "pages": pages,
        "lines": lines,
    }


def part_evidence(part_number, document_version=None, configuration=None, db_path=None) -> dict:
    """Occurrence rows + evidence for one part inside ONE document version.

    The document_id is filled in from source_document_version, which the legacy
    tool left null. The SHA is read from the evidence row and cross-checked
    against source_document_version.source_sha256.
    """
    version = resolve_version(document_version)
    part = str(part_number or "").strip().upper()
    conn = _connect(db_path)
    try:
        doc = conn.execute(
            "SELECT document_id, source_sha256 FROM source_document_version "
            "WHERE document_version_id=?", (version,)
        ).fetchone()
        params = [version, part]
        sql = ("SELECT o.occurrence_id, o.assembly_number, o.bom_pos, o.quantity, "
               "o.unit, o.configuration_id, o.pdf_page, o.description "
               "FROM bom_occurrence_v o WHERE o.document_version_id=? "
               "AND o.part_number=?")
        if configuration:
            sql += " AND o.configuration_id=?"
            params.append(str(configuration).strip())
        sql += " ORDER BY o.assembly_number, o.bom_pos"
        occ = [dict(r) for r in conn.execute(sql, params).fetchall()]

        ev = []
        for row in occ:
            for e in conn.execute(
                "SELECT evidence_id, evidence_kind, pdf_page, printed_page, "
                "pdf_sha256, text_raw FROM bom_evidence_v WHERE occurrence_id=?",
                (row["occurrence_id"],),
            ).fetchall():
                item = dict(e)
                item["occurrence_id"] = row["occurrence_id"]
                ev.append(item)
    finally:
        conn.close()

    doc_id = doc["document_id"] if doc else None
    doc_sha = doc["source_sha256"] if doc else None
    mismatched = [e["evidence_id"] for e in ev if doc_sha and e.get("pdf_sha256") != doc_sha]

    return {
        "part_number": part,
        "document_version_id": version,
        "document_id": doc_id,
        "document_sha256": doc_sha,
        "configuration_filter": configuration,
        "occurrence_count": len(occ),
        "occurrences": occ,
        "evidence_count": len(ev),
        "evidence": ev,
        "sha_mismatches": mismatched,
        "ambiguous_positions": len({o["bom_pos"] for o in occ}) > 1,
        "provenance": {
            "document_id": doc_id,
            "document_version_id": version,
            "pdf_sha256": doc_sha,
            "resolved_by": "maintenance_agent.evidence.part_evidence",
            "note": "pdf_sha256 identifies the manual edition; page numbers alone are ambiguous "
                    "because both editions have 617 pages.",
        },
    }


def drawing_page_index(document_version=None, db_path=None) -> dict:
    """BOM page -> drawing page mapping, kept SEPARATE from the BOM row."""
    version = resolve_version(document_version)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT assembly_number, COUNT(*) AS pages FROM bom_page_v "
            "WHERE document_version_id=? GROUP BY assembly_number",
            (version,),
        ).fetchall()
        return {r["assembly_number"]: r["pages"] for r in rows}
    finally:
        conn.close()


# Part numbers that only exist as an UNAUTHORISED lead. They may be surfaced as a
# question, never drafted. R04-D: the draft entry must honour the same gate as the
# dedicated bracket command; the first version only refused in the latter.
UNAUTHORISED_LEADS = {
    "1514907-0000": {
        "reason": "authorisation_gap",
        "detail": "this bracket lead has no independent authorised drawing page or "
                  "BOM row; the R01 change-impact example is a lead, not evidence",
        "required_evidence": ["authorised original drawing page",
                              "BOM row (assembly, position, quantity)",
                              "configuration confirmation",
                              "named engineering verifier"],
    },
}


def unauthorised_lead(part_number):
    """Return the gate record when this part may not be drafted, else None."""
    key = str(part_number or "").strip().upper()
    if not key:
        return None
    lead = UNAUTHORISED_LEADS.get(key)
    if lead is None:
        return None
    item = dict(lead)
    item["part_number"] = key
    item["status"] = "BLOCKED"
    item["served_candidates"] = 0
    return item


def bracket_case(database=None) -> dict:
    """Explicit, structured refusal for the un-authorised bracket scenario."""
    return {
        "scenario": "bracket",
        "status": "BLOCKED",
        "reason": "authorisation_gap",
        "detail": "No owner/engineering-verifier sign-off on equipment configuration, "
                  "assembly, position, drawing page or BOM row for a bracket part number.",
        "required_evidence": [
            "authorised original drawing page (document version + page + sha256)",
            "BOM row (assembly, position, part number, quantity)",
            "configuration confirmation for the demo asset",
            "name and role of the human verifier",
        ],
        "served_candidates": 0,
        "note": "This is the correct answer for R01. It is not an error.",
    }

def bom_page_metadata(assembly_number, document_version=None, db_path=None) -> list:
    """Every BOM page that belongs to one assembly, with its drawing reference.

    This is the BOM side of the "two separate sources" rule: the BOM page says
    which drawing a group refers to, but it is NOT the drawing page itself.
    """
    version = resolve_version(document_version)
    assembly = str(assembly_number or "").strip().upper()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT pdf_page, printed_page, assembly_number, drawing_reference, "
            "rows_parsed, document_id FROM bom_page_v "
            "WHERE document_version_id=? AND assembly_number=? ORDER BY pdf_page",
            (version, assembly),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _drawing_sheet_verdict(text, ref) -> dict:
    """Decide whether one page IS the drawing sheet for this exact reference.

    R01-C (round 3): matching the reference ANYWHERE in the body is too loose --
    a decoy sheet can print "Drawing file: OTHER" and mention the target in prose.
    The reference must appear as the value of the "Drawing file" field itself.
    """
    # the real field reads "Drawing file:  1349775-1_1_AE.hpgl", so the token is
    # followed by a dotted extension. Allow "." after, forbid more digits/letters.
    token = r"(?<![0-9A-Za-z_])" + re.escape(ref) + r"(?![w-]*[0-9A-Za-z])"
    field = re.search(r"Drawing\s*file\s*[:：]\s*" + token, text, re.IGNORECASE)
    anywhere = re.search(token, text) is not None
    # any OTHER reference sitting in the Drawing file field on this page
    other_field = re.search(r"Drawing\s*file\s*[:：]\s*([0-9][0-9\-A-Za-z_.]*)",
                            text, re.IGNORECASE)
    field_value = other_field.group(1).strip() if other_field else None
    return {
        "reference_token_present": anywhere,
        "reference_in_drawing_field": field is not None,
        "drawing_field_value": field_value,
        "drawing_marker_present": other_field is not None,
        "is_bom_page": "Part number" in text,
    }


def _printed_page_number(page, words):
    """Find the catalogue's standalone page number in the upper-right header."""
    if page.rotation:
        return None
    rect = page.rect
    labels = [word for word in words
              if word[0] >= rect.x0 + .9 * rect.width
              and word[3] <= rect.y0 + .08 * rect.height
              and re.fullmatch(r"\d{1,2}-\d{1,3}", word[4])]
    return labels[0] if len(labels) == 1 else None


_SHEET_MATCH_REVISION = 1  # Bump when the comparison rules change.
_SHEET_MATCH_SCALE = 2


def _sheet_matches(first, other):
    """Compare the drawing, excluding only the confirmed printed page number."""
    import fitz

    rect = first.rect
    drawings = first.get_drawings()
    if rect != other.rect or first.rotation != other.rotation or drawings != other.get_drawings():
        return False
    first_words, other_words = first.get_text("words"), other.get_text("words")
    regions = [rect]
    if first_words != other_words:
        left = _printed_page_number(first, first_words)
        right = _printed_page_number(other, other_words)
        if not left or not right or left[:4] != right[:4]:
            return False
        if [word for word in first_words if word != left] != [
                word for word in other_words if word != right]:
            return False
        label = fitz.Rect(left[:4])
        # The excluded header area must contain only the printed page number.
        for page in (first, other):
            for kind, bounds in page.get_bboxlog():
                if kind not in ("fill-text", "stroke-text") and label.intersects(fitz.Rect(bounds)):
                    return False
        regions = [
            fitz.Rect(rect.x0, rect.y0, rect.x1, label.y0),
            fitz.Rect(rect.x0, label.y1, rect.x1, rect.y1),
            fitz.Rect(rect.x0, label.y0, label.x0, label.y1),
            fitz.Rect(label.x1, label.y0, rect.x1, label.y1),
        ]
    # A vector comparison alone misses raster images and other page content.
    scale = fitz.Matrix(_SHEET_MATCH_SCALE, _SHEET_MATCH_SCALE)
    return all(first.get_pixmap(matrix=scale, clip=region).samples ==
               other.get_pixmap(matrix=scale, clip=region).samples for region in regions)


def _verified_sheet_matches(doc, first_page, other_page, pdf_sha256, cache):
    first, other = doc[first_page - 1], doc[other_page - 1]
    if cache is None or pdf_sha256 is None:
        return _sheet_matches(first, other)

    import fitz

    aa = fitz.TOOLS.show_aa_level()
    parameters = (
        _SHEET_MATCH_REVISION, _SHEET_MATCH_SCALE, fitz.VersionBind, fitz.VersionFitz,
        aa["graphics"], aa["text"], aa.get("graphics_min_line_width", 0.0),
        fitz.TOOLS.set_small_glyph_heights(), fitz.TOOLS.unset_quad_corrections(),
    )
    key = SheetMatchKey(pdf_sha256, first_page, other_page, parameters)
    cached = cache.get(key)
    if cached is not None:
        return cached
    matched = _sheet_matches(first, other)
    cache.put(key, matched)
    return matched


# A drawing reference token: <part>-<rev>_<sheet>_<size> (e.g. 207637-3_1_AA).
# This is the same token the sheet header prints in its "Drawing file" field,
# so header recovery and sheet matching agree on one shape.
DRAWING_REF_RE = re.compile(r"(?<![\w-])(\d{4,7}-\d{1,2}_\d{1,2}_[A-Z0-9]{2,3})(?![\w])")


def _recover_drawing_reference(bom_page_text, assembly_number):
    """One drawing-reference token from the BOM page's Assembly Drawing block.

    The block prints the ECM date, the assembly number and the drawing
    reference on consecutive short lines. The reference token cannot be the
    assembly number (different shape) and cannot be the ECM date (its hyphen
    is spaced), so the regex picks exactly the drawing reference -- or
    nothing, and the caller stays honest about not knowing.
    """
    lines = [line.strip() for line in bom_page_text.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if not re.match(r"(?i)assembly\s+drawing", line):
            continue
        for candidate in lines[i:i + 6]:
            m = DRAWING_REF_RE.search(candidate)
            if m and m.group(1) != assembly_number:
                return m.group(1)
        return None
    return None


def _locate_drawing_core(meta, doc, search_radius=4, *, pdf_sha256=None, cache=None) -> dict:
    """Shared drawing-page locator over an already-open, already-verified PDF.

    One core, two callers: ``locate_drawing_page`` (verified file bytes) and
    the workbench preview (verified byte snapshot). Keeping the rules in ONE
    place is the point -- PR-DRAWING-LEADER-02 acceptance showed that two
    copies of these rules drift apart.
    """
    assembly = str(meta[0].get("assembly_number") or "").strip().upper()
    ref = meta[0].get("drawing_reference")
    bom_page = meta[0]["pdf_page"]
    ref_source = "bom_page_metadata"
    if ref is None:
        recovered = _recover_drawing_reference(doc[bom_page - 1].get_text(), assembly)
        if recovered:
            ref, ref_source = recovered, "bom_page_header_recovery"
    if ref is None:
        return {"assembly_number": assembly, "drawing_reference": None,
                "drawing_reference_source": "absent",
                "bom_pdf_page": bom_page, "drawing_pdf_page": None,
                "candidates": [], "rejected": [], "disambiguation": None,
                "found": False, "verification": "pending",
                "reason": "the BOM page prints no drawing reference; cannot locate a drawing"}
    candidates, rejected = [], []
    lo = max(1, bom_page - search_radius)
    hi = min(doc.page_count, bom_page + search_radius)
    for number in range(lo, hi + 1):
        text = doc[number - 1].get_text()
        verdict = _drawing_sheet_verdict(text, ref)
        if verdict["reference_in_drawing_field"] and not verdict["is_bom_page"]:
            candidates.append(number)
        elif ref in text and verdict["is_bom_page"]:
            rejected.append({"pdf_page": number, "why": "bom_page_not_drawing"})
    duplicate = len(candidates) > 1 and all(
        _verified_sheet_matches(doc, candidates[0], number, pdf_sha256, cache)
        for number in candidates[1:]
    )
    found = len(candidates) == 1 or duplicate
    return {
        "assembly_number": assembly,
        "drawing_reference": ref,
        "drawing_reference_source": ref_source,
        "bom_pdf_page": bom_page,
        "drawing_pdf_page": candidates[0] if found else None,
        "candidates": candidates,
        "rejected": rejected,
        "disambiguation": (
            {"kind": "duplicate_sheets", "picked": "first", "candidates": candidates}
            if duplicate else
            {"kind": "different_sheets", "candidates": candidates} if len(candidates) > 1 else None
        ),
        "found": found,
        "verification": "verified" if found else "pending",
        "reason": None if found else (
            "no drawing sheet prints this reference" if not candidates
            else "several different pages print this reference; needs human pick"),
    }


def locate_drawing_page(assembly_number, document_version=None, db_path=None,
                        search_radius=4, pdf_path=None) -> dict:
    """Find the drawing page AND prove which PDF bytes it came from.

    Three things R01-C requires beyond the old version:
      1. the opened file must hash to the version SHA recorded for this document
      2. the reference must match as a WHOLE token, so a decoy sheet with a
         similar number does not win
      3. zero matches or several matches return pending verification, never a
         page number

    PR-DRAWING-FINDPAGE-FIX adds two observable repairs without loosening the
    three rules above:
      * when bom_page_v recorded no drawing reference (BOM sheets 7-35/7-37
        print the Assembly Drawing block in a layout the ingest parser does
        not cover), the reference is recovered from the SAME verified BOM page
        header and flagged via ``drawing_reference_source``;
      * several candidate pages converge to the first one only when the drawing
        content matches, ignoring a standalone printed page number.
    """
    return locate_drawing_pages([assembly_number], document_version, db_path,
                                search_radius, pdf_path)[0]


def locate_drawing_pages(assemblies, document_version=None, db_path=None,
                         search_radius=4, pdf_path=None):
    """Use one authorized byte snapshot for every page check in this request."""
    version = resolve_version(document_version)
    pdf = Path(pdf_path) if pdf_path else config.W3_PDF_ISSUE_B
    requested = [(assembly, bom_page_metadata(assembly, version, db_path)) for assembly in assemblies]
    missing = "assembly has no BOM page in this version"
    if not any(meta for _, meta in requested):
        return [{"assembly_number": assembly, "found": False, "reason": missing}
                for assembly, _ in requested]
    sources.require_path(pdf, "read_local", "drawing_page")
    try:
        snapshot = pdf.read_bytes()
    except FileNotFoundError:
        snapshot = None
    digest = hashlib.sha256(snapshot).hexdigest() if snapshot is not None else None
    expected = version_sha(version, db_path)
    base = {
        "pdf_path": str(pdf),
        "pdf_sha256": digest,
        "expected_pdf_sha256": expected,
    }
    def pending(reason, verification="pending"):
        return [dict(base, assembly_number=assembly, found=False, drawing_pdf_page=None,
                     bom_pdf_page=meta[0]["pdf_page"] if meta else None,
                     candidates=[], verification=verification, reason=reason if meta else missing)
                for assembly, meta in requested]

    if not expected or digest != expected:
        reason = ("no expected sha256 for this document version; nothing to verify against"
                  if not expected else "pdf_sha256 does not match the document version")
        return pending(reason)
    try:
        import fitz
    except ImportError:
        return pending("PyMuPDF not available", "unverified")

    with fitz.open(stream=snapshot, filetype="pdf") as doc:
        cache = drawing_match_cache()
        return [dict(base, **_locate_drawing_core(
                    meta, doc, search_radius, pdf_sha256=digest, cache=cache)) if meta
                else {"assembly_number": assembly, "found": False, "reason": missing}
                for assembly, meta in requested]


def version_sha(document_version=None, db_path=None):
    """The SHA recorded for this document version (identity of the bytes)."""
    version = resolve_version(document_version)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT source_sha256 FROM source_document_version WHERE document_version_id=?",
            (version,),
        ).fetchone()
        return row["source_sha256"] if row else None
    finally:
        conn.close()
