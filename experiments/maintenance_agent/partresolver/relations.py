# -*- coding: utf-8 -*-
"""M21: the queryable relation graph equipment -> configuration -> version ->
assembly -> BOM occurrence.

Why build this at all
---------------------
R01 answered "where is part X in version V". R02 has to answer the harder
question: *is this the right part for THIS machine at THIS time*, and be able to
explain why. That needs relations the flat W6 index does not carry:

  equipment instance  --(bound_at interval)-->  configuration
  configuration       --(present in)-->          document version
  document version     --(contains)-->           assembly
  assembly            --(has)-->                 BOM occurrence (part, pos, qty)

Two facts discovered while building it, both measured (see the round report):

  1. Only ONE configuration (630451-0200) exists in either document version.
     So "compare two valid configurations" cannot be demonstrated on this data;
     what CAN be demonstrated is order-independence of claims about a known and
     an unknown configuration.

  2. An assembly number can ALSO be a part number: 1349775-0101 is an assembly
     with 35 BOM rows and a part with 1 row at position A051, page 477. A resolver
     that tries part numbers first will answer the assembly question with that
     one unrelated row and call it "answer".

Read-only: every query goes through config.readonly_uri().
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from . import config, evidence


class RelationError(RuntimeError):
    pass


def _connect(db_path=None):
    # R01-A: authorise before opening (deny-by-default, zero I/O on denial).
    conn = sqlite3.connect(config.guarded_uri(db_path or config.W3_VERSIONS_DB), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------- catalogue
def configurations(document_version=None, db_path=None) -> list:
    version = evidence.resolve_version(document_version) if document_version else None
    conn = _connect(db_path)
    try:
        if version:
            rows = conn.execute(
                "SELECT DISTINCT configuration_id FROM bom_occurrence_v "
                "WHERE document_version_id=? ORDER BY configuration_id", (version,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT configuration_id FROM bom_occurrence_v "
                "ORDER BY configuration_id"
            ).fetchall()
        return [r["configuration_id"] for r in rows if r["configuration_id"]]
    finally:
        conn.close()


def version_for_configuration(configuration_id, document_version=None, db_path=None) -> dict:
    """Which versions actually contain this configuration.

    This is the relation that makes the config guard honest: a configuration is
    only "known" if it appears in the version being queried.
    """
    version = evidence.resolve_version(document_version) if document_version else None
    conn = _connect(db_path)
    try:
        params = [configuration_id]
        sql = ("SELECT document_version_id, COUNT(*) AS rows FROM bom_occurrence_v "
               "WHERE configuration_id=?")
        if version:
            sql += " AND document_version_id=?"
            params.append(version)
        sql += " GROUP BY document_version_id ORDER BY document_version_id"
        found = {r["document_version_id"]: r["rows"] for r in conn.execute(sql, params).fetchall()}
        return {
            "configuration_id": configuration_id,
            "queried_version": version,
            "present_in": found,
            "known": bool(found),
        }
    finally:
        conn.close()


def assemblies_in_configuration(configuration_id, document_version=None, db_path=None) -> list:
    version = evidence.resolve_version(document_version)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT assembly_number, COUNT(*) AS rows FROM bom_occurrence_v "
            "WHERE document_version_id=? AND configuration_id=? "
            "GROUP BY assembly_number ORDER BY assembly_number",
            (version, configuration_id),
        ).fetchall()
        return [{"assembly_number": r["assembly_number"], "rows": r["rows"]} for r in rows]
    finally:
        conn.close()


def assembly_links(configuration_id, document_version=None, db_path=None) -> list:
    """Direct BOM references to another indexed assembly in the same scope."""
    version = evidence.resolve_version(document_version)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """SELECT o.assembly_number AS parent_id, o.part_number AS assembly_number,
                      o.occurrence_id AS node_id, o.bom_pos AS position, e.pdf_page,
                      e.evidence_id, e.document_version_id, e.document_id
               FROM bom_occurrence_v o
               JOIN bom_evidence_v e ON e.occurrence_id=o.occurrence_id
                    AND e.document_version_id=o.document_version_id
                    AND e.document_id=o.document_id AND e.pdf_page=o.pdf_page
               JOIN source_document_version v ON v.document_version_id=e.document_version_id
                    AND v.source_sha256=e.pdf_sha256
               WHERE o.document_version_id=? AND o.configuration_id=?
                 AND e.evidence_kind='bom_row'
                 AND EXISTS (
                     SELECT 1 FROM bom_occurrence_v child
                     WHERE child.document_version_id=o.document_version_id
                       AND child.configuration_id=o.configuration_id
                       AND child.assembly_number=o.part_number
                 )
               ORDER BY o.assembly_number, o.pdf_page, o.row_ordinal, o.occurrence_id""",
            (version, configuration_id),
        )
        return [dict(row, source="bom_row_exact_part_number") for row in rows]
    finally:
        conn.close()


def occurrences_by_description(description, document_version=None, db_path=None) -> list:
    """Every physical occurrence that carries this description.

    W6's exact_description route collapses them to one row. R02-B needs the real
    records so cross-assembly duplicates stay visible.
    """
    version = evidence.resolve_version(document_version)
    text = str(description or "").strip()
    if not text:
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT occurrence_id, part_number, assembly_number, bom_pos, quantity,"
            " unit, configuration_id, pdf_page FROM bom_occurrence_v"
            " WHERE document_version_id=? AND description=? "
            "ORDER BY assembly_number, bom_pos, occurrence_id",
            (version, text),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def resolve_identifier(value, document_version=None, db_path=None) -> dict:
    """Is this token an assembly, a part number, or BOTH?

    Returning "both" is the whole point: the caller must not pick one silently.
    """
    version = evidence.resolve_version(document_version)
    token = str(value or "").strip().upper()
    conn = _connect(db_path)
    try:
        assy = conn.execute(
            "SELECT COUNT(*) FROM bom_occurrence_v WHERE document_version_id=? "
            "AND assembly_number=?", (version, token)
        ).fetchone()[0]
        part = conn.execute(
            "SELECT COUNT(*) FROM bom_occurrence_v WHERE document_version_id=? "
            "AND part_number=?", (version, token)
        ).fetchone()[0]
    finally:
        conn.close()

    kinds = []
    if assy:
        kinds.append("assembly")
    if part:
        kinds.append("part_number")
    return {
        "token": token,
        "document_version_id": version,
        "assembly_rows": assy,
        "part_rows": part,
        "kinds": kinds,
        "ambiguous": len(kinds) > 1,
        "note": ("token names both an assembly and a part number; resolving it as a "
                 "part number first answers a different question"
                 if len(kinds) > 1 else None),
    }


# ------------------------------------------------------- equipment binding
def equipment_instance(instance_id, configuration_id, bound_from=None, bound_to=None,
                       synthetic=True, confirmed_by=None) -> dict:
    """An equipment instance with a time-bounded configuration binding.

    Structured as data so R03 can persist it unchanged; R02 keeps it in memory
    because this round still has no database of its own.
    """
    return {
        "instance_id": instance_id,
        "synthetic": synthetic,
        "model": "A1",
        "bindings": [{
            "configuration_id": configuration_id,
            "from": bound_from or "2026-01-01T00:00:00+00:00",
            "to": bound_to,
            "source": "synthetic_demo_binding",
            "confirmed_by": confirmed_by,
            "confirmed_at": None if confirmed_by is None else _now(),
        }],
    }


def binding_at(instance, when=None) -> dict:
    """Resolve the single valid binding at an instant.

    "At most one valid binding per instant" is enforced here rather than trusted:
    if two bindings cover the instant, that is a conflict the caller must see.
    """
    when = when or _now()
    moment = datetime.fromisoformat(when) if isinstance(when, str) else when
    # P2-1: mixing naive and aware datetimes raised TypeError deep inside the
    # comparison. Decide the convention explicitly instead of guessing local time.
    if isinstance(moment, datetime) and moment.tzinfo is None:
        raise ValueError(
            "timezone required: binding_at() compares against UTC stamps; "
            "pass an aware datetime or an ISO string with an offset"
        )
    if moment.tzinfo is None:  # pragma: no cover - defensive
        raise ValueError("timezone required")
    hits = []
    for b in instance.get("bindings") or []:
        start = datetime.fromisoformat(b["from"])
        end = datetime.fromisoformat(b["to"]) if b.get("to") else None
        if start <= moment and (end is None or moment < end):
            hits.append(b)
    if len(hits) > 1:
        return {"status": "conflict", "at": when, "bindings": hits,
                "note": "more than one configuration binding is valid at this instant"}
    if not hits:
        return {"status": "no_binding", "at": when, "bindings": [],
                "note": "no configuration binding covers this instant"}
    return {"status": "ok", "at": when, "binding": hits[0]}
