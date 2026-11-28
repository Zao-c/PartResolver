# -*- coding: utf-8 -*-
"""ONE place that turns a bom_occurrence row into a candidate + its evidence.

Why this module exists (round-4 rework)
---------------------------------------
Four entry points used to build their own view of the same database row:
search(), full_bom(), replay() and selfcheck() each wrote their own SQL and
their own field mapping. The acceptance found a real consequence:

    "BLANK RIVET 3,2X6" + Pos 340  ->  candidate quantity  16
    the same candidate EVV replayed ->  quantity  50

Both numbers exist in the database: the four rows of that description carry
16 / 50 / 4 / 4, and the description-expansion path inherited the quantity of
whichever W6 row it started from instead of reading the row it was emitting.

The fix is structural, not per-site: a candidate and its evidence are built
TOGETHER, from ONE row, by one function. Anything that wants a candidate calls
records(); there is no second way to construct one.
"""
from __future__ import annotations

import sqlite3

from . import config, evidence

RECORD_FIELDS = (
    "part_number", "description", "assembly_number", "bom_position", "quantity",
    "unit", "configuration_id", "occurrence_id", "evidence_id", "evidence_kind",
    "pdf_page", "printed_page", "pdf_sha256", "document_id", "document_version_id",
)

_ROW_SQL = (
    "SELECT o.occurrence_id, o.part_number, o.description, o.assembly_number, "
    "o.bom_pos, o.quantity, o.unit, o.configuration_id, o.pdf_page, "
    "o.printed_page, e.evidence_id, e.evidence_kind, e.document_id AS ev_document, "
    "e.document_version_id AS ev_version, "
    "e.pdf_page AS ev_page, e.printed_page AS ev_printed, e.pdf_sha256, e.text_raw "
    "FROM bom_occurrence_v o LEFT JOIN bom_evidence_v e "
    "ON e.occurrence_id = o.occurrence_id AND e.document_version_id = o.document_version_id "
    "AND e.document_id = o.document_id AND e.pdf_page = o.pdf_page "
    "WHERE o.document_version_id = ? AND {where} "
    "ORDER BY o.assembly_number, o.bom_pos, o.occurrence_id"
)


def _connect(path=None):
    return sqlite3.connect(config.guarded_uri(path or config.W3_VERSIONS_DB), uri=True)


def _document(conn, version):
    row = conn.execute(
        "SELECT document_id, source_sha256 FROM source_document_version "
        "WHERE document_version_id=?", (version,)).fetchone()
    if row is None:
        return None
    return {"document_id": row[0], "source_sha256": row[1]}


def _to_record(row, doc, include_text=False):
    """The ONLY field mapping from a joined row to a candidate record.

    Every value comes from THIS row. Nothing is inherited from the calling query,
    which is exactly what produced the 16-vs-50 mismatch.
    """
    page = row["ev_page"]
    printed = row["ev_printed"] if row["ev_printed"] is not None else row["printed_page"]
    doc_id = row["ev_document"] if doc and row["ev_document"] == doc["document_id"] else None
    version = row["ev_version"]
    rec = {
        "part_number": row["part_number"],
        "description": row["description"],
        "assembly_number": row["assembly_number"],
        "bom_position": row["bom_pos"],
        "quantity": row["quantity"],
        "unit": row["unit"],
        "configuration_id": row["configuration_id"],
        "occurrence_id": row["occurrence_id"],
        "evidence_id": row["evidence_id"],
        "evidence_kind": row["evidence_kind"],
        "pdf_page": page,
        "printed_page": printed,
        "pdf_sha256": row["pdf_sha256"],
        "document_id": doc_id,
        "document_version_id": version,
        "identity": {
            "document_version_id": version,
            "document_id": doc_id,
            "configuration_id": row["configuration_id"],
            "assembly_number": row["assembly_number"],
            "bom_position": row["bom_pos"],
            "occurrence_id": row["occurrence_id"],
            "evidence_id": row["evidence_id"],
        },
    }
    if include_text:
        rec["text_raw"] = row["text_raw"]
    # Round 4: the record itself knows whether it is citable. Consumers used to
    # re-derive this, which is how two of them drifted apart.
    rec["evidence_completeness"] = evidence_completeness(rec)
    rec["version_binding"] = check_version_binding(
        rec, doc.get("source_sha256") if doc else None)
    return rec


def records(where="1=1", args=(), document_version=None, include_text=False):
    """All candidate records matching a WHERE clause, built the one true way."""
    version = evidence.resolve_version(document_version)
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        doc = _document(conn, version)
        rows = conn.execute(_ROW_SQL.format(where=where),
                            (version,) + tuple(args)).fetchall()
    finally:
        conn.close()
    return [_to_record(r, doc, include_text) for r in rows]


def record_by_occurrence(occurrence_id, document_version=None):
    got = records("o.occurrence_id=?", (occurrence_id,), document_version, True)
    return got[0] if got else None


def record_by_evidence(evidence_id, document_version=None):
    got = records("e.evidence_id=?", (evidence_id,), document_version, True)
    return got[0] if got else None


def records_by_part(part_number, document_version=None, configuration=None):
    where = "o.part_number=?"
    args = [part_number]
    if configuration:
        where += " AND o.configuration_id=?"
        args.append(configuration)
    return records(where, tuple(args), document_version)


def records_by_description(description, document_version=None):
    return records("o.description=?", (description,), document_version)


def records_by_assembly(assembly_number, document_version=None):
    return records("o.assembly_number=?", (assembly_number,), document_version)


def evidence_completeness(record):
    """What a decision-grade evidence set must carry, and what is missing."""
    required = ("document_version_id", "document_id", "occurrence_id",
                "evidence_id", "pdf_page", "pdf_sha256")
    missing = [k for k in required if not record.get(k)]
    return {"required": list(required), "missing": missing, "complete": not missing}


def check_version_binding(record, version_sha):
    """A citation is only valid if its bytes are the version's bytes."""
    if not record.get("pdf_sha256") or not version_sha:
        return {"bound": False, "reason": "missing sha"}
    if record["pdf_sha256"] != version_sha:
        return {"bound": False, "reason": "sha differs from document version",
                "record": record["pdf_sha256"], "version": version_sha}
    return {"bound": True, "reason": None}
