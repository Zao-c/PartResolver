"""Read-only scoped BOM index and evidence lookup."""
from __future__ import annotations

import sqlite3
from bisect import insort
from collections import Counter
from pathlib import Path

from . import audit_scope, config, sources
from .audit_policy import resolve_policy
from .audit_text import _strip_prefix, normalize_header, normalize_part, similarity


# ------------------------------------------------------------ evidence index
class EvidenceIndex:
    """One read of the frozen BOM library, shaped for line-by-line lookup.

    Nothing here is a rule; it is a projection of bom_occurrence_v plus the
    version lifecycle rows. The audit rules live in cross_doc_audit itself.
    """

    def __init__(self, db_path, policy=None, scope=None):
        self.policy = resolve_policy(policy)
        self.requested_scope = scope
        self.scope = None
        self.source_id = None
        self._ambiguous_issues = set()
        self.db_path = Path(db_path or config.W3_VERSIONS_DB)
        self.versions = []
        self.by_version = {}
        self.current = None
        self.issue_lookup = {}
        self.by_part = {}
        self.part_pool = []
        self._length_buckets = {}
        self.raw_prefixes = set()
        self._conn = None
        self.row_count = 0
        self._load()

    # -- loading ---------------------------------------------------------
    def _connect(self):
        source = sources.require_path(self.db_path, "read_local", "audit_scope")
        self.source_id = source["source_id"]
        handle = sqlite3.connect(config.readonly_uri(self.db_path), uri=True)
        handle.row_factory = sqlite3.Row
        return handle

    def _load(self):
        handle = self._connect()
        try:
            self.scope = audit_scope.select_scope(
                audit_scope.available_scopes(handle, self.policy["current_lifecycle_states"]),
                self.requested_scope)
            for row in handle.execute(
                    "SELECT document_version_id, document_id, issue, lifecycle_state,"
                    " superseded_by, source_filename, page_count, source_bytes"
                    " FROM source_document_version WHERE document_id=? ORDER BY document_version_id",
                    (self.scope["document_id"],)):
                entry = dict(row)
                self.versions.append(entry)
                self.by_version[entry["document_version_id"]] = entry
                for alias in (entry.get("issue"), entry.get("document_version_id")):
                    key = normalize_header(alias)
                    if not key or key in self._ambiguous_issues:
                        continue
                    previous = self.issue_lookup.get(key)
                    if previous is not None and previous != entry:
                        self._ambiguous_issues.add(key)
                        self.issue_lookup.pop(key)
                    else:
                        self.issue_lookup[key] = entry
            self.current = self.by_version[self.scope["document_version_id"]]
            self._load_occurrences(handle)
        finally:
            handle.close()

    def scope_metadata(self):
        return {**self.scope, "source_id": self.source_id,
                "versions_checked": [entry["document_version_id"] for entry in self.versions]}

    def _load_occurrences(self, handle):
        query = (
            "SELECT occurrence_id, part_number, part_number_raw, description,"
            " assembly_number, bom_pos, quantity, unit, pdf_page, printed_page,"
            " document_version_id, configuration_id"
            " FROM bom_occurrence_v WHERE document_version_id IN"
            " (SELECT document_version_id FROM source_document_version WHERE document_id=?)"
            " AND configuration_id=?"
            " ORDER BY document_version_id, assembly_number, bom_pos, occurrence_id")
        for row in handle.execute(query, (self.scope["document_id"], self.scope["configuration_id"])):
            entry = {key: row[key] for key in row.keys()}
            entry["part_key"] = self.part_key(entry.get("part_number"))
            raw = normalize_part(entry.get("part_number_raw"))
            if raw and entry["part_key"] and raw != entry["part_key"]:
                prefix = raw[:len(raw) - len(entry["part_key"])] if raw.endswith(entry["part_key"]) else ""
                if prefix and prefix.isalpha():
                    self.raw_prefixes.add(prefix)
            self.by_part.setdefault(entry["part_key"], []).append(entry)
            self.row_count += 1
        self.part_pool = sorted(self.by_part)
        for part in self.part_pool:
            self._length_buckets.setdefault(len(part), []).append((part, Counter(part)))

    # -- lookups ---------------------------------------------------------
    def part_key(self, value):
        key = normalize_part(value)
        if self.policy.get("strip_raw_prefixes"):
            key = _strip_prefix(key, self.raw_prefixes)
        return key

    def version_of_issue(self, declared):
        """Return the registered version for a declared issue, if one matches."""
        key = normalize_header(declared)
        if not key:
            return None
        return self.by_version.get(str(declared)) or self.issue_lookup.get(key)

    def is_current(self, version):
        if version is None or self.current is None:
            return None
        return version.get("document_version_id") == self.current["document_version_id"]

    def occurrences(self, part_key, version_id=None):
        found = self.by_part.get(part_key) or []
        if version_id is None:
            return list(found)
        return [entry for entry in found if entry["document_version_id"] == version_id]

    def versions_of(self, part_key):
        return {entry["document_version_id"] for entry in self.by_part.get(part_key) or []}

    def nearest_parts(self, part_key, limit=None, cutoff=0.0):
        """Return exact top matches within the configured length band."""
        limit = int(limit or self.policy["typo_top_k"])
        if not part_key:
            return []
        query_counts = Counter(part_key)
        query_length = len(part_key)
        band = self.policy["typo_max_length_difference"]
        best = []
        floor = cutoff
        for length in range(max(0, query_length - band), query_length + band + 1):
            longest = max(length, query_length)
            for candidate, counts in self._length_buckets.get(length, ()):
                # Swaps preserve character counts, and any other edit can
                # account for at most one unmatched character on each side.
                shared = sum(min(count, counts[char]) for char, count in query_counts.items())
                upper_bound = 1.0 - (longest - shared) / longest
                if upper_bound < floor:
                    continue
                score = similarity(part_key, candidate)
                if score >= floor:
                    insort(best, (-score, candidate))
                    if limit > 0 and len(best) == limit + 1:
                        best.pop()
                    if len(best) == limit:
                        floor = -best[-1][0]
        return [(-score, candidate) for score, candidate in best[:limit]]

    def matching_occurrences(self, part_key, assembly=None, position=None, version_id=None):
        """Find occurrences within the supplied version, assembly and position."""
        pool = self.occurrences(part_key, version_id)
        if not pool:
            return []
        prefer_current = self.current["document_version_id"] if self.current else None
        if version_id is None and prefer_current is not None:
            current_rows = [row for row in pool if row["document_version_id"] == prefer_current]
            if current_rows:
                pool = current_rows
        assembly_key = normalize_part(assembly) if assembly else ""
        position_key = normalize_part(position) if position else ""
        if assembly_key:
            pool = [row for row in pool if normalize_part(row.get("assembly_number")) == assembly_key]
        if position_key:
            pool = [row for row in pool if normalize_part(row.get("bom_pos")) == position_key]
        return pool

    def pick_occurrence(self, part_key, assembly=None, position=None, version_id=None):
        pool = self.matching_occurrences(part_key, assembly, position, version_id)
        return min(pool, key=self._citation_order) if pool else None

    @staticmethod
    def _citation_order(row):
        """Sort key: fully resolvable citations first, then stable by page."""
        complete = all(row.get(key) not in (None, "") for key in
                       ("pdf_page", "printed_page", "bom_pos", "assembly_number"))
        return (0 if complete else 1, row.get("pdf_page") or 0,
                row.get("assembly_number") or "", row.get("bom_pos") or "",
                row.get("occurrence_id") or "")

    def evidence_of(self, occurrence):
        if not occurrence:
            return None
        if occurrence not in self.occurrences(occurrence.get("part_key"), occurrence["document_version_id"]):
            return None
        if self._conn is None:
            self._conn = self._connect()
        row = self._conn.execute(
            "SELECT evidence_id, pdf_sha256, text_raw, evidence_kind, printed_page"
            " FROM bom_evidence_v WHERE occurrence_id=? AND document_version_id=?"
            " ORDER BY row_ordinal LIMIT 1",
            (occurrence["occurrence_id"], occurrence["document_version_id"])).fetchone()
        return {key: row[key] for key in row.keys()} if row else None

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
