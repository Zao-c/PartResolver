# -*- coding: utf-8 -*-
"""Cross-document audit: a procurement workbook checked against the BOM evidence library.

Why this module exists
----------------------
A buyer sends an .xlsx line list ("please quote / please install these parts").
Every line makes three separate claims: this part exists, it is the current
issue, and this many pieces are needed. Nothing checked those claims against
the frozen BOM, so a wrong part number or an outdated issue reached the order
in the same shape as a correct one.

This module answers all three claims from ONE read of the evidence library and
returns, for every claim that does not hold, a TWO-SIDED citation:

    excel: which sheet, which row, which raw values the human actually typed
    pdf:   which catalogue file, which page, which BOM row the library holds

Design rules (the whole point)
------------------------------
1. Data drives the rules. There is no string literal naming a document, an
   issue, a part or an expected page anywhere below. "Current issue" is read
   from source_document_version.lifecycle_state / superseded_by; the part
   dictionary is the distinct part_number set of bom_occurrence_v; the typo
   tolerance is a configurable similarity, not a special case.
2. Nothing is auto-corrected. Every finding carries needs_human_review=True.
   The audit is a reviewer's worklist, not a writer.
3. Thresholds are injected. policy is a plain mapping merged over
   DEFAULT_POLICY, so an evaluation run can tighten or loosen a rule without
   touching this file.
4. Read-only. The database is opened through config.guarded_uri()
   (mode=ro&immutable=1); this module never opens a write handle.
"""
from __future__ import annotations

import io
import math
import re
import sqlite3
import time
import unicodedata
from bisect import insort
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config, sources
from . import audit_scope
from . import audit_workbook_input as workbook_input
from .audit_workbook_input import AuditInputError as AuditInputError

# --------------------------------------------------------------- issue codes
PART_NOT_FOUND = "PART_NOT_FOUND"
PART_TYPO = "PART_TYPO"
ISSUE_OUTDATED = "ISSUE_OUTDATED"
QTY_EXCEEDS_BOM = "QTY_EXCEEDS_BOM"
SPEC_MISMATCH = "SPEC_MISMATCH"

ISSUE_CODES = (PART_NOT_FOUND, PART_TYPO, ISSUE_OUTDATED, QTY_EXCEEDS_BOM, SPEC_MISMATCH)

# ------------------------------------------------------------------- policy
DEFAULT_POLICY = {
    # PART_TYPO: minimum length-normalized OSA similarity and search limits.
    "typo_min_similarity": 0.86,
    "typo_top_k": 5,
    "typo_max_length_difference": 2,
    # A typo citation may only point at a candidate that sits in the SAME
    # assembly the workbook line names. Pointing at a similar part in an
    # unrelated assembly is how a reviewer gets misled, so cross-assembly
    # citation is refused and the finding becomes an honest "no counterpart".
    "typo_requires_same_assembly": True,
    # SPEC_MISMATCH: token Dice similarity between the written description and
    # the catalogue description.
    "description_min_similarity": 0.55,
    # SPEC_MISMATCH: two descriptions that share dimensions and most words can
    # still name mutually exclusive part categories ("O型圈" vs "垫片"). When
    # both sides resolve to exactly ONE category and the categories differ, the
    # line is a mismatch regardless of similarity. Set False to fall back to
    # the pure similarity+measurement rule.
    "category_conflict_is_mismatch": True,
    # QTY_EXCEEDS_BOM: requested > bom_quantity * factor + slack.
    "qty_tolerance_factor": 1.0,
    "qty_absolute_slack": 0.0,
    # Which lifecycle_state counts as the authoritative issue. Read from data;
    # this tuple only says which label means "in force".
    "current_lifecycle_states": ("active",),
    # ISSUE_OUTDATED: a part that physically changed between issues (quantity or
    # description) is riskier than a plain issue rollover, so it escalates.
    "issue_outdated_escalates_on_change": True,
    "issue_outdated_escalated_severity": "high",
    # Workbook reading.
    "header_scan_rows": 12,
    "max_rows": 5000,
    "max_upload_bytes": 20 * 1024 * 1024,
    # A part number must contain a digit; otherwise the row is a header or a
    # footer ("合计", "TOTAL") and is skipped rather than reported missing.
    "require_digit_in_part_number": True,
    # Dirty data: part_number_raw carries an A/B prefix on 348 real rows. The
    # prefix set is DERIVED from the data, never listed here.
    "strip_raw_prefixes": True,
    # Trace text kept for the reviewer.
    "trace_text_chars": 240,
    "severity": {
        PART_NOT_FOUND: "high",
        PART_TYPO: "high",
        ISSUE_OUTDATED: "medium",
        QTY_EXCEEDS_BOM: "medium",
        SPEC_MISMATCH: "medium",
    },
}


def resolve_policy(policy=None):
    """Resolve an offline policy with strict types and finite bounded values."""
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("audit policy must be a mapping")
    merged = dict(DEFAULT_POLICY)
    merged["severity"] = dict(DEFAULT_POLICY["severity"])
    severities = {"low", "medium", "high", "critical"}
    for key, value in (policy or {}).items():
        if key not in merged:
            raise ValueError("unknown audit policy key: %r" % (key,))
        if key == "severity":
            if not isinstance(value, dict):
                raise ValueError("severity must be a mapping")
            if set(value) - set(ISSUE_CODES):
                raise ValueError("unknown severity code")
            if any(not isinstance(v, str) or v not in severities for v in value.values()):
                raise ValueError("severity values must be low, medium, high or critical")
            merged["severity"].update(value)
        else:
            merged[key] = value
    for key in ("typo_requires_same_assembly", "category_conflict_is_mismatch",
                "issue_outdated_escalates_on_change", "require_digit_in_part_number", "strip_raw_prefixes"):
        if type(merged[key]) is not bool:
            raise ValueError("%s must be a bool" % key)
    for key in ("typo_min_similarity", "description_min_similarity"):
        value = merged[key]
        if type(value) not in (int, float) or not 0 < value <= 1:
            raise ValueError("%s must be in (0, 1]" % key)
    for key, lower, upper in (
        ("typo_top_k", 1, 100), ("typo_max_length_difference", 0, 16),
        ("header_scan_rows", 1, 100), ("max_rows", 1, workbook_input.MAX_AUDIT_ROWS),
        ("max_upload_bytes", 1, workbook_input.MAX_ARCHIVE_BYTES),
        ("trace_text_chars", 0, workbook_input.MAX_FIELD_CHARS),
    ):
        value = merged[key]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError("%s must be an integer in [%d, %d]" % (key, lower, upper))
    for key, lower, upper in (("qty_tolerance_factor", 1, 1_000_000),
                              ("qty_absolute_slack", 0, 1_000_000_000)):
        value = merged[key]
        if type(value) not in (int, float) or not lower <= value <= upper:
            raise ValueError("%s must be a finite number in [%s, %s]" % (key, lower, upper))
    states = merged["current_lifecycle_states"]
    if not isinstance(states, (list, tuple)) or not states or any(
            not isinstance(state, str) or not state.strip() for state in states):
        raise ValueError("current_lifecycle_states must be a nonempty sequence of labels")
    merged["current_lifecycle_states"] = tuple(states)
    escalation = merged["issue_outdated_escalated_severity"]
    if not isinstance(escalation, str) or escalation not in severities:
        raise ValueError("issue_outdated_escalated_severity must be a valid severity")
    return merged


# ------------------------------------------------------- text normalisation
def _nfkc(text):
    return unicodedata.normalize("NFKC", str(text))


def _alnum_tokens(text):
    """Upper-case alphanumeric tokens. NFKC folds full-width digits/letters.

    Written as a character loop rather than a regex so that the equivalence is
    obvious and the module stays free of escape sequences.
    """
    out, buf = [], []
    for ch in _nfkc(text or "").upper():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            out.append("".join(buf))
            buf = []
    if buf:
        out.append("".join(buf))
    return out


def normalize_header(value):
    """Column header -> lookup key (spaces, punctuation, case, width folded)."""
    if value is None:
        return ""
    return "".join(_alnum_tokens(value))


def normalize_part(value):
    """Part number -> comparison key.

    Folds width/case and drops the A/B raw prefix that bom_occurrence_v shows in
    part_number_raw. The hyphen is KEPT: '1515495-0100' and '15154950100' are
    different keys, and the dictionary only ever holds the hyphenated form.
    """
    if value is None:
        return ""
    text = _nfkc(value).upper().strip()
    text = "".join(ch for ch in text if not ch.isspace())
    return text


def _strip_prefix(value, prefixes):
    """Drop a leading letter run that the data itself showed as a raw prefix."""
    if not value or not prefixes:
        return value
    index = 0
    while index < len(value) and value[index].isalpha():
        index += 1
    if 0 < index < len(value) and value[:index] in prefixes:
        return value[index:]
    return value


def normalize_description(value):
    return " ".join(_alnum_tokens(value))


def edit_distance(left, right):
    """Optimal string alignment distance with unit-cost adjacent transpositions."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    two_back, previous = None, list(range(len(right) + 1))
    for i in range(1, len(left) + 1):
        current = [i] + [0] * len(right)
        char = left[i - 1]
        for j in range(1, len(right) + 1):
            cost = 0 if char == right[j - 1] else 1
            current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and char == right[j - 2] and left[i - 2] == right[j - 1]:
                current[j] = min(current[j], two_back[j - 2] + 1)
        two_back, previous = previous, current
    return previous[len(right)]


def similarity(left, right):
    """1.0 for identical strings, 0.0 for nothing in common, length-normalised."""
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    longest = max(len(left), len(right))
    return 1.0 - (float(edit_distance(left, right)) / float(longest))


def token_similarity(left, right):
    """Dice coefficient over the token SETS of two descriptions."""
    a, b = set(_alnum_tokens(left)), set(_alnum_tokens(right))
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return 2.0 * float(len(a & b)) / float(len(a) + len(b))


_MEASURE_TOKEN = None


def measure_tokens(text):
    """Dimension-like tokens: 15X32X9, M10X21, 3,2, 15. Digits joined by X.

    A description whose measurements differ is a DIFFERENT specification even
    when every word matches, so this is checked separately from word overlap.
    """
    global _MEASURE_TOKEN
    if _MEASURE_TOKEN is None:
        _MEASURE_TOKEN = re.compile("[0-9]+(?:[.,][0-9]+)?(?:X[0-9]+(?:[.,][0-9]+)?)*")
    return set(_MEASURE_TOKEN.findall(_nfkc(text or "").upper()))


# ------------------------------------------------------- part category terms
# WHY THIS TABLE EXISTS
# Word overlap alone cannot separate "same part, different wording" from
# "different article in the same family". A purchase line reading
# "O型圈 15X32X9" and a catalogue line reading "垫片 15X32X9" share every
# dimension token and most characters, so token_similarity crosses the cutoff
# and the mismatch is silently accepted. The parts are not interchangeable,
# though: an O-ring is a moulded rubber ring, a gasket is a cut flat sheet.
# Neither wording nor dimensions can see that; only the noun can.
#
# HOW TERMS ARE GROUPED (synonyms share a category, distinct articles do not)
# A term joins a category only when the two words name the SAME commodity, so
# swapping them changes wording but not the part being bought. 'O型圈' /
# 'O形圈' / '密封圈' / 'O-RING' are one category for exactly that reason: they
# are one rubber ring written in three ways. '垫片' / 'GASKET' form a second
# category because a flat cut gasket is a different article from a moulded
# O-ring — which is why the motivating defect above splits the "seal family"
# into these two categories instead of collapsing them into one. '螺母' / 'NUT'
# likewise stays out of 'fastener': a nut is not a substitute for a bolt, and
# merging them would hide a real mismatch instead of catching it. '垫圈' means
# washer (GB/T 848), NOT gasket, so it belongs with 'washer' and no text is
# ever claimed by two categories for that pair.
#
# MUTUAL EXCLUSION RULE (deliberately conservative)
# A conflict is reported ONLY when each side resolves to exactly ONE category
# and the two categories differ. If either side mentions two categories
# ('SCREW WITH WASHER', '螺栓+垫片组件') the description is ambiguous, and the
# rule refuses to fire and falls back to the original similarity decision. That
# is what keeps a legitimate combined description from being reported.
#
# MATCHING RULES
# Chinese entries are stems matched anywhere inside the NFKC-folded,
# upper-cased, whitespace-stripped text — Chinese offers no word delimiters, so
# requiring boundaries would never match. Latin entries are compared against
# WHOLE alphanumeric tokens, and against runs of at most three ADJACENT tokens
# joined together. Exact comparison is what stops 'PIN' from firing inside
# 'SPINDLE'; the adjacent-run join is what still lets 'O-RING', 'SPRING
# WASHER' and 'BALL BEARING' match their hyphenated and spaced spellings, since
# 'O-RING', 'O RING' and 'ORING' all fold to the same key 'ORING'.
# Full-width input is folded by _nfkc first, so 'Ｏ型圈' equals 'O型圈'.
PART_CATEGORY_TERMS = {
    "oring": {
        "note": "moulded rubber sealing ring — the O-section seal",
        "cjk": ("O型圈", "O形圈", "密封圈", "O型环", "油封", "橡胶圈", "密封环"),
        "latin": ("O-RING", "ORING", "OILSEAL", "OIL-SEAL", "LIPSEAL", "V-RING"),
    },
    "gasket": {
        "note": "flat cut static seal (sheet gasket), not an O-ring",
        "cjk": ("垫片", "密封垫", "石棉垫", "纸垫", "四氟垫", "缠绕垫"),
        "latin": ("GASKET", "FLAT-GASKET", "SHEET-GASKET"),
    },
    "washer": {
        "note": "load-spreading ring under a fastener head; 垫圈=washer here",
        "cjk": ("垫圈", "平垫", "弹垫"),
        "latin": ("WASHER", "SPRING-WASHER", "PLAIN-WASHER"),
    },
    "fastener": {
        "note": "male threaded fastener that pulls parts together",
        "cjk": ("螺栓", "螺钉", "螺丝", "螺柱", "紧固件", "内六角"),
        "latin": ("BOLT", "SCREW", "SKRUV", "STUD", "CAPSCREW", "SETSCREW"),
    },
    "nut": {
        "note": "female threaded fastener; not interchangeable with a bolt",
        "cjk": ("螺母", "螺帽"),
        "latin": ("NUT", "HEX-NUT", "LOCK-NUT"),
    },
    "bearing": {
        "note": "rolling/sliding support element: bearing, bushing, sleeve",
        "cjk": ("轴承", "滚珠", "滚子", "衬套", "轴套", "垫套", "铜套"),
        "latin": ("BEARING", "BALL-BEARING", "ROLLER-BEARING", "BUSHING", "BUSH", "SLEEVE"),
    },
    "spring": {
        "note": "elastic energy-storing element",
        "cjk": ("弹簧",),
        "latin": ("SPRING", "COIL-SPRING"),
    },
    "valve": {
        "note": "flow control device, incl. solenoid / shut-off / directional",
        "cjk": ("阀", "阀门", "电磁阀", "单向阀", "换向阀", "节流阀", "截止阀"),
        "latin": ("VALVE", "SOLENOID-VALVE", "SHUT-OFF-VALVE"),
    },
    "fitting": {
        "note": "tube/pipe joint hardware: elbow, tee, coupling, reducer, flange",
        "cjk": ("接头", "弯头", "三通", "管接头", "异径", "法兰", "快插", "堵头"),
        "latin": ("COUPLING", "ELBOW", "TEE", "REDUCER", "FITTING", "ADAPTER",
                  "CONNECTOR", "NIPPLE", "UNION", "FLANGE"),
    },
    "hose": {
        "note": "conduit carrying media: tube, hose, tubing",
        "cjk": ("软管", "胶管", "气管", "油管", "管道", "硬管"),
        "latin": ("TUBE", "HOSE", "TUBING", "HOSING"),
    },
    "electrical": {
        "note": "electrical/electronic items: switch, sensor, cable, plug, relay",
        "cjk": ("开关", "传感器", "电缆", "电线", "插头", "插座", "继电器",
                "保险丝", "端子", "光电"),
        "latin": ("SWITCH", "SENSOR", "CABLE", "PLUG", "SOCKET", "RELAY",
                  "FUSE", "TERMINAL"),
    },
}

# Flattened lookup, built once: (folded term, script) -> category.
_CATEGORY_OF_TERM = None


def _fold_latin(term):
    """Latin term -> comparison key: NFKC, upper case, letters/digits only.

    'O-RING', 'O RING' and 'ORING' therefore share one key; that is a synonym,
    not a conflict, so the index builder folds duplicates away per category.
    """
    return "".join(ch for ch in _nfkc(term).upper() if ch.isalnum())


def _category_index():
    """(folded term, script) -> category, built once from PART_CATEGORY_TERMS.

    Duplicate keys inside ONE category (different spellings of the same term)
    are folded away silently. A key claimed by two DIFFERENT categories is a
    vocabulary bug: that term would make every description containing it
    ambiguous and silently disable the rule, so it fails loudly at import.
    """
    global _CATEGORY_OF_TERM
    if _CATEGORY_OF_TERM is None:
        index = {}
        for category, spec in PART_CATEGORY_TERMS.items():
            for term in spec["cjk"]:
                key = (_nfkc(term).upper().replace(" ", ""), "cjk")
                previous = index.setdefault(key, category)
                if previous != category:
                    raise AssertionError(
                        "part category term %r is claimed by both %r and %r"
                        % (term, previous, category))
            for term in spec["latin"]:
                key = (_fold_latin(term), "latin")
                previous = index.setdefault(key, category)
                if previous != category:
                    raise AssertionError(
                        "part category term %r is claimed by both %r and %r"
                        % (term, previous, category))
        _CATEGORY_OF_TERM = index
    return _CATEGORY_OF_TERM


def part_categories(text):
    """Set of part categories a description explicitly names.

    An empty set means "no explicit category word", and the caller must then
    fall back to the original similarity rule instead of inventing a verdict.
    Two or more entries mean "ambiguous" — also a fallback.
    """
    if not text:
        return set()
    folded = _nfkc(text).upper()
    compact = "".join(ch for ch in folded if not ch.isspace())
    tokens = _alnum_tokens(text)
    # Adjacent-token runs of length 1..3, so hyphen/space spellings match while
    # a term is still never matched inside a longer single word.
    runs = set(tokens)
    for size in (2, 3):
        for start in range(0, len(tokens) - size + 1):
            runs.add("".join(tokens[start:start + size]))
    found = set()
    for (term, script), category in _category_index().items():
        if not term:
            continue
        if script == "cjk":
            if term in compact:
                found.add(category)
        elif term in runs:
            found.add(category)
    return found


def _category_conflict(written, catalogue):
    """The mutually exclusive category pair, or None when undecidable.

    Returns (written_category, catalogue_category) only for the unambiguous
    case: each side names exactly one category and the two differ.
    """
    written_categories = part_categories(written)
    catalogue_categories = part_categories(catalogue)
    if len(written_categories) != 1 or len(catalogue_categories) != 1:
        return None
    left = next(iter(written_categories))
    right = next(iter(catalogue_categories))
    if left == right:
        return None
    return left, right


# ------------------------------------------------------------ column mapping
# One MAP table, normalised on both sides. Order inside a tuple does not matter;
# a header is matched by full normalised equality first, then by containment
# with the LONGEST alias winning ('申请数量' beats '数量').
COLUMN_ALIASES = {
    "part_number": (
        "料号", "物料编码", "物料号", "物料编号", "物料代码", "零件号", "零件编码",
        "图号", "编号", "物料", "part number", "part no", "partno", "p/n", "pn",
        "item code", "item number", "material number", "material no", "partnumber",
    ),
    "description": (
        "名称", "描述", "品名", "物料描述", "零件名称", "规格", "规格描述", "品名规格",
        "description", "desc", "name", "part description", "material description",
    ),
    "assembly": (
        "装配", "装配号", "装配体", "总成", "总成号", "所属装配", "assembly",
        "assembly number", "assy", "assy no", "parent part",
    ),
    "position": (
        "位号", "位置", "位置号", "序号", "项号", "项目号", "bom位号",
        "position", "pos", "item", "item no", "bom pos", "bom position", "ref",
    ),
    "issue": (
        "版次", "版本", "修订", "版次号", "图纸版次", "issue", "rev", "revision",
        "edition", "version",
    ),
    "quantity": (
        "数量", "申请数量", "需求数量", "用量", "装机量", "采购数量", "请购数量",
        "quantity", "qty", "requested qty", "requested quantity", "amount",
    ),
}

FIELD_ORDER = ("part_number", "description", "assembly", "position", "issue", "quantity")


def _alias_index():
    """normalised alias -> field, plus its length for containment scoring."""
    table = {}
    for name in FIELD_ORDER:
        for alias in COLUMN_ALIASES[name]:
            key = normalize_header(alias)
            if key and key not in table:
                table[key] = (name, len(key))
    return table


_ALIASES = None


def map_columns(headers):
    """Header cells -> {field: column index} for whatever this sheet provides.

    A sheet is not required to carry every field: a maintenance list may have no
    issue column, and then the issue rule simply never fires for that sheet.
    """
    global _ALIASES
    if _ALIASES is None:
        _ALIASES = _alias_index()
    mapping, taken = {}, set()
    candidates = []
    for index, header in enumerate(headers):
        key = normalize_header(header)
        if not key:
            continue
        hit = _ALIASES.get(key)
        if hit is not None:
            candidates.append((hit[1], index, hit[0], key))
    # Exact matches first, then longest alias, so '申请数量' wins over '数量'.
    for _length, index, name, _key in sorted(candidates, key=lambda item: -item[0]):
        if name in mapping or index in taken:
            continue
        mapping[name] = index
        taken.add(index)
    return mapping


def _cell(headers, mapping, field, values):
    index = mapping.get(field)
    if index is None or index >= len(values):
        return None
    value = values[index]
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return value


def _as_number(value):
    """Cell -> float or None. Accepts '12', '12.0', '12 个', '1,5'."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _nfkc(value).strip().replace(",", ".").replace(" ", "")
    if not text:
        return None
    digits = []
    for ch in text:
        if ch.isdigit() or ch == ".":
            digits.append(ch)
        elif digits:
            break
    if not digits:
        return None
    try:
        return float("".join(digits))
    except ValueError:
        return None


def _as_text(value):
    if value is None:
        return ""
    return _nfkc(value).strip()


def _json_safe(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


# ------------------------------------------------------------ evidence index
class EvidenceIndex:
    """One read of the frozen BOM library, shaped for line-by-line lookup.

    Nothing here is a rule; it is a projection of bom_occurrence_v plus the
    version lifecycle rows. The audit rules live in cross_doc_audit itself.
    """

    def __init__(self, db_path, policy=None, scope=None):
        self.policy = resolve_policy(policy)
        self.requested_scope = audit_scope.validate_scope(scope)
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
        handle = sqlite3.connect(config.guarded_uri(self.db_path), uri=True)
        handle.row_factory = sqlite3.Row
        return handle

    def _load(self):
        source = sources.require_path(self.db_path, "read_local", "audit_scope")
        self.source_id = source["source_id"]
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

    def pick_occurrence(self, part_key, assembly=None, position=None, version_id=None):
        """The BOM row a citation should point at.

        Preference order is explicit so two runs of the same workbook always
        cite the same page: the preferred version, then exact assembly+position,
        then assembly, and finally a row that is actually resolvable (page,
        printed page and position present). A citation a reviewer cannot open
        is worse than no citation, which is why completeness outranks page
        order here.
        """
        pool = self.occurrences(part_key, version_id)
        if not pool:
            return None
        prefer_current = self.current["document_version_id"] if self.current else None
        if version_id is None and prefer_current is not None:
            current_rows = [row for row in pool if row["document_version_id"] == prefer_current]
            if current_rows:
                pool = current_rows
        assembly_key = normalize_part(assembly) if assembly else ""
        position_key = normalize_part(position) if position else ""
        if assembly_key:
            same_assembly = [row for row in pool if normalize_part(row.get("assembly_number")) == assembly_key]
            if same_assembly:
                pool = same_assembly
        if position_key:
            same_position = [row for row in pool if normalize_part(row.get("bom_pos")) == position_key]
            if same_position:
                pool = same_position
        return sorted(pool, key=self._citation_order)[0]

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
        if (occurrence.get("document_version_id") not in self.by_version
                or occurrence.get("configuration_id") != self.scope["configuration_id"]
                or occurrence not in self.occurrences(occurrence.get("part_key"), occurrence.get("document_version_id"))):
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


# ---------------------------------------------------------------- findings
# What the PDF side of a finding honestly is.
TRACE_COMPLETE = "complete"          # a real catalogue row a reviewer can open
TRACE_NO_COUNTERPART = "no_counterpart"   # nothing in the library corresponds
TRACE_PARTIAL = "partial"            # a row exists but a field is missing

TRACE_STATUSES = (TRACE_COMPLETE, TRACE_NO_COUNTERPART, TRACE_PARTIAL)

TRACE_REQUIRED = ("pdf_file", "page", "printed_page", "occurrence_id",
                  "assembly_number", "bom_pos")


def _trace_complete(trace):
    """A citation is complete only when both sides can be opened by a human."""
    if not trace:
        return False
    return all(trace.get(key) not in (None, "") for key in TRACE_REQUIRED)


def describe_trace(trace):
    """Classify a PDF side as complete / partial / explicitly absent.

    The "absent" branch is keyed on the structured basis the rule wrote, not on
    a missing page: a trace that deliberately says "nothing corresponds" is a
    different fact from a trace that leaked a half-filled citation.
    """
    if not trace:
        return TRACE_NO_COUNTERPART
    if trace.get("basis") == "absent_from_catalogue" or trace.get("is_evidence") is False:
        return TRACE_NO_COUNTERPART
    return TRACE_COMPLETE if _trace_complete(trace) else TRACE_PARTIAL


@dataclass
class Issue:
    """One claim that did not hold, with both sides of the citation.

    trace_status is not decoration: it is the difference between "here is the
    catalogue row" and "there is no such row". Collapsing the two is what makes
    a report look complete while citing unrelated pages.
    """

    code: str
    severity: str
    message: str
    excel: Dict[str, Any]
    pdf: Optional[Dict[str, Any]]
    detail: Dict[str, Any] = field(default_factory=dict)
    needs_human_review: bool = True
    trace_status: str = TRACE_COMPLETE
    trace_reason: Optional[str] = None

    def to_dict(self):
        return {
            "code": self.code,
            "severity": self.severity,
            "needs_human_review": True,
            "message": self.message,
            "excel": self.excel,
            "pdf": self.pdf,
            "detail": self.detail,
            "trace_status": self.trace_status,
            "trace_reason": self.trace_reason,
        }


@dataclass
class AuditReport:
    """The whole audit: counts, findings, and the policy that produced them."""

    workbook: Dict[str, Any]
    issues: List[Issue]
    rows_scanned: int
    rows_audited: int
    summary: Dict[str, Any]
    diagnostics: Dict[str, Any]
    policy: Dict[str, Any]
    elapsed_ms: float = 0.0
    coverage: Dict[str, Any] = field(default_factory=dict)
    scope: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        return {
            "workbook": self.workbook,
            "summary": dict(self.summary, elapsed_ms=round(self.elapsed_ms, 3)),
            "issues": [issue.to_dict() for issue in self.issues],
            "diagnostics": self.diagnostics,
            "coverage": self.coverage,
            "scope": self.scope,
            "policy": self.policy,
        }

    def to_review_queue(self):
        """Flatten the findings into a reviewer worklist. Nothing is approved.

        This is a projection only: it carries no approval, no work order and no
        write intent, so a caller cannot mistake it for a transaction.
        """
        queue = []
        for number, issue in enumerate(self.issues, start=1):
            excel = issue.excel or {}
            pdf = issue.pdf or {}
            queue.append({
                "item": number,
                "code": issue.code,
                "severity": issue.severity,
                "requires_human_review": True,
                "requires_approval": False,
                "sheet": excel.get("sheet"),
                "row": excel.get("row"),
                "part_number": (excel.get("raw_values") or {}).get("part_number"),
                "message": issue.message,
                "trace_status": issue.trace_status,
                "excel_ref": {"sheet": excel.get("sheet"), "row": excel.get("row")},
                "pdf_ref": ({key: pdf.get(key) for key in
                             ("pdf_file", "page", "printed_page", "occurrence_id",
                              "assembly_number", "bom_pos")}
                            if issue.trace_status == TRACE_COMPLETE else None),
                "search_result": (pdf or {}).get("nearest_candidate")
                if issue.trace_status == TRACE_NO_COUNTERPART else None,
                "suggested_action": ("review_against_catalogue"
                                     if issue.trace_status == TRACE_COMPLETE
                                     else "confirm_part_number_with_supplier"),
            })
        return queue


def _now_ms(started):
    return (time.perf_counter() - started) * 1000.0


# --------------------------------------------------------------- the audit
class _Auditor:
    """Per-report state. Holds the index and the policy; applies the rules."""

    def __init__(self, index, policy):
        self.index = index
        self.policy = policy
        self.diagnostics = {
            "rows_without_part_number": 0,
            "rows_skipped_no_digit": 0,
            "sheets_without_header": [],
            "unresolved_issue_values": [],
            "qty_not_numeric": [],
            "current_version": None,
            "current_issue": None,
            "version_count": len(index.versions),
            "historical_only_rows": [],
        }

    # -- citation --------------------------------------------------------
    def _trace(self, occurrence, version, basis):
        """The PDF side of the citation, or None when nothing can be cited."""
        if occurrence is None:
            return None
        evidence = self.index.evidence_of(occurrence)
        source = self.index.by_version.get(occurrence["document_version_id"]) or version or {}
        text = ""
        if evidence and evidence.get("text_raw"):
            text = evidence["text_raw"][:int(self.policy["trace_text_chars"])]
        printed = occurrence.get("printed_page")
        if printed is None and evidence:
            printed = evidence.get("printed_page")
        return {
            "pdf_file": source.get("source_filename") or source.get("document_id"),
            "page": occurrence.get("pdf_page"),
            "pdf_page": occurrence.get("pdf_page"),
            "printed_page": printed,
            "occurrence_id": occurrence.get("occurrence_id"),
            "bom_row_id": occurrence.get("occurrence_id"),
            "assembly_number": occurrence.get("assembly_number"),
            "bom_pos": occurrence.get("bom_pos"),
            "description": occurrence.get("description"),
            "quantity": occurrence.get("quantity"),
            "unit": occurrence.get("unit"),
            "configuration_id": occurrence.get("configuration_id"),
            "document_version_id": occurrence.get("document_version_id"),
            "document_id": source.get("document_id"),
            "issue": source.get("issue"),
            "evidence_id": (evidence or {}).get("evidence_id"),
            "pdf_sha256": (evidence or {}).get("pdf_sha256"),
            "text_excerpt": text,
            "basis": basis,
        }

    def _excel(self, row):
        return {
            "sheet": row["sheet"],
            "row": row["row"],
            "raw_values": row["values"],
        }

    def _finding(self, code, message, row, pdf, detail, reason=None, severity=None):
        """Build an Issue whose trace_status follows the trace it actually has.

        One place decides what "complete" means, so a rule cannot claim a
        citation it did not produce. severity may be escalated by a rule, but
        the default still comes from policy.
        """
        status = describe_trace(pdf)
        return Issue(
            code=code,
            severity=severity or self.policy["severity"][code],
            message=message,
            excel=self._excel(row),
            pdf=pdf,
            detail=detail,
            trace_status=status,
            trace_reason=reason if status != TRACE_COMPLETE else None,
        )

    # -- one rule per condition -----------------------------------------
    def _search_scope(self, row):
        """What was actually searched, so an absent result is auditable.

        An "absent from catalogue" verdict is only trustworthy if the reader can
        see the scope it was pronounced over.
        """
        current = self.index.current or {}
        return {
            "document_id": self.index.scope["document_id"],
            "configuration_id": self.index.scope["configuration_id"],
            "dictionary_size": len(self.index.part_pool),
            "versions_checked": [entry.get("issue") for entry in self.index.versions],
            "current_version_id": current.get("document_version_id"),
            "current_issue": current.get("issue"),
            "assembly_filter": row["values"].get("assembly"),
            "position_filter": row["values"].get("position"),
            "part_number_written": row["values"].get("part_number"),
            "normalized_part_number": self.index.part_key(row["values"].get("part_number")),
        }

    def _absent_trace(self, row, candidates, cutoff, reason):
        """The honest PDF side when the library genuinely has no such part.

        It carries NO page, NO occurrence id and NO assembly: those fields would
        read as evidence. The nearest candidate is reported as a SEARCH RESULT
        with explicitly_not_evidence=True so nothing downstream can mistake it
        for a catalogue citation.
        """
        listed = [{"part_number": number, "similarity": round(score, 4),
                   "page": None, "occurrence_id": None,
                   "explicitly_not_evidence": True}
                  for score, number in candidates[:int(self.policy["typo_top_k"])]]
        best = listed[0] if listed else None
        return {
            "basis": "absent_from_catalogue",
            "searched": self._search_scope(row),
            "is_evidence": False,
            "similarity_threshold": cutoff,
            "nearest_candidate": best,
            "search_result_count": len(listed),
            "search_results": listed,
            "note": "该料号在证据库中不存在，PDF 侧没有可引用的行；"
                    "下面是检索结果，不是证据",
        }

    def _same_assembly_occurrence(self, candidate_part, row):
        """The candidate's BOM row, only if it sits in the named assembly.

        Returns (occurrence, refused_reason). A cross-assembly hit is exactly the
        misleading evidence this rule must not emit, so it is refused and the
        caller falls back to an honest absent trace.
        """
        occurrence = self.index.pick_occurrence(
            candidate_part, row["values"].get("assembly"), row["values"].get("position"),
            self.index.scope["document_version_id"])
        if occurrence is None:
            return None, "candidate_has_no_bom_row"
        written_assembly = self.index.part_key(row["values"].get("assembly"))
        if not written_assembly:
            return occurrence, None
        if not self.policy.get("typo_requires_same_assembly"):
            return occurrence, None
        if self.index.part_key(occurrence.get("assembly_number")) != written_assembly:
            return None, "candidate_sits_in_another_assembly"
        return occurrence, None

    def _check_part_identity(self, row, part_key):
        """Part exists? Otherwise typo vs unknown, decided by similarity.

        The two outcomes carry DIFFERENT kinds of PDF side:
          * PART_TYPO     -> the candidate is the part the author probably meant,
                             so its catalogue row is real evidence (if it lives
                             in the same assembly).
          * PART_NOT_FOUND-> nothing corresponds, so the PDF side is a search
                             verdict, never a page.
        """
        occurrences = self.index.by_part.get(part_key) or []
        if occurrences:
            return None
        candidates = self.index.nearest_parts(
            part_key, self.policy["typo_top_k"], cutoff=0.0)
        cutoff = float(self.policy["typo_min_similarity"])
        close = [item for item in candidates if item[0] >= cutoff]
        written = row["values"].get("part_number")
        if close:
            listed = [{"part_number": number, "similarity": round(score, 4),
                       "page": None, "occurrence_id": None,
                       "explicitly_not_evidence": True}
                      for score, number in close]
            occurrence, refused = self._same_assembly_occurrence(close[0][1], row)
            if occurrence is not None:
                return self._finding(
                    PART_TYPO,
                    "料号 %r 不在库中，最相近 %r（相似度 %.3f，同装配），疑似拼写错误"
                    % (written, close[0][1], close[0][0]),
                    row, self._trace(occurrence, None, "typo_candidate"),
                    {"written_part_number": written,
                     "normalized_part_number": part_key,
                     "candidates": listed,
                     "similarity_threshold": cutoff,
                     "nearest_part_number": close[0][1],
                     "citation_basis": "typo_candidate_same_assembly"})
            return self._finding(
                PART_TYPO,
                "料号 %r 疑似 %r 的拼写错误（相似度 %.3f），但无法在同一装配中定位候选，"
                "因此不给 PDF 页码" % (written, close[0][1], close[0][0]),
                row, self._absent_trace(row, close, cutoff, refused),
                {"written_part_number": written,
                 "normalized_part_number": part_key,
                 "candidates": listed,
                 "similarity_threshold": cutoff,
                 "nearest_part_number": close[0][1],
                 "citation_basis": "typo_candidate_no_same_assembly_row"},
                reason=refused or "candidate_has_no_usable_row")
        return self._finding(
            PART_NOT_FOUND,
            "料号 %r 在证据库中不存在（最相近候选相似度 %.3f，低于阈值 %.3f），PDF 侧无对照"
            % (written, candidates[0][0] if candidates else 0.0, cutoff),
            row, self._absent_trace(row, candidates, cutoff, "no_candidate_above_threshold"),
            {"written_part_number": written,
             "normalized_part_number": part_key,
             "candidates": [{"part_number": number, "similarity": round(score, 4)}
                            for score, number in candidates],
             "similarity_threshold": cutoff,
             "nearest_part_number": candidates[0][1] if candidates else None},
            reason="absent_from_catalogue")

    def _check_issue(self, row, part_key, *, check_lifecycle=True):
        """Declared issue vs the lifecycle of the catalogue that holds the part."""
        declared = row["values"].get("issue")
        if not _as_text(declared):
            return None
        current = self.index.current or {}
        version = self.index.version_of_issue(declared)
        if version is None:
            label = str(declared)
            if label not in self.diagnostics["unresolved_issue_values"]:
                self.diagnostics["unresolved_issue_values"].append(label)
            return self._finding(
                ISSUE_OUTDATED,
                "无法将填写的版次 %r 匹配到证据库中已登记的版次或版本 ID，请核对原始单据" % declared,
                row, None,
                detail={"declared_issue": declared,
                        "current_version_id": current.get("document_version_id"),
                        "current_issue": current.get("issue"),
                        "reason": "unresolved_declared_issue"},
                reason="unresolved_declared_issue")
        if not check_lifecycle:
            return None
        if self.index.is_current(version):
            return None
        if version.get("document_version_id") == current.get("document_version_id"):
            return None
        # The part may also have been retired from the current issue.
        current_rows = self.index.occurrences(part_key, current["document_version_id"]) if current else []
        old_rows = self.index.occurrences(part_key, version["document_version_id"])
        changed = {}
        if old_rows and current_rows:
            old_row, new_row = old_rows[0], current_rows[0]
            if old_row.get("quantity") != new_row.get("quantity"):
                changed["quantity"] = [old_row.get("quantity"), new_row.get("quantity")]
            if normalize_description(old_row.get("description")) != normalize_description(new_row.get("description")):
                changed["description"] = [old_row.get("description"), new_row.get("description")]
        reason = "part_retired_from_current_issue" if (old_rows and not current_rows) else (
            "part_changed_in_current_issue" if changed else "issue_superseded")
        # Escalation is a policy decision, not a branch: a part that actually
        # moved between issues is riskier than a bare issue rollover.
        severity = self.policy["severity"][ISSUE_OUTDATED]
        if self.policy.get("issue_outdated_escalates_on_change") and (changed or (old_rows and not current_rows)):
            severity = self.policy.get("issue_outdated_escalated_severity") or severity
        cited = self.index.pick_occurrence(
            part_key, row["values"].get("assembly"), row["values"].get("position"),
            (current or version)["document_version_id"])
        issue = self._finding(
            ISSUE_OUTDATED,
            "引用版次 %r 已失效（lifecycle_state=%r, superseded_by=%r），当前有效版次为 %r"
                    % (declared, version.get("lifecycle_state"), version.get("superseded_by"),
                       current.get("issue")),
            row, self._trace(cited, current or version, "current_issue_row"),
            detail={"declared_issue": declared,
                    "declared_version_id": version.get("document_version_id"),
                    "declared_lifecycle_state": version.get("lifecycle_state"),
                    "superseded_by": version.get("superseded_by"),
                    "current_version_id": current.get("document_version_id"),
                    "current_issue": current.get("issue"),
                    "reason": reason,
                    "changed_fields": changed},
            severity=severity)
        return issue

    def _check_quantity(self, row, part_key):
        requested = row["values"].get("quantity")
        if requested is None:
            return None
        amount = _as_number(requested)
        if amount is None or not math.isfinite(amount) or amount < 0:
            self.diagnostics["qty_not_numeric"].append(
                {"sheet": row["sheet"], "row": row["row"], "value": str(requested)})
            return None
        cited = self.index.pick_occurrence(
            part_key, row["values"].get("assembly"), row["values"].get("position"),
            (self.index.current or {}).get("document_version_id"))
        if cited is None:
            return None
        standard = cited.get("quantity")
        try:
            standard = float(standard) if standard is not None else None
        except (TypeError, ValueError):
            standard = None
        if not standard:
            return None
        limit = standard * float(self.policy["qty_tolerance_factor"]) + float(self.policy["qty_absolute_slack"])
        if amount <= limit:
            return None
        return self._finding(
            QTY_EXCEEDS_BOM,
            "申请数量 %s 超过 BOM 标准装机用量 %s（容差系数 %s）"
                    % (_format_number(amount), _format_number(standard),
                       self.policy["qty_tolerance_factor"]),
            row, self._trace(cited, self.index.current, "bom_quantity_row"),
            {"requested_quantity": amount,
                    "bom_quantity": standard,
                    "unit": cited.get("unit"),
                    "tolerance_factor": self.policy["qty_tolerance_factor"],
             "ratio": round(amount / standard, 4),
             "assembly_number": cited.get("assembly_number"),
             "bom_pos": cited.get("bom_pos")})

    def _check_description(self, row, part_key):
        written = row["values"].get("description")
        if not written:
            return None
        cited = self.index.pick_occurrence(
            part_key, row["values"].get("assembly"), row["values"].get("position"),
            (self.index.current or {}).get("document_version_id"))
        if cited is None or not cited.get("description"):
            return None
        score = token_similarity(written, cited["description"])
        written_measures = measure_tokens(written)
        catalogue_measures = measure_tokens(cited["description"])
        measures_differ = bool(written_measures) and bool(catalogue_measures)             and written_measures != catalogue_measures
        cutoff = float(self.policy["description_min_similarity"])
        # Noun-level check: identical dimensions and near-identical wording are
        # not enough when the two sides name mutually exclusive part categories.
        # Only an unambiguous pair fires; otherwise this stays None and the
        # original similarity decision below is untouched.
        categories = _category_conflict(written, cited["description"])
        category_conflict = categories if self.policy["category_conflict_is_mismatch"] else None
        if score >= cutoff and not measures_differ and category_conflict is None:
            return None
        if measures_differ:
            reason = "measurement_tokens_differ"
        elif category_conflict is not None:
            reason = "part_category_conflict"
        else:
            reason = "token_overlap_below_threshold"
        detail = {"written_description": written,
                  "catalogue_description": cited["description"],
                  "token_similarity": round(score, 4),
                  "threshold": cutoff,
                  "reason": reason,
                  "written_measures": sorted(written_measures),
                  "catalogue_measures": sorted(catalogue_measures),
                  "bom_pos": cited.get("bom_pos"),
                  "assembly_number": cited.get("assembly_number")}
        if category_conflict is not None:
            detail["written_category"] = category_conflict[0]
            detail["catalogue_category"] = category_conflict[1]
        return self._finding(
            SPEC_MISMATCH,
            "描述 %r 与目录描述 %r 不一致（相似度 %.3f）"
                    % (written, cited["description"], score),
            row, self._trace(cited, self.index.current, "catalogue_description_row"),
            detail)

    # -- a whole row -----------------------------------------------------
    def audit_row(self, row):
        found = []
        raw_part = row["values"].get("part_number")
        if raw_part is None:
            self.diagnostics["rows_without_part_number"] += 1
            return found
        part_key = self.index.part_key(raw_part)
        if not part_key:
            self.diagnostics["rows_without_part_number"] += 1
            return found
        if self.policy.get("require_digit_in_part_number") and not any(ch.isdigit() for ch in part_key):
            self.diagnostics["rows_skipped_no_digit"] += 1
            return found
        if (self.index.occurrences(part_key) and not self.index.occurrences(
                part_key, self.index.scope["document_version_id"])):
            self.diagnostics["historical_only_rows"].append({"sheet": row["sheet"], "row": row["row"]})
        identity = self._check_part_identity(row, part_key)
        if identity is not None:
            found.append(identity)
        issue = self._check_issue(row, part_key, check_lifecycle=identity is None)
        if issue is not None:
            found.append(issue)
        if identity is not None:
            return found  # a part that is not in the library cannot be spec- or quantity-checked
        for rule in (self._check_description, self._check_quantity):
            issue = rule(row, part_key)
            if issue is not None:
                found.append(issue)
        return found


def _format_number(value):
    if value is None:
        return "?"
    if float(value) == int(float(value)):
        return str(int(float(value)))
    return ("%.3f" % float(value)).rstrip("0").rstrip(".")


# ------------------------------------------------------------ workbook read
def _open_workbook(source, policy):
    """Preflight OOXML before invoking the workbook parser."""
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from zipfile import BadZipFile

    stats = workbook_input.inspect_workbook(source, policy["max_upload_bytes"])
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    elif not hasattr(source, "read"):
        source = str(source)
    try:
        workbook = load_workbook(filename=source, read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError, TypeError) as exc:
        raise AuditInputError("workbook_format", "工作簿无法解析，请重新保存为标准 Excel 文件") from exc
    if len(workbook.worksheets) != stats["sheets"]:
        workbook.close()
        raise AuditInputError("workbook_format", "工作表结构与 OOXML 目录不一致")
    return workbook, stats


def read_rows(workbook, policy):
    """Return a lazy row iterator and descriptors populated as sheets are read.

    A single pass discovers headers and emits records. The consumer owns the
    row budget; blank physical rows and cells are independently archive-bounded.
    """
    sheets = []

    def records():
        for sheet in workbook.worksheets:
            # The archive preflight checks actual coordinates; a stale dimension
            # metadata field must not silently hide real rows.
            sheet.reset_dimensions()
            mapping = {}
            columns = {}
            header_row = None
            for offset, values in enumerate(sheet.iter_rows(
                    max_col=workbook_input.MAX_COLUMNS, values_only=True), start=1):
                if header_row is None:
                    if offset > policy["header_scan_rows"]:
                        break
                    candidate = map_columns(values)
                    if "part_number" in candidate and len(candidate) >= 2:
                        mapping, header_row = candidate, offset
                        columns = {name: _as_text(values[index]) for name, index in mapping.items()}
                        sheets.append({"sheet": sheet.title, "header_row": header_row, "columns": columns})
                    continue
                if not any(value not in (None, "") for value in values):
                    continue
                record = {name: _json_safe(values[mapping[name]]) for name in FIELD_ORDER if name in mapping}
                yield {"sheet": sheet.title, "row": offset, "values": record, "headers": columns}
            if header_row is None:
                sheets.append({"sheet": sheet.title, "header_row": None, "columns": {}})

    return records(), sheets


def audit_workbook(source, db_path=None, policy=None, index=None, *, scope=None):
    """Audit one workbook against the frozen BOM library.

    source : a path, the raw .xlsx bytes, or a binary stream.
    db_path: evidence database; defaults to config.W3_VERSIONS_DB.
    policy : mapping merged over DEFAULT_POLICY (thresholds, severities).
    index  : a prebuilt EvidenceIndex, so a batch of workbooks loads the
             library once instead of per file.
    scope  : document_id, document_version_id, configuration_id; automatic
             resolution is permitted only when exactly one valid scope remains.
    """
    started = time.perf_counter()
    resolved = resolve_policy(policy)
    workbook, input_stats = _open_workbook(source, resolved)
    owns_index = index is None
    issues = []
    rows_scanned = 0
    rows_audited = 0
    sheets = []
    try:
        if index is None:
            index = EvidenceIndex(db_path, resolved, scope=scope)
        else:
            requested = audit_scope.validate_scope(scope)
            if any(index.scope[key] != value for key, value in requested.items()):
                raise AuditInputError("scope_mismatch", "预加载证据索引与请求范围不一致")
            if db_path is not None and Path(db_path).resolve() != index.db_path.resolve():
                raise AuditInputError("scope_mismatch", "预加载证据索引与请求证据库不一致")
            if any(index.policy[key] != resolved[key] for key in
                   ("current_lifecycle_states", "strip_raw_prefixes")):
                raise AuditInputError("scope_mismatch", "索引策略已变化，请重建证据索引")
            index.policy = resolved
        auditor = _Auditor(index, resolved)
        auditor.diagnostics["current_version"] = (index.current or {}).get("document_version_id")
        auditor.diagnostics["current_issue"] = (index.current or {}).get("issue")
        auditor.diagnostics["max_rows_hit"] = False
        auditor.diagnostics["oversized_field_rows"] = []
        auditor.diagnostics["formulas_without_cache"] = input_stats["formulas_without_cache"]
        data_rows, sheets = read_rows(workbook, resolved)
        try:
            for row in data_rows:
                if rows_scanned >= resolved["max_rows"]:
                    auditor.diagnostics["max_rows_hit"] = True
                    break
                rows_scanned += 1
                values = row["values"]
                if any(len(str(v)) > workbook_input.MAX_FIELD_CHARS for v in values.values()
                       if v is not None) or len(normalize_part(values.get("part_number"))) > workbook_input.MAX_PART_CHARS:
                    auditor.diagnostics["oversized_field_rows"].append(
                        {"sheet": row["sheet"], "row": row["row"]})
                    continue
                skipped_before = (auditor.diagnostics["rows_without_part_number"]
                                  + auditor.diagnostics["rows_skipped_no_digit"])
                issues.extend(auditor.audit_row(row))
                skipped_after = (auditor.diagnostics["rows_without_part_number"]
                                 + auditor.diagnostics["rows_skipped_no_digit"])
                if skipped_before == skipped_after:
                    rows_audited += 1
        finally:
            data_rows.close()
    finally:
        workbook.close()
        if owns_index and index is not None:
            index.close()
    for entry in sheets:
        if entry["header_row"] is None:
            auditor.diagnostics["sheets_without_header"].append(entry["sheet"])
    reasons = []
    if auditor.diagnostics["max_rows_hit"]:
        reasons.append("row_limit_reached")
    if auditor.diagnostics["sheets_without_header"]:
        reasons.append("unmapped_sheets")
    if rows_scanned != rows_audited:
        reasons.append("skipped_rows")
    if auditor.diagnostics["qty_not_numeric"]:
        reasons.append("invalid_quantity")
    if input_stats["formulas_without_cache"]:
        reasons.append("uncached_formulas")
    if auditor.diagnostics["historical_only_rows"]:
        reasons.append("historical_only_parts")
    if rows_audited == 0:
        reasons.append("no_auditable_rows")
    status = "INVALID" if rows_audited == 0 else ("PARTIAL" if reasons else "COMPLETE")
    coverage = {
        "status": status, "reasons": reasons,
        "review_ready": status == "COMPLETE",
        "rows_scanned": rows_scanned, "rows_audited": rows_audited,
        "skipped_rows": rows_scanned - rows_audited,
        "row_limit": resolved["max_rows"],
        "sheets_examined": len(sheets), "sheets_total": input_stats["sheets"],
    }
    by_code = {code: 0 for code in ISSUE_CODES}
    by_severity = {}
    for issue in issues:
        by_code[issue.code] = by_code.get(issue.code, 0) + 1
        by_severity[issue.severity] = by_severity.get(issue.severity, 0) + 1
    # Three DIFFERENT facts, counted separately. Rolling them into one
    # "complete rate" is what let an unrelated page look like a citation.
    trace_complete = sum(1 for issue in issues if issue.trace_status == TRACE_COMPLETE)
    trace_absent = sum(1 for issue in issues if issue.trace_status == TRACE_NO_COUNTERPART)
    trace_partial = sum(1 for issue in issues if issue.trace_status == TRACE_PARTIAL)
    citable = trace_complete + trace_partial
    summary = {
        "total_rows": rows_scanned,
        "audited_rows": rows_audited,
        "issue_count": len(issues),
        "by_code": by_code,
        "by_severity": by_severity,
        "by_trace_status": {
            TRACE_COMPLETE: trace_complete,
            TRACE_PARTIAL: trace_partial,
            TRACE_NO_COUNTERPART: trace_absent,
        },
        "needs_human_review": len(issues),
        "trace_complete": trace_complete,
        "trace_absent": trace_absent,
        "trace_partial": trace_partial,
        # "complete" is measured over the findings that CLAIM a citation, and
        # the absent ones are reported next to it instead of inside it.
        "trace_citable": citable,
        "trace_complete_rate": round(trace_complete / float(citable), 4) if citable else 1.0,
    }
    report = AuditReport(
        workbook={"name": _workbook_name(source), "sheets": sheets},
        issues=issues,
        rows_scanned=rows_scanned,
        rows_audited=rows_audited,
        summary=summary,
        diagnostics=auditor.diagnostics,
        policy=dict(resolved, severity=dict(resolved["severity"])),
        coverage=coverage,
        scope=index.scope_metadata(),
    )
    report.elapsed_ms = _now_ms(started)
    return report


def _workbook_name(source):
    if hasattr(source, "name"):
        return str(getattr(source, "name"))
    if isinstance(source, (bytes, bytearray)):
        return "<uploaded bytes>"
    return Path(source).name
