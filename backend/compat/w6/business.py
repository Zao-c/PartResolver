# -*- coding: utf-8 -*-
"""Business rules that sit ON TOP of retrieval, kept separate for audit.

Two rules live here because they are business questions, not retrieval ones:

  1. exact_description_route  -- a user quotes the printed part name
     ("Screw Iso4029 M6X10 A4").  That is a controlled string from the manual,
     so it should be resolved by containment on the frozen description column,
     not by fuzzy BM25.  If more than one part matches, the answer is a
     clarification, never a silent pick.

  2. version_switch_route -- "manual changed from 2003 to issue-B, do I still
     need re-verification?"  The answer depends on whether the quantity/BOM row
     actually changed between the two frozen versions.  Changed -> the request
     cannot be submitted directly (clarify/re-verify).  Unchanged -> answer.

Neither rule may invent a part: both start from the frozen index and only ever
report rows that exist in the requested version.
"""
from __future__ import annotations

import re

_SUFFIX = re.compile(r"[,\s]+$")


def _clean(value):
    return _SUFFIX.sub("", str(value or "").strip()).upper()


_STOP = {"THE", "AND", "FOR", "WITH", "WHAT", "WHICH", "HOW", "MANY", "PART",
         "NUMBER", "PLEASE", "FIND", "MACHINE", "IS", "OF", "A", "AN"}


def extract_english_phrase(text):
    """Pull the longest English run out of a mixed query.

    A Chinese user often pastes the printed English name mid-sentence:
    '有一个零件叫 Adjusting Knob with Dial，料号是多少？'.  Retrieval on tokens
    alone would match 'KNOB' and 'DIAL' separately and rank noise above it, so
    the run itself is treated as a phrase candidate.
    """
    runs = re.findall(r"[A-Za-z][A-Za-z0-9 ,./\-]{6,}", str(text or ""))
    best = ""
    for run in runs:
        cleaned = re.sub(r"\s+", " ", run).strip(" ,.-")
        words = [w for w in cleaned.split() if w.upper() not in _STOP]
        if len(words) >= 2 and len(" ".join(words)) > len(best):
            best = " ".join(words)
    return best


def exact_description_route(index, phrase, limit=5):
    """Containment lookup for a quoted printed name.  Version-scoped by index."""
    needle = _clean(phrase)
    if len(needle) < 3:
        return None
    rows = [r for r in index.rows if needle in _clean(r.get("description"))]
    if not rows:
        # fall back to token containment: every token of the phrase must appear
        toks = [t for t in needle.split() if len(t) > 1]
        if toks:
            rows = [r for r in index.rows
                    if all(t in _clean(r.get("description")) for t in toks)]
    if not rows:
        return None
    parts = {}
    for r in rows:
        parts.setdefault(r["part_number"], []).append(r)
    cands = []
    for pn, rs in sorted(parts.items()):
        r = rs[0]
        cands.append({
            "occurrence_id": r["occurrence_id"], "part_number": pn,
            "description": r["description"], "assembly_number": r["assembly_number"],
            "bom_pos": r["bom_pos"], "quantity": r["quantity"], "unit": r["unit"],
            "pdf_page": r["pdf_page"], "printed_page": r["printed_page"],
            "drawing_reference": r["drawing_reference"],
            "configuration_id": r["configuration_id"],
            "score": 1.0, "base_score": 1.0, "matched_terms": [needle],
            "reasons": ["exact_description_containment", "version_scoped"],
            "occurrence_count": len(rs),
        })
    cands.sort(key=lambda c: (-c["occurrence_count"], c["part_number"]))
    for i, c in enumerate(cands, 1):
        c["rank"] = i
    return cands[:limit]


def version_switch_route(index_a, index_b, part_number, limit=5):
    """Compare one part's BOM rows between two frozen versions.

    Returns a dict with status 'answer' (no change) or 'clarify' (changed and
    therefore requires re-verification), plus the before/after quantities.
    """
    pn = str(part_number or "").strip().upper()
    before = index_a.exact_part(pn)
    after = index_b.exact_part(pn)
    if not before and not after:
        return {"status": "not_found_in_version", "part_number": pn,
                "reason": "part_absent_from_both_versions", "candidates": []}
    def sig(rows):
        return sorted((str(r.get("assembly_number") or ""), str(r.get("bom_pos") or ""),
                       r.get("quantity"), r.get("pdf_page")) for r in rows)
    changed = sig(before) != sig(after)
    q_before = sorted({r.get("quantity") for r in before})
    q_after = sorted({r.get("quantity") for r in after})
    return {
        "status": "clarify" if changed else "answer",
        "part_number": pn,
        "changed": changed,
        "quantity_before": q_before,
        "quantity_after": q_after,
        "rows_before": len(before),
        "rows_after": len(after),
        "reason": "bom_rows_changed_between_versions" if changed
                  else "bom_rows_identical_between_versions",
        "policy": ("reverification_required" if changed else "no_reverification_required"),
    }
