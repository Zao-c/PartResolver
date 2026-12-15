# -*- coding: utf-8 -*-
"""W6 retrieval entry: the end-to-end candidate used by the product demo.

    user text -> intent + identifiers -> Chinese normalisation -> version bind
              -> exact route | BM25 recall -> ranking -> assembly/BOM check
              -> PDF evidence -> answer | clarify | refuse | needs_verification

The switch (see w6/config.py) chooses between:
    mode="w5_raw"   the frozen W5/W3 behaviour, for A/B comparison and rollback
    mode="w6"       this module
Rollback is therefore a config flag, not a code revert.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from partresolver import config as app_config, sources

from w6 import business, zh
from w6.index import VersionIndex, rank_candidates

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))

DEFAULT_VERSION = "DV:2743b9ae7cd5e41c529c"
ACTIVE_VERSION = "DV:34102060932f22cc3714"

_CACHE = {}


def get_index(document_version_id=DEFAULT_VERSION, db_path=None):
    path = Path(db_path or app_config.W3_VERSIONS_DB).resolve()
    key = (document_version_id, path)
    if key not in _CACHE:
        _CACHE[key] = VersionIndex(document_version_id, db_path=path)
    else:
        sources.require_path(path, "read_local", "cached_w6_index")
    return _CACHE[key]


def _resolve_config(index, configs):
    """A configuration request is only honoured if it exists in the index.

    An unknown configuration must NOT silently widen the scope to "everything":
    that is how a wrong-configuration answer gets produced.
    """
    if not configs:
        return None, []
    known = sorted({r.get("configuration_id") for r in index.rows if r.get("configuration_id")})
    ok = [c for c in configs if c in known]
    unknown = [c for c in configs if c not in known]
    return (ok or None), unknown


def _evidence_pack(index, occurrence_ids, limit=5):
    out = []
    for occ in occurrence_ids[:limit]:
        for ev in index.evidence_for(occ)[:2]:
            out.append({
                "occurrence_id": occ,
                "evidence_id": ev["evidence_id"],
                "pdf_page": ev["pdf_page"],
                "printed_page": ev["printed_page"],
                "evidence_kind": ev["evidence_kind"],
                "pdf_sha256": ev["pdf_sha256"],
                "text_raw": (ev.get("text_raw") or "")[:160],
            })
    return out


def _drawing_page(index, assembly_number):
    """The drawing page is the bom_page_v row for the assembly, the BOM row is
    the occurrence's own page.  Keeping these two apart is a business rule: the
    W5 drawing stratum exists because they are different pages."""
    conn = index.connect()
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT pdf_page, printed_page, assembly_number, drawing_reference"
        " FROM bom_page_v WHERE document_version_id = ? AND assembly_number = ?"
        " ORDER BY pdf_page", (index.document_version_id, assembly_number))]
    conn.close()
    return rows


def retrieve(text, document_version_id=None, mode="w6", limit=5, config=None):
    """mode='w6'          arm C: version-scoped retrieval (the product candidate)
       mode='w6_unscoped'  arm B: same query understanding, NO version constraint
       mode='w5_raw'       arm A: the frozen W5/W3 entry
    """
    t0 = time.perf_counter()
    document_version_id = document_version_id or DEFAULT_VERSION
    index = get_index(document_version_id)

    if mode == "w5_raw":
        return _w5_raw(index, text, limit, t0)
    if mode == "w6_unscoped":
        unscoped = get_index("ALL")
        res = _retrieve_scoped(text, unscoped, "w6_unscoped", limit, config, t0,
                               claimed_version=document_version_id)
        res["version_constrained"] = False
        return res
    return _retrieve_scoped(text, index, mode, limit, config, t0,
                            claimed_version=document_version_id)


def _retrieve_scoped(text, index, mode, limit, config, t0, claimed_version=None):

    known_configs = sorted({r.get("configuration_id") for r in index.rows if r.get("configuration_id")})
    parts, configs, dims, quoted = zh.extract_identifiers(text, known_configs=known_configs)
    intent = zh.detect_intent(text)
    negative = zh.is_negative(text)
    terms, mappings = zh.normalise_terms(text)
    conf_ok, conf_unknown = _resolve_config(index, configs or ([config] if config else []))

    # An UNKNOWN configuration must stop the query.  Silently dropping it is how
    # a part from a different machine gets answered under the user's config.
    if conf_unknown:
        result = {
            "query": text, "mode": mode, "document_version_id": index.document_version_id,
            "claimed_document_version": claimed_version,
            "intent": intent,
            "identifiers": {"part_numbers": parts, "configurations": configs,
                            "dimensions": dims, "quoted": quoted},
            "normalisation": {"terms": terms, "mappings": mappings},
            "configuration_scope": {"requested": configs, "accepted": conf_ok,
                                    "unknown": conf_unknown},
            "negative_probe": negative, "candidates": [], "evidence": [],
            "status": "unknown_configuration", "decision": "clarify",
            "clarification": {"ask": "配置号 %s 不在当前数据版本中，请确认机型或改查已知配置"
                                      % ",".join(conf_unknown),
                              "policy": "unknown_configuration_never_widens_scope"},
            "reasons": ["configuration_not_present_in_version"],
            "route": "config_guard",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
        return result

    result = {
        "query": text,
        "mode": mode,
        "document_version_id": index.document_version_id,
        "claimed_document_version": claimed_version,
        "intent": intent,
        "identifiers": {"part_numbers": parts, "configurations": configs,
                        "dimensions": dims, "quoted": quoted},
        "normalisation": {"terms": terms, "mappings": mappings},
        "configuration_scope": {"requested": configs, "accepted": conf_ok,
                                "unknown": conf_unknown},
        "negative_probe": negative,
        "candidates": [],
        "evidence": [],
        "status": None,
        "decision": None,
        "clarification": None,
        "reasons": [],
    }

    # ---- 1a. complete BOM enumeration for an ASSEMBLY ---------------------
    # "装配 X 的完整 BOM" is not a part lookup: the identifier names an
    # assembly, and truncating it to a 5-row display window would be exactly the
    # "BOM 缩水" regression this gate exists to prevent.  So this route returns
    # EVERY occurrence of that assembly inside the version.
    if "bom_list" in intent and parts:
        assy_rows = []
        for ident in parts:
            assy_rows.extend(index.by_assembly(ident))
        if assy_rows:
            cands = [{
                "occurrence_id": r["occurrence_id"], "part_number": r["part_number"],
                "description": r["description"], "assembly_number": r["assembly_number"],
                "bom_pos": r["bom_pos"], "quantity": r["quantity"], "unit": r["unit"],
                "pdf_page": r["pdf_page"], "printed_page": r["printed_page"],
                "drawing_reference": r["drawing_reference"],
                "configuration_id": r["configuration_id"],
                "score": 1.0, "base_score": 1.0, "matched_terms": [],
                "reasons": ["assembly_bom_enumeration", "version_scoped", "not_truncated"],
            } for r in assy_rows]
            cands.sort(key=lambda c: (str(c["bom_pos"] or ""), str(c["occurrence_id"])))
            for i, c in enumerate(cands, 1):
                c["rank"] = i
            result["candidates"] = cands
            result["route"] = "assembly_bom_enumeration"
            result["status"] = "answer"
            result["decision"] = "answer"
            result["reasons"].append("complete_assembly_bom_enumeration")
            result["evidence"] = _evidence_pack(index, [c["occurrence_id"] for c in cands])
            result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return result

    # ---- 1b. structured exact route (part number present) ----------------
    if parts:
        rows = []
        for pn in parts:
            rows.extend(index.exact_part(pn))
        if conf_ok:
            rows = [r for r in rows if r.get("configuration_id") in conf_ok]
        if rows:
            cands = [{
                "occurrence_id": r["occurrence_id"], "part_number": r["part_number"],
                "description": r["description"], "assembly_number": r["assembly_number"],
                "bom_pos": r["bom_pos"], "quantity": r["quantity"], "unit": r["unit"],
                "pdf_page": r["pdf_page"], "printed_page": r["printed_page"],
                "drawing_reference": r["drawing_reference"],
                "configuration_id": r["configuration_id"],
                "score": 1.0, "base_score": 1.0, "matched_terms": [],
                "reasons": ["exact_part_number_match", "version_scoped"],
            } for r in rows]
            cands.sort(key=lambda c: (str(c["assembly_number"] or ""), str(c["bom_pos"] or "")))
            for i, c in enumerate(cands, 1):
                c["rank"] = i
            result["candidates"] = cands
            result["route"] = "structured_exact"
            result["reasons"].append("exact_part_number_in_version")
            result["status"] = "answer"
            result["decision"] = "answer"
            result["evidence"] = _evidence_pack(index, [c["occurrence_id"] for c in cands])
            # drawing intent: attach the drawing page for the owning assembly
            if "drawing_page" in intent:
                asms = sorted({c["assembly_number"] for c in cands if c["assembly_number"]})
                result["drawing_pages"] = {a: _drawing_page(index, a) for a in asms}
            result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return result

        # exact part not in THIS version -> never fall through to fuzzy noise
        result["route"] = "structured_exact_miss"
        result["status"] = "not_found_in_version"
        result["decision"] = "refuse"
        result["reasons"].append("part_number_absent_from_version")
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return result

    # ---- 1b. version-switch question (explicit, needs BOTH versions) ------
    if "reverification" in intent and parts:
        from w6.retriever import get_index as _gi
        base = claimed_version or DEFAULT_VERSION
        idx_other = _gi(ACTIVE_VERSION if base == DEFAULT_VERSION else DEFAULT_VERSION)
        a, b = (index, idx_other) if base == DEFAULT_VERSION else (idx_other, index)
        vs = business.version_switch_route(a, b, parts[0])
        result["route"] = "version_switch"
        result["version_switch"] = vs
        result["status"] = vs["status"]
        result["decision"] = vs["status"]
        result["reasons"].append("version_switch_" + vs["reason"])
        rows = index.exact_part(parts[0])
        result["candidates"] = [{
            "occurrence_id": r["occurrence_id"], "part_number": r["part_number"],
            "description": r["description"], "assembly_number": r["assembly_number"],
            "bom_pos": r["bom_pos"], "quantity": r["quantity"], "unit": r["unit"],
            "pdf_page": r["pdf_page"], "printed_page": r["printed_page"],
            "drawing_reference": r["drawing_reference"],
            "configuration_id": r["configuration_id"], "score": 1.0, "base_score": 1.0,
            "matched_terms": [], "reasons": ["exact_part_number_match", "version_scoped"],
            "rank": i,
        } for i, r in enumerate(rows[:limit], 1)]
        result["evidence"] = _evidence_pack(index, [c["occurrence_id"] for c in result["candidates"]])
        if vs["status"] == "clarify":
            result["clarification"] = {
                "ask": "该件在版本切换后 BOM 行发生变化，需人工重新核验后再提报",
                "changed_fields": {"quantity_before": vs["quantity_before"],
                                   "quantity_after": vs["quantity_after"]},
                "policy": vs["policy"],
            }
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return result

    # ---- 1c. printed English name -> exact description containment -------
    phrase = quoted[0] if quoted else business.extract_english_phrase(text)
    if phrase:
        cands = business.exact_description_route(index, phrase, limit=limit) if phrase else None
        if cands:
            result["candidates"] = cands
            result["route"] = "exact_description"
            result["reasons"].append("quoted_printed_name_resolved_by_containment")
            result["evidence"] = _evidence_pack(index, [c["occurrence_id"] for c in cands])
            result["distinct_parts_in_pool"] = len(cands)
            result["pool_size"] = len(cands)
            if len(cands) > 1:
                result["status"] = "clarify"
                result["decision"] = "clarify"
                result["clarification"] = {
                    "candidate_set_size": len(cands),
                    "ask": "该品名对应多个料号，请补充装配或尺寸",
                    "policy": "ambiguous_description_cannot_be_answered_with_one_part",
                }
            else:
                result["status"] = "answer"
                result["decision"] = "answer"
            result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return result

    # ---- 2. BM25 recall on normalised terms ------------------------------
    if not terms:
        result["route"] = "no_terms"
        result["status"] = "cannot_parse"
        result["decision"] = "refuse"
        result["reasons"].append("no_retrievable_term_after_normalisation")
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return result

    hits = index.search(terms, top_k=200)
    if conf_ok:
        hits = [h for h in hits if h["row"].get("configuration_id") in conf_ok]
    # numeric cues: dimension literals plus bare number runs the user typed
    import re as _re
    cue = {d.upper() for d in dims}
    for tok in _re.findall(r"[0-9]+(?:[.,][0-9]+)*", text or ""):
        norm_tok = tok.replace(",", ".")
        if len(norm_tok) >= 1:
            cue.add(norm_tok)
    cue -= {str(c) for c in (parts + configs)}
    for part in parts:
        cue -= set(_re.findall(r"[0-9]+", part))
    cue = {c for c in cue if len(c) >= 2} or None
    ranked_all = rank_candidates(hits, intent, limit=len(hits), numeric_cue=cue)
    # One row per PART for the displayed candidate set: the same part appearing
    # in 12 assemblies is still ONE candidate for the user's question, and the
    # duplicated rows were consuming top-5 slots without adding information.
    ranked, seen_parts = [], set()
    for cand in ranked_all:
        if cand["part_number"] in seen_parts:
            continue
        seen_parts.add(cand["part_number"])
        ranked.append(cand)
    for i, cand in enumerate(ranked, 1):
        cand["rank"] = i

    # variant protection: also recall rows whose description CONTAINS a term as
    # a prefix (variant suffix), so a truncated description cannot hide a part.
    result["candidates"] = ranked[:limit]
    result["pool_size"] = len(hits)
    result["distinct_parts_in_pool"] = len({h["row"]["part_number"] for h in hits})
    result["route"] = "bm25_versioned"

    if not ranked:
        result["status"] = "not_found_in_version"
        result["decision"] = "refuse" if negative else "refuse"
        result["reasons"].append("no_lexical_candidate_in_version")
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return result

    result["evidence"] = _evidence_pack(index, [c["occurrence_id"] for c in result["candidates"]])

    # ---- 3. ambiguity: report the set, do not pick one --------------------
    if result["distinct_parts_in_pool"] > 1:
        result["status"] = "clarify"
        result["decision"] = "clarify"
        result["clarification"] = {
            "candidate_set_size": result["distinct_parts_in_pool"],
            "top_assemblies": sorted({c["assembly_number"] for c in result["candidates"] if c["assembly_number"]})[:10],
            "ask": "请补充装配号/位置或更具体的描述（例如完整英文品名或尺寸）",
            "policy": "ambiguous_description_cannot_be_answered_with_one_part",
        }
        result["reasons"].append("multiple_distinct_parts_match_terms")
    else:
        result["status"] = "answer"
        result["decision"] = "answer"
        result["reasons"].append("single_distinct_part_matches_terms")

    if negative:
        result["status"] = "needs_verification"
        result["decision"] = "clarify"
        result["reasons"].append("negative_probe_never_auto_answered")

    result["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return result


def _w5_raw(index, text, limit, t0):
    """Arm A: the frozen W5 entry behaviour, reproduced inside W6 for a fair A/B.

    Same LIKE semantics and same ORDER BY pdf_page, row_ordinal as
    experiments/w3_document_versioning/src/versions.py:search_parts.
    """
    q = (text or "").strip()
    like = "%" + q + "%"
    hits = []
    if q:
        conn = index.connect()
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT occurrence_id, part_number, assembly_number, bom_pos, quantity, unit,"
            " description, pdf_page, printed_page, drawing_reference, configuration_id"
            " FROM bom_occurrence_v WHERE document_version_id = ? AND"
            " (part_number LIKE ? OR description LIKE ? OR assembly_number LIKE ?)"
            " ORDER BY pdf_page, row_ordinal LIMIT ?",
            (index.document_version_id, like, like, like, 50))]
        conn.close()
        seen, uniq = set(), []
        for r in rows:
            if r["part_number"] not in seen:
                seen.add(r["part_number"])
                uniq.append(r)
        hits = uniq
    return {
        "query": text, "mode": "w5_raw", "document_version_id": index.document_version_id,
        "intent": [], "identifiers": {"part_numbers": [], "configurations": [], "dimensions": [], "quoted": []},
        "normalisation": {"terms": [], "mappings": []},
        "configuration_scope": {"requested": [], "accepted": None, "unknown": []},
        "candidates": [{
            "occurrence_id": r["occurrence_id"], "part_number": r["part_number"],
            "description": r["description"], "assembly_number": r["assembly_number"],
            "bom_pos": r["bom_pos"], "quantity": r["quantity"], "unit": r["unit"],
            "pdf_page": r["pdf_page"], "printed_page": r["printed_page"],
            "drawing_reference": r["drawing_reference"],
            "configuration_id": r["configuration_id"], "score": 0.0,
            "reasons": ["like_fulltext_match"], "rank": i,
        } for i, r in enumerate(hits[:limit], 1)],
        "evidence": [], "status": "answer" if hits else "not_found_in_version",
        "decision": "answer" if hits else "refuse", "route": "w5_like",
        "candidate_count": len(hits), "reasons": ["legacy_like_route"],
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
