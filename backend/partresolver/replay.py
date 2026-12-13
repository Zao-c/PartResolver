# -*- coding: utf-8 -*-
"""W3 replay with identity discipline (R02-C rework).

Three defects fixed here:

  1. Candidates used to put occurrence_id into the field named evidence_id, so the
     id a caller was given could not be replayed (not_found). Occurrence and
     evidence ids are now separate fields everywhere.
  2. replay_occurrence picked occurrences[0] with no ambiguity check, so a part
     with three positions silently produced one answer with status=ok.
  3. A requested page did not SELECT anything: the code took the first row and
     then reported page_matches_request=false.

Selection order is: position -> page -> unique occurrence. Ambiguity is a
first-class result, never a silent pick.
"""
from __future__ import annotations

import sqlite3

from . import bom, config, evidence, relations


def _replay_row(row, version, version_row, checks):
    return {
        "status": "ok",
        "document_id": version_row["document_id"] if version_row else None,
        "document_version_id": version,
        "document_sha256": version_row["source_sha256"] if version_row else None,
        "part_number": row["part_number"],
        "assembly_number": row["assembly_number"],
        "bom_position": row["bom_pos"],
        "quantity": row["quantity"],
        "unit": row["unit"],
        "occurrence_id": row["occurrence_id"],
        "evidence_id": row["evidence_id"],
        "evidence_kind": row["evidence_kind"],
        "pdf_page": row["pdf_page"],
        "printed_page": row["printed_page"],
        "pdf_sha256": row["pdf_sha256"],
        "text_raw": row["text_raw"],
        "checks": checks,
        "all_checks_passed": all(v for v in checks.values() if v is not None),
    }


def _records_for(part_number, version, configuration=None):
    """Replay reads the SAME record builder the search path uses."""
    return bom.records_by_part(part_number, version, configuration)


def _rows_for(part_number, version):
    conn = sqlite3.connect(config.guarded_uri(config.W3_VERSIONS_DB), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        version_row = conn.execute(
            "SELECT document_id, source_sha256 FROM source_document_version "
            "WHERE document_version_id=?", (version,)
        ).fetchone()
        rows = conn.execute(
            "SELECT o.occurrence_id, o.part_number, o.assembly_number, o.bom_pos, "
            "o.quantity, o.unit, o.configuration_id, o.pdf_page, "
            "e.evidence_id, e.evidence_kind, e.pdf_page AS ev_page, "
            "e.printed_page, e.pdf_sha256, e.text_raw "
            "FROM bom_occurrence_v o LEFT JOIN bom_evidence_v e "
            "ON e.occurrence_id = o.occurrence_id "
            "WHERE o.document_version_id=? AND o.part_number=? "
            "ORDER BY o.assembly_number, o.bom_pos",
            (version, part_number),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows], (dict(version_row) if version_row else None)


def replay_occurrence(part_number, document_version=None, configuration=None,
                      pdf_page=None, bom_position=None):
    """Replay ONE occurrence, or say why it cannot be narrowed to one."""
    version = evidence.resolve_version(document_version)
    part = str(part_number or "").strip().upper()
    rows, version_row = _rows_for(part, version)

    # R02-C (round 2): this line used to be a no-op ("if True"), so replaying a
    # fake configuration returned ok. A configuration is a real filter.
    if configuration:
        cfg = str(configuration).strip()
        exists = relations.version_for_configuration(cfg, version)["known"]
        if not exists:
            return {"status": "unknown_configuration", "part_number": part,
                    "document_version_id": version,
                    "requested_configuration": cfg,
                    "reason": "requested configuration is absent from this version"}
        rows = [r for r in rows if r.get("configuration_id") == cfg]

    if not rows:
        return {"status": "not_found", "part_number": part,
                "document_version_id": version,
                "reason": "part is absent from this document version"}

    identities = sorted({(r["assembly_number"], r["bom_pos"]) for r in rows})

    # --- selection 1: explicit position -----------------------------------
    if bom_position:
        picked = [r for r in rows if str(r["bom_pos"]).upper() == str(bom_position).upper()]
        if not picked:
            return {"status": "not_found", "part_number": part,
                    "document_version_id": version,
                    "requested_position": bom_position,
                    "available_positions": [p for _, p in identities],
                    "reason": "requested position does not exist for this part"}
        rows = picked

    # --- selection 2: explicit page ---------------------------------------
    if pdf_page is not None:
        picked = [r for r in rows
                  if r["ev_page"] == pdf_page or r["pdf_page"] == pdf_page]
        if not picked:
            return {"status": "not_found", "part_number": part,
                    "document_version_id": version,
                    "requested_page": pdf_page,
                    "available_pages": sorted({r["ev_page"] or r["pdf_page"] for r in rows}),
                    "reason": "requested page does not carry an occurrence of this part"}
        rows = picked

    if len(rows) > 1:
        return {
            "status": "ambiguous",
            "part_number": part,
            "document_version_id": version,
            "occurrences": len(rows),
            "positions": [{"assembly_number": r["assembly_number"],
                           "bom_position": r["bom_pos"],
                           "pdf_page": r["ev_page"] or r["pdf_page"]} for r in rows],
            "policy": "multiple_occurrences_never_silently_picked",
            "reason": "this part has several occurrences; pass bom_position or pdf_page",
        }

    row = rows[0]
    checks = {
        "version_exists": version_row is not None,
        "sha_matches_version": (version_row is not None
                                and row["pdf_sha256"] == version_row["source_sha256"]),
        "page_matches_request": (None if pdf_page is None
                                 else (row["ev_page"] or row["pdf_page"]) == pdf_page),
        "position_matches_request": (None if bom_position is None
                                     else str(row["bom_pos"]).upper() == str(bom_position).upper()),
        "evidence_present": row["evidence_id"] is not None,
    }
    out = _replay_row(row, version, version_row, checks)
    try:
        out["drawing"] = evidence.locate_drawing_page(row["assembly_number"], version)
    except Exception as exc:  # pragma: no cover
        out["drawing"] = {"found": False, "reason": repr(exc)}
    # R02-C (round 3): "the index replay passed" and "the physical drawing was
    # verified" are different claims. Reporting all_checks_passed=true while the
    # physical check failed conflated them.
    physical = out["drawing"] or {}
    out["index_replay_passed"] = out["all_checks_passed"]
    out["physical_verification"] = {
        "verified": physical.get("verification") == "verified" and physical.get("found") is True,
        "status": physical.get("verification"),
        "reason": physical.get("reason"),
    }
    out["all_checks_passed"] = bool(out["index_replay_passed"]
                                    and out["physical_verification"]["verified"])
    return out


def replay_by_evidence(evidence_id, document_version=None):
    """Replay a citation. Accepts an EVV id; an OCCV id is reported as a misuse.

    Round 4: reads through bom.record_by_evidence so the fields are the SAME
    objects the search and BOM paths emit, and reports the same evidence
    completeness / version binding contract.
    """
    version = evidence.resolve_version(document_version)
    ident = str(evidence_id or "").strip()
    if ident.startswith("OCCV:"):
        return {"status": "wrong_id_kind", "evidence_id": ident,
                "document_version_id": version,
                "reason": "this is an occurrence id, not an evidence id",
                "hint": "use replay_occurrence(...) or pass the EVV id"}

    rec = bom.record_by_evidence(ident, version)
    if rec is None:
        return {"status": "not_found", "evidence_id": ident,
                "document_version_id": version}

    version_sha = evidence.version_sha(version)
    checks = {
        "version_exists": rec["document_id"] is not None,
        "sha_matches_version": bool(rec["pdf_sha256"]) and rec["pdf_sha256"] == version_sha,
        "page_matches_request": None,
        "position_matches_request": None,
        "evidence_present": rec["evidence_id"] is not None,
    }
    out = dict(rec)
    out.update({
        "status": "ok",
        "checks": checks,
        "evidence_completeness": bom.evidence_completeness(rec),
        "version_binding": bom.check_version_binding(rec, version_sha),
    })
    out["index_replay_passed"] = all(v for v in checks.values() if v is not None)
    try:
        drawing = evidence.locate_drawing_page(rec["assembly_number"], version)
    except Exception as exc:  # pragma: no cover
        drawing = {"found": False, "reason": repr(exc)}
    out["drawing"] = drawing
    out["physical_verification"] = {
        "verified": drawing.get("verification") == "verified" and drawing.get("found") is True,
        "status": drawing.get("verification"),
        "reason": drawing.get("reason"),
    }
    out["all_checks_passed"] = bool(out["index_replay_passed"]
                                    and out["physical_verification"]["verified"])
    return out
