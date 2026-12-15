# -*- coding: utf-8 -*-
"""W6 version-constrained retrieval engine.

Reads the SAME frozen W3 index (read-only) and produces candidates that are
provably inside the requested document version.  It never writes to the index.

The four arms this module has to support for a fair experiment:

    A  w5_raw        : the W5 entry point (w3 versions.search_parts, LIKE + pdf_page order)
    B  w6_bm25_only  : BM25 + Chinese normalisation, NO version-scoped candidate pool
    C  w6_versioned  : BM25 + Chinese normalisation + hard version/config constraint + evidence

A and B differ only in the query-understanding layer; B and C differ only in the
version/configuration constraint and evidence binding.  That keeps the gains
attributable instead of pooling every improvement into one number.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from collections import Counter, OrderedDict
from pathlib import Path

from partresolver import config

from w6 import zh

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))

DB_PATH = os.path.join(PROJECT, "experiments", "w3_document_versioning", "data", "w3_versions.sqlite")
DOCUMENT_ID = "TP-A1-SPC-85603-0106"


# --------------------------------------------------------------------- index
class VersionIndex:
    """In-memory BM25 index over ONE frozen document version.

    Deliberately mirrors partresolver.retrieval.LexicalIndex (same tokenizer,
    same k1=1.5/b=0.75, same idf) so that a score difference between arms is a
    difference of QUERY and POOL, never of scoring arithmetic.
    """

    def __init__(self, document_version_id, db_path=None, extra_filter="1=1", extra_args=()):
        self.document_version_id = document_version_id
        self.source_path = Path(db_path or config.W3_VERSIONS_DB).resolve()
        self.db_path = config.guarded_uri(self.source_path)
        t0 = time.perf_counter()
        conn = sqlite3.connect(self.db_path, uri=True)
        conn.row_factory = sqlite3.Row
        if document_version_id == "ALL":
            # Unscoped pool: used ONLY by arm B to measure what the version
            # constraint is worth.  Never used by the product entry point.
            sql = (
                "SELECT document_version_id, occurrence_id, part_number, description,"
                " assembly_number, bom_pos, quantity, unit, pdf_page, printed_page,"
                " configuration_id, drawing_reference, page_reference_raw, row_ordinal"
                " FROM bom_occurrence_v WHERE " + extra_filter + " ORDER BY occurrence_id"
            )
            rows = [dict(r) for r in conn.execute(sql, tuple(extra_args))]
        else:
            sql = (
                "SELECT document_version_id, occurrence_id, part_number, description,"
                " assembly_number, bom_pos, quantity, unit, pdf_page, printed_page,"
                " configuration_id, drawing_reference, page_reference_raw, row_ordinal"
                " FROM bom_occurrence_v WHERE document_version_id = ? AND " + extra_filter +
                " ORDER BY occurrence_id"
            )
            rows = [dict(r) for r in conn.execute(sql, (document_version_id,) + tuple(extra_args))]
        self.evidence = {}
        ev_sql = ("SELECT occurrence_id, evidence_id, pdf_page, printed_page,"
                  " evidence_kind, pdf_sha256, text_raw FROM bom_evidence_v"
                  + ("" if document_version_id == "ALL" else " WHERE document_version_id = ?"))
        ev_args = () if document_version_id == "ALL" else (document_version_id,)
        for r in conn.execute(ev_sql, ev_args):
            self.evidence.setdefault(r["occurrence_id"], []).append(dict(r))
        conn.close()
        self.rows = rows
        self.by_occ = {r["occurrence_id"]: r for r in rows}
        self.counts = []
        self.lengths = []
        for r in rows:
            text = " ".join(str(r.get(k) or "") for k in
                            ("part_number", "description", "assembly_number", "bom_pos"))
            c = Counter(zh.tokens(text))
            self.counts.append(c)
            self.lengths.append(sum(c.values()))
        self.avgdl = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        self.df = Counter()
        for c in self.counts:
            self.df.update(c.keys())
        self.build_ms = (time.perf_counter() - t0) * 1000.0

    def connect(self):
        """Recheck source authorization before opening another read-only connection."""
        return sqlite3.connect(config.guarded_uri(self.source_path), uri=True)

    # ------------------------------------------------------------- scoring
    def score(self, terms, idx, k1=1.5, b=0.75):
        counts = self.counts[idx]
        length = self.lengths[idx]
        n = len(self.rows)
        total = 0.0
        matched = []
        for term in dict.fromkeys(terms):
            tf = counts.get(term, 0)
            if not tf:
                continue
            df = self.df.get(term, 0)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            normf = 1 - b + b * length / (self.avgdl or 1)
            total += idf * tf * (k1 + 1) / (tf + k1 * normf)
            matched.append(term)
        return total, matched

    @staticmethod
    def fold_terms(terms):
        """Normalise caller terms into index tokens.

        The index tokenizer casefolds ('SCREW' -> 'screw'), so a caller passing
        the lexicon's upper-case target verbatim would score 0 for every row.
        Keeping this folding HERE means every arm folds identically.
        """
        out = []
        for term in terms or []:
            toks = zh.tokens(term)
            if toks:
                out.extend(toks)
            else:
                folded = str(term or "").strip().casefold()
                if folded:
                    out.append(folded)
        return list(dict.fromkeys(out))

    def search(self, terms, top_k=50):
        terms = self.fold_terms(terms)
        if not terms:
            return []
        hits = []
        for i, row in enumerate(self.rows):
            s, matched = self.score(terms, i)
            if s > 0:
                hits.append((s, row, matched))
        hits.sort(key=lambda x: (-x[0], x[1]["occurrence_id"]))
        return [{"score": round(s, 6), "row": row, "matched": m} for s, row, m in hits[:top_k]]

    # ------------------------------------------------------- exact lookups
    def exact_part(self, part_number):
        pn = str(part_number or "").strip().upper()
        return [r for r in self.rows if str(r.get("part_number") or "").upper() == pn]

    def by_assembly(self, assembly_number):
        a = str(assembly_number or "").strip().upper()
        return [r for r in self.rows if str(r.get("assembly_number") or "").upper() == a]

    def evidence_for(self, occurrence_id):
        return self.evidence.get(occurrence_id, [])

    def all_parts(self):
        return sorted({r["part_number"] for r in self.rows if r.get("part_number")})


# ------------------------------------------------------------------ ranking
_NUMRUN = __import__("re").compile(r"[0-9]+(?:[.,][0-9]+)*")


def _numeric_runs(text):
    return {m.group(0).replace(",", ".") for m in _NUMRUN.finditer(str(text or ""))}


def rank_candidates(hits, intent, limit=5, numeric_cue=None):
    """Order BM25 hits with business-aware tie-breaks, keeping a reason trail.

    Tie-breaks, in order:
      1. BM25 score (relevance)
      2. intent fit  (a drawing question prefers rows with a drawing reference;
                      a quantity question prefers rows with a non-null quantity)
      3. structured determinism (assembly number, bom position)
    Each surviving candidate records WHY it is here.
    """
    out = []
    for h in hits:
        row = h["row"]
        reasons = ["lexical_overlap:%s" % ",".join(sorted(h["matched"]))]
        intent_bonus = 0.0
        if "drawing_page" in intent and row.get("drawing_reference"):
            intent_bonus += 0.5
            reasons.append("has_drawing_reference")
        if "bom_quantity" in intent and row.get("quantity") is not None:
            intent_bonus += 0.5
            reasons.append("has_quantity")
        if "assembly_of_part" in intent and row.get("assembly_number"):
            intent_bonus += 0.5
            reasons.append("has_assembly")
        # A numeric cue from the user ("5-27齿") must break ties toward the
        # variant whose printed description actually carries those numbers.
        # This is what separates SPROCKET 5-27, 5-29, from bare SPROCKET.
        if numeric_cue:
            desc_nums = _numeric_runs(row.get("description"))
            overlap = numeric_cue & desc_nums
            if overlap:
                intent_bonus += 1.0 * len(overlap)
                reasons.append("numeric_cue_match:%s" % ",".join(sorted(overlap)))
        out.append({
            "occurrence_id": row.get("occurrence_id"),
            "part_number": row.get("part_number"),
            "description": row.get("description"),
            "assembly_number": row.get("assembly_number"),
            "bom_pos": row.get("bom_pos"),
            "quantity": row.get("quantity"),
            "unit": row.get("unit"),
            "pdf_page": row.get("pdf_page"),
            "printed_page": row.get("printed_page"),
            "drawing_reference": row.get("drawing_reference"),
            "configuration_id": row.get("configuration_id"),
            "score": round(h["score"] + intent_bonus, 6),
            "base_score": h["score"],
            "matched_terms": sorted(set(h["matched"])),
            "reasons": reasons,
        })
    out.sort(key=lambda c: (-c["score"], str(c["assembly_number"] or ""), str(c["bom_pos"] or ""), str(c["occurrence_id"])))
    for i, c in enumerate(out, 1):
        c["rank"] = i
    return out
