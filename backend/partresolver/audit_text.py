"""Part identifiers, description comparison and category vocabulary."""
from __future__ import annotations

import re
import unicodedata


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
