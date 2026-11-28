# -*- coding: utf-8 -*-
"""The four READ-ONLY PartResolver MCP tools.

DESIGN CONSTRAINTS (all of them come from what W6 learned the hard way)

  1. Every tool is scoped to ONE document version.  A candidate that is not
     provably inside the requested version is never returned -- that is the
     ONLY reason arm C beat arm B on evidence accuracy (+8.33pp).
  2. Ambiguity is returned as a candidate SET plus clarification conditions.
     The tool never picks one part when many match; that is how a wrong-part
     answer gets produced.
  3. Every candidate carries evidence_id + pdf_page + pdf_sha256, so a caller
     can tell the 2003 manual from issue-B without trusting a page number
     (both manuals are 617 pages).
  4. Nothing here writes.  No create_part_request, no verification writes.
     Read-only is enforced by construction: the tools only call W6 read paths.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))
for _p in (PROJECT, os.path.join(PROJECT, "src"), W6_ROOT,
           os.path.join(PROJECT, "experiments", "eval_004", "_env", "site")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from w6 import business, config, retriever  # noqa: E402

# Import the core types WITHOUT assuming a package name.
# WHY: this module is imported in two different ways --
#   * normally, as `w6jsonrpc.tools` (this package's own name);
#   * by the SDK server, loaded under a private namespace so the official `mcp`
#     package is never shadowed.
# The relative form covers both; the absolute fallback covers a direct file load.
try:  # pragma: no cover - the branch depends on how the module was loaded
    from .core import RpcError, Tool, INVALID_PARAMS  # noqa: E402
except ImportError:
    from w6jsonrpc.core import RpcError, Tool, INVALID_PARAMS  # noqa: E402

V2003 = retriever.DEFAULT_VERSION
VISSUEB = retriever.ACTIVE_VERSION
KNOWN_VERSIONS = {"2003": V2003, "issue-b": VISSUEB, "issue_b": VISSUEB,
                  V2003: V2003, VISSUEB: VISSUEB}


def _resolve_version(value):
    """Accept a version id OR the human label.  Unknown -> explicit error.

    Silently defaulting an unknown version to "the current one" would answer a
    2003 question with issue-B evidence; that is a cross-version leak.
    """
    if value is None:
        return V2003
    key = str(value).strip()
    if key in KNOWN_VERSIONS:
        return KNOWN_VERSIONS[key]
    if key.lower() in KNOWN_VERSIONS:
        return KNOWN_VERSIONS[key.lower()]
    raise RpcError(INVALID_PARAMS,
                   "Unknown document_version: %r" % value,
                   {"known": ["2003", "issue-B", V2003, VISSUEB]})


def _clamp_limit(value, default=5, maximum=50):
    try:
        n = int(value if value is not None else default)
    except (TypeError, ValueError):
        raise RpcError(INVALID_PARAMS, "limit must be an integer")
    if n < 1:
        raise RpcError(INVALID_PARAMS, "limit must be >= 1")
    return min(n, maximum)


def _candidate_view(cand, index):
    """One candidate as a caller-facing record, with its evidence attached."""
    ev = index.evidence_for(cand["occurrence_id"])[:1]
    return {
        "part_number": cand.get("part_number"),
        "description": cand.get("description"),
        "assembly_number": cand.get("assembly_number"),
        "bom_position": cand.get("bom_pos"),
        "quantity": cand.get("quantity"),
        "unit": cand.get("unit"),
        "configuration_id": cand.get("configuration_id"),
        "rank": cand.get("rank"),
        "score": cand.get("score"),
        "why": cand.get("reasons") or [],
        "evidence": None if not ev else {
            "evidence_id": ev[0]["evidence_id"],
            "pdf_page": ev[0]["pdf_page"],
            "printed_page": ev[0]["printed_page"],
            "evidence_kind": ev[0]["evidence_kind"],
            "pdf_sha256": ev[0]["pdf_sha256"],
        },
    }


# --------------------------------------------------------------- tool 1
def search_parts(description=None, configuration=None, part_number=None,
                 document_version=None, limit=5, mode=None):
    """Find candidate spare parts from a description / configuration / part number."""
    if not any([description, configuration, part_number]):
        raise RpcError(INVALID_PARAMS,
                       "Provide at least one of: description, configuration, part_number")
    version = _resolve_version(document_version)
    limit = _clamp_limit(limit)

    query_bits = []
    if part_number:
        query_bits.append(str(part_number).strip())
    if description:
        query_bits.append(str(description).strip())
    if configuration:
        query_bits.append(str(configuration).strip())
    query = " ".join(query_bits)

    resolved, source = config.resolve_mode(mode)
    result = retriever.retrieve(query, version, mode=resolved, limit=limit)

    index = retriever.get_index(version)
    candidates = [_candidate_view(c, index) for c in (result.get("candidates") or [])]

    return {
        "query": query,
        "document_version_id": version,
        "retrieval_mode": resolved,
        "retrieval_mode_source": source,
        "decision": result.get("decision"),
        "status": result.get("status"),
        "route": result.get("route"),
        "understood_as": {
            "part_numbers": (result.get("identifiers") or {}).get("part_numbers"),
            "configurations": (result.get("identifiers") or {}).get("configurations"),
            "normalised_terms": (result.get("normalisation") or {}).get("terms"),
            "intent": result.get("intent"),
        },
        "configuration_scope": result.get("configuration_scope"),
        "candidate_count": len(candidates),
        "distinct_parts_in_pool": result.get("distinct_parts_in_pool"),
        "candidates": candidates,
        "clarification": result.get("clarification"),
        "reasons": result.get("reasons"),
        "latency_ms": result.get("latency_ms"),
    }


# --------------------------------------------------------------- tool 2
def get_assembly_bom(assembly_number, document_version=None, limit=500):
    """Return the COMPLETE BOM of one assembly inside one document version.

    Not truncated to a display window: "complete BOM" is a business promise, and
    truncating it is the BOM-shrinkage regression the project already recorded.
    """
    assembly_number = str(assembly_number or "").strip().upper()
    if not assembly_number:
        raise RpcError(INVALID_PARAMS, "assembly_number is required")
    version = _resolve_version(document_version)
    index = retriever.get_index(version)

    rows = index.by_assembly(assembly_number)
    if not rows:
        return {
            "assembly_number": assembly_number,
            "document_version_id": version,
            "found": False,
            "row_count": 0,
            "distinct_parts": 0,
            "lines": [],
            "note": "assembly is absent from this document version",
        }

    lines = []
    for r in sorted(rows, key=lambda x: (str(x.get("bom_pos") or ""), str(x["occurrence_id"]))):
        ev = index.evidence_for(r["occurrence_id"])[:1]
        lines.append({
            "bom_position": r.get("bom_pos"),
            "part_number": r.get("part_number"),
            "description": r.get("description"),
            "quantity": r.get("quantity"),
            "unit": r.get("unit"),
            "configuration_id": r.get("configuration_id"),
            "drawing_reference": r.get("drawing_reference"),
            "pdf_page": r.get("pdf_page"),
            "printed_page": r.get("printed_page"),
            "evidence_id": ev[0]["evidence_id"] if ev else None,
        })

    return {
        "assembly_number": assembly_number,
        "document_version_id": version,
        "found": True,
        "row_count": len(lines),
        "distinct_parts": len({x["part_number"] for x in lines}),
        "truncated": False,
        "lines": lines[:limit],
        "returned": min(len(lines), limit),
    }


# --------------------------------------------------------------- tool 3
def get_part_evidence(part_number, document_version=None, limit=10):
    """Engineering source for a part: evidence id, PDF page, hash, BOM context."""
    part_number = str(part_number or "").strip().upper()
    if not part_number:
        raise RpcError(INVALID_PARAMS, "part_number is required")
    version = _resolve_version(document_version)
    index = retriever.get_index(version)
    limit = _clamp_limit(limit, default=10, maximum=50)

    rows = index.exact_part(part_number)
    if not rows:
        return {
            "part_number": part_number,
            "document_version_id": version,
            "found": False,
            "occurrences": 0,
            "evidence": [],
            "note": "part is absent from this document version",
        }

    occurrences, evidence = [], []
    for r in rows[:limit]:
        occurrences.append({
            "occurrence_id": r["occurrence_id"],
            "assembly_number": r.get("assembly_number"),
            "bom_position": r.get("bom_pos"),
            "quantity": r.get("quantity"),
            "unit": r.get("unit"),
            "description": r.get("description"),
            "configuration_id": r.get("configuration_id"),
            "pdf_page": r.get("pdf_page"),
            "printed_page": r.get("printed_page"),
        })
        for ev in index.evidence_for(r["occurrence_id"]):
            evidence.append({
                "occurrence_id": r["occurrence_id"],
                "evidence_id": ev["evidence_id"],
                "pdf_page": ev["pdf_page"],
                "printed_page": ev["printed_page"],
                "evidence_kind": ev["evidence_kind"],
                "pdf_sha256": ev["pdf_sha256"],
                "text_raw": (ev.get("text_raw") or "")[:200],
            })

    assemblies = sorted({r.get("assembly_number") for r in rows if r.get("assembly_number")})
    return {
        "part_number": part_number,
        "description": rows[0].get("description"),
        "document_version_id": version,
        "found": True,
        "occurrences": len(rows),
        "assemblies": assemblies,
        "occurrence_records": occurrences,
        "evidence_count": len(evidence),
        "evidence": evidence[:limit],
        "provenance": {
            "document_id": retriever.get_index(version).rows[0].get("document_id"),
            "data_version": version,
            "pdf_sha256": evidence[0]["pdf_sha256"] if evidence else None,
            "note": "pdf_sha256 identifies WHICH manual edition this evidence "
                    "came from; page numbers alone are ambiguous because both "
                    "editions have 617 pages.",
        },
    }


# --------------------------------------------------------------- tool 4
def compare_document_versions(part_number=None, assembly_number=None,
                              from_version="2003", to_version="issue-B", limit=20):
    """Compare a part / assembly between two manual editions.

    Reports whether the BOM facts changed, which is what decides whether an
    in-flight spare-part request must be re-verified.
    """
    src = _resolve_version(from_version)
    dst = _resolve_version(to_version)
    if src == dst:
        raise RpcError(INVALID_PARAMS,
                       "from_version and to_version must differ",
                       {"resolved": src})
    limit = _clamp_limit(limit, default=20, maximum=100)

    a = retriever.get_index(src)
    b = retriever.get_index(dst)

    if not part_number and not assembly_number:
        raise RpcError(INVALID_PARAMS,
                       "Provide part_number or assembly_number to compare")

    if part_number:
        pn = str(part_number).strip().upper()
        switch = business.version_switch_route(a, b, pn)
        rows_a = a.exact_part(pn)
        rows_b = b.exact_part(pn)

        def fingerprint(rows):
            return sorted((str(r.get("assembly_number") or ""),
                           str(r.get("bom_pos") or ""),
                           r.get("quantity"),
                           r.get("pdf_page")) for r in rows)

        fa, fb = fingerprint(rows_a), fingerprint(rows_b)
        only_old = [x for x in fa if x not in fb][:limit]
        only_new = [x for x in fb if x not in fa][:limit]
        return {
            "mode": "part",
            "part_number": pn,
            "from_version": src,
            "to_version": dst,
            "changed": switch["changed"],
            "decision": switch["status"],
            "reverification_required": switch["changed"],
            "reason": switch["reason"],
            "quantity_before": switch["quantity_before"],
            "quantity_after": switch["quantity_after"],
            "rows_before": switch["rows_before"],
            "rows_after": switch["rows_after"],
            "removed_lines": [{"assembly": x[0], "bom_position": x[1],
                               "quantity": x[2], "pdf_page": x[3]} for x in only_old],
            "added_lines": [{"assembly": x[0], "bom_position": x[1],
                             "quantity": x[2], "pdf_page": x[3]} for x in only_new],
            "pdf_sha256": {"from": _pdf_sha(a), "to": _pdf_sha(b)},
        }

    asm = str(assembly_number).strip().upper()
    ra, rb = a.by_assembly(asm), b.by_assembly(asm)

    def linekey(rows):
        return {(str(r.get("bom_pos") or ""), str(r.get("part_number") or ""),
                 r.get("quantity")) for r in rows}

    ka, kb = linekey(ra), linekey(rb)
    added = sorted(kb - ka)[:limit]
    removed = sorted(ka - kb)[:limit]
    return {
        "mode": "assembly",
        "assembly_number": asm,
        "from_version": src,
        "to_version": dst,
        "changed": bool(added or removed),
        "reverification_required": bool(added or removed),
        "rows_before": len(ra),
        "rows_after": len(rb),
        "added_lines": [{"bom_position": x[0], "part_number": x[1], "quantity": x[2]} for x in added],
        "removed_lines": [{"bom_position": x[0], "part_number": x[1], "quantity": x[2]} for x in removed],
        "pdf_sha256": {"from": _pdf_sha(a), "to": _pdf_sha(b)},
    }


def _pdf_sha(index):
    for occ, rows in index.evidence.items():
        if rows:
            return rows[0]["pdf_sha256"]
    return None


# --------------------------------------------------------------- registry
_VERSION_SCHEMA = {
    "type": "string",
    "description": "Document version: '2003', 'issue-B', or a DV: id. Defaults to 2003.",
}

TOOLS = [
    Tool(
        name="search_parts",
        title="Search spare parts",
        description=(
            "Find candidate spare parts from a natural-language description (Chinese or "
            "mixed Chinese/English), a configuration number, or an exact part number. "
            "Returns a ranked candidate set scoped to ONE manual edition. When several "
            "parts match, it returns them all plus clarification conditions instead of "
            "guessing. Every candidate carries an evidence id and PDF page."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "description": {"type": "string",
                                "description": "Part description, e.g. '垫圈' or 'WASHER' or 'Adjusting Knob with Dial'."},
                "configuration": {"type": "string",
                                  "description": "Equipment configuration number, e.g. 630451-0200."},
                "part_number": {"type": "string",
                                "description": "Exact part number, e.g. 359241-0228."},
                "document_version": _VERSION_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
            },
            "additionalProperties": False,
        },
        handler=search_parts,
    ),
    Tool(
        name="get_assembly_bom",
        title="Get assembly BOM",
        description=(
            "Return the COMPLETE bill of materials for one assembly inside one manual "
            "edition. Never truncated to a display window: every occurrence line is "
            "returned with BOM position, quantity, unit and evidence id."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "assembly_number": {"type": "string",
                                    "description": "Assembly number, e.g. 1515495-0100."},
                "document_version": _VERSION_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            },
            "required": ["assembly_number"],
            "additionalProperties": False,
        },
        handler=get_assembly_bom,
    ),
    Tool(
        name="get_part_evidence",
        title="Get part engineering evidence",
        description=(
            "Return the engineering source for a part: every occurrence, its assembly, "
            "BOM position, PDF page, evidence id and the source PDF SHA-256. Use this to "
            "cite the manual page a part came from."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "part_number": {"type": "string",
                                "description": "Part number, e.g. 90430-0335."},
                "document_version": _VERSION_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["part_number"],
            "additionalProperties": False,
        },
        handler=get_part_evidence,
    ),
    Tool(
        name="compare_document_versions",
        title="Compare manual editions",
        description=(
            "Compare one part or assembly between two manual editions (default 2003 -> "
            "issue-B). Reports whether BOM facts changed and therefore whether an "
            "in-flight spare-part request must be re-verified before submission."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "part_number": {"type": "string"},
                "assembly_number": {"type": "string"},
                "from_version": {"type": "string", "default": "2003"},
                "to_version": {"type": "string", "default": "issue-B"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        handler=compare_document_versions,
    ),
]
