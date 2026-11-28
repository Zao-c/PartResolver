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

import json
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
    import re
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


def locate_drawing_page(assembly_number, document_version=None, db_path=None,
                        search_radius=4, pdf_path=None) -> dict:
    """Find the drawing page AND prove which PDF bytes it came from.

    Three things R01-C requires beyond the old version:
      1. the opened file must hash to the version SHA recorded for this document
      2. the reference must match as a WHOLE token, so a decoy sheet with a
         similar number does not win
      3. zero matches or several matches return pending verification, never a
         page number
    """
    version = resolve_version(document_version)
    pdf = Path(pdf_path) if pdf_path else config.W3_PDF_ISSUE_B
    meta = bom_page_metadata(assembly_number, version, db_path)
    if not meta:
        return {"assembly_number": assembly_number, "found": False,
                "reason": "assembly has no BOM page in this version"}
    ref = meta[0]["drawing_reference"]
    bom_page = meta[0]["pdf_page"]

    sources.require_path(pdf, "read_local", "drawing_page")
    identity = _pdf_identity(pdf)
    expected = version_sha(version, db_path)
    base = {
        "assembly_number": assembly_number,
        "drawing_reference": ref,
        "bom_pdf_page": bom_page,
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

    candidates = []
    rejected = []
    with fitz.open(str(pdf)) as doc:
        lo = max(1, bom_page - search_radius)
        hi = min(doc.page_count, bom_page + search_radius)
        for number in range(lo, hi + 1):
            text = doc[number - 1].get_text()
            verdict = _drawing_sheet_verdict(text, ref)
            if verdict["reference_in_drawing_field"] and not verdict["is_bom_page"]:
                candidates.append(number)
            elif ref in text and verdict["is_bom_page"]:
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