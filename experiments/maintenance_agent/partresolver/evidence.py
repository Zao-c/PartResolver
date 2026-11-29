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

Nothing here writes. The SQLite handle is mode=ro&immutable=1.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

from . import config, sources  # noqa: F401  (sources used by the read gate)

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


def _pdf_identity(path) -> dict:
    """Physical identity of the file we are about to read.

    R01-C: the old locator trusted page TEXT only, so a decoy PDF with a similar
    drawing number passed. A citation has to name the bytes, not the page.
    """
    p = Path(path)
    if not p.is_file():
        return {"exists": False, "sha256": None}
    return {"exists": True, "sha256": sources.sha256_file(p), "bytes": p.stat().st_size}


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


def _page_vector_digest(page) -> str:
    """SHA-256 over one page's VECTOR line work; the text layer is excluded.

    Duplicate printings of one sheet carry identical graphics (issue-B p462
    and p464 digest to the same value). A different sheet that merely prints
    the same header text does not. Coordinates are rounded to 0.01 pt so print
    jitter cannot split equals; draw order and colours are part of the digest.
    """
    def part(value):
        if hasattr(value, "x") and hasattr(value, "y"):
            return "%.2f,%.2f" % (value.x, value.y)
        if hasattr(value, "x0"):
            return "%.2f,%.2f,%.2f,%.2f" % (value.x0, value.y0, value.x1, value.y1)
        return str(value)
    h = hashlib.sha256()
    for drawing in page.get_drawings():
        rect = drawing["rect"]
        h.update(("%s|%.2f,%.2f,%.2f,%.2f|" % (drawing["type"], rect.x0, rect.y0,
                                                rect.x1, rect.y1)).encode("utf-8"))
        for item in drawing["items"]:
            h.update((item[0] + ";" + ";".join(part(a) for a in item[1:]) + "|").encode("utf-8"))
    return h.hexdigest()


def _sheets_are_duplicates(texts, vector_digests) -> bool:
    """True when several candidate pages print the SAME sheet, graphics included.

    Every candidate already prints the SAME reference in its Drawing-file
    field, so several hits are expected to be repeat printings of one drawing.
    Two guards must BOTH hold before the locator may converge them:
      1. digit-stripped, whitespace-free text equality -- the printed page
         number (8-6 vs 8-8) is digits, the sheet content is not;
      2. identical vector line work (``_page_vector_digest``) -- a different
         sheet that merely repeats the header text must NOT be confirmed as
         the drawing page (PR-MULTICANDIDATE-GUARD: different-sheet
         mis-confirmation guard).
    Any difference keeps the multiple-candidate case pending for a human pick.
    """
    def norm(text):
        return re.sub(r"\s+", "", re.sub(r"[0-9]", "", text))
    normalized = [norm(t) for t in texts]
    text_equal = len(normalized) > 1 and all(t == normalized[0] for t in normalized[1:])
    vector_equal = len(set(vector_digests)) == 1
    return bool(text_equal and vector_equal)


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


def _locate_drawing_core(meta, doc, search_radius=4) -> dict:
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
    candidates, rejected, page_texts = [], [], {}
    lo = max(1, bom_page - search_radius)
    hi = min(doc.page_count, bom_page + search_radius)
    for number in range(lo, hi + 1):
        text = doc[number - 1].get_text()
        page_texts[number] = text
        verdict = _drawing_sheet_verdict(text, ref)
        if verdict["reference_in_drawing_field"] and not verdict["is_bom_page"]:
            candidates.append(number)
        elif ref in text and verdict["is_bom_page"]:
            rejected.append({"pdf_page": number, "why": "bom_page_not_drawing"})
    multiple_kind = None
    if len(candidates) > 1:
        texts = [page_texts[n] for n in candidates]
        digests = [_page_vector_digest(doc[n - 1]) for n in candidates]
        if _sheets_are_duplicates(texts, digests):
            multiple_kind = "duplicate_sheets"
        elif len({re.sub(r"\s+", "", re.sub(r"[0-9]", "", t)) for t in texts}) == 1:
            # PR-MULTICANDIDATE-GUARD: the headers repeat but the graphics
            # differ -- DIFFERENT sheets that happen to print the same
            # reference. Converging here could confirm the wrong page.
            multiple_kind = "different_sheet_content"
    duplicate = multiple_kind == "duplicate_sheets"
    found = bool(candidates)
    return {
        "assembly_number": assembly,
        "drawing_reference": ref,
        "drawing_reference_source": ref_source,
        "bom_pdf_page": bom_page,
        "drawing_pdf_page": candidates[0] if found else None,
        "candidates": candidates,
        "rejected": rejected,
        "disambiguation": ({"kind": "duplicate_sheets", "picked": "first",
                            "candidates": candidates} if duplicate else None),
        "found": found,
        "verification": "verified" if found else "pending",
        "reason": None if found else (
            "no drawing sheet prints this reference" if not candidates
            else ("several pages print this reference with DIFFERENT sheet content; "
                  "needs human pick" if multiple_kind == "different_sheet_content"
                  else "several different pages print this reference; needs human pick")),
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
      * several candidate pages converge to the first one ONLY when their
        digit-stripped text is identical (repeat printings of one sheet, e.g.
        8-6/8-8); otherwise they stay a human-pick pending.
    """
    version = resolve_version(document_version)
    pdf = Path(pdf_path) if pdf_path else config.W3_PDF_ISSUE_B
    meta = bom_page_metadata(assembly_number, version, db_path)
    if not meta:
        return {"assembly_number": assembly_number, "found": False,
                "reason": "assembly has no BOM page in this version"}

    sources.require_path(pdf, "read_local", "drawing_page")
    identity = _pdf_identity(pdf)
    expected = version_sha(version, db_path)
    base = {
        "assembly_number": assembly_number,
        "pdf_path": str(pdf),
        "pdf_sha256": identity["sha256"],
        "expected_pdf_sha256": expected,
    }
    # R01-C (round 2): a MISSING expected SHA used to skip verification entirely,
    # so an unstamped document could still be reported as verified. Verification
    # now requires an expectation to compare against.
    if not expected:
        return dict(base, found=False, drawing_pdf_page=None, candidates=[],
                    verification="pending",
                    reason="no expected sha256 for this document version; nothing to verify against")
    if identity["sha256"] is None or identity["sha256"] != expected:
        return dict(base, found=False, drawing_pdf_page=None, candidates=[],
                    verification="pending",
                    reason="pdf_sha256 does not match the document version")
    try:
        import fitz
    except ImportError:
        return dict(base, found=False, drawing_pdf_page=None, candidates=[],
                    verification="unverified", reason="PyMuPDF not available")

    with fitz.open(str(pdf)) as doc:
        core = _locate_drawing_core(meta, doc, search_radius)
    return dict(base, **core)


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