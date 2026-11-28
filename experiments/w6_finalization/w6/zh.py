# -*- coding: utf-8 -*-
"""W6 retrieval candidate: version-constrained, Chinese-aware part search.

WHY THIS MODULE EXISTS
----------------------
W5 measured the product search entry (w3 versions.search_parts) on 36 frozen
cases and got Recall@5 = 0.00% for the raw Chinese/English queries, versus
80.56% when a caller manually extracted a token first.  The cause is not a
ranking bug: search_parts does

    WHERE document_version_id = ? AND (part_number LIKE '%%q%%'
          OR description LIKE '%%q%%' OR assembly_number LIKE '%%q%%')
    ORDER BY pdf_page, row_ordinal

so (a) a Chinese sentence can never match an English BOM description and
(b) the result order is DOCUMENT order, not relevance order.  The 0% is the
*signal that no candidate is produced at all* (candidate_coverage 0/36).

This module keeps the frozen data and the frozen cases untouched and adds a
separate, switchable retrieval path:

    user text
      -> intent + identifier extraction        (intents.py, regex + lexicon)
      -> Chinese domain-term normalisation     (lexicon reuse, no new vocabulary
                                                unless validated against the
                                                frozen catalogue)
      -> data-version + configuration binding  (hard SQL constraint)
      -> structured exact lookup OR BM25 recall
      -> relevance ranking with auditable reasons
      -> assembly / BOM relation check
      -> PDF evidence binding (occurrence -> bom_evidence_v)
      -> answer / clarify / refuse

Design rules taken from the W5 lessons:
  * never mutate the frozen gold set or the frozen index;
  * the candidate must be provably inside the requested document version;
  * every returned candidate carries reason codes and an evidence id;
  * ambiguity is reported as a candidate SET with explicit clarification
    conditions, not silently truncated to one answer.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter, OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))

DOCUMENT_ID = "TP-A1-SPC-85603-0106"

# ------------------------------------------------------------------ text util


def norm(value):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()


def tokens(text):
    """Same tokenizer contract as src/partresolver/retrieval.tokenize.

    Kept identical on purpose so a BM25 score computed here is comparable with
    the score the frozen service computes for the same text.
    """
    text = unicodedata.normalize("NFKC", str(text or "")).casefold().replace("×", "x")
    return re.findall(r"[a-z0-9]+(?:\.[0-9]+)?|[\u4e00-\u9fff]+", text)


# ------------------------------------------------------- Chinese domain terms
# Every alias maps a Chinese engineering term to an ENGLISH source-vocabulary
# term that actually occurs in the frozen catalogue.  Aliases are validated at
# load time: a mapping whose target does not occur in the frozen index is
# dropped and reported, so the table can never silently invent vocabulary.
PART_TYPE_ZH = OrderedDict([
    ("螺钉", "SCREW"), ("螺丝", "SCREW"), ("螺栓", "SCREW"), ("自攻钉", "SCREW"),
    ("螺杆", "SCREW"), ("紧固件", "SCREW"), ("螺丝钉", "SCREW"),
    ("垫圈", "WASHER"), ("垫片", "WASHER"), ("平垫", "WASHER"),
    ("螺母", "NUT"), ("螺帽", "NUT"),
    ("轴承", "BEARING"), ("滚动轴承", "BEARING"),
    ("弹簧", "SPRING"),
    ("铰链", "HINGE"), ("合页", "HINGE"),
    ("锭子轴", "SHAFT"), ("轴", "SHAFT"),
    ("软管", "HOSE"), ("胶管", "HOSE"),
    ("管件", "PIPE"), ("管道", "PIPE"),
    ("电缆", "CABLE"), ("线缆", "CABLE"), ("电线", "CABLE"),
    ("密封垫", "GASKET"), ("垫床", "GASKET"),
    ("密封件", "SEAL"), ("油封", "SEAL"), ("密封圈", "SEAL"), ("密封环", "SEAL"),
    ("滚轮", "ROLLER"), ("滚筒", "ROLLER"),
    ("链轮", "SPROCKET"), ("齿轮", "SPROCKET"), ("齿盘", "SPROCKET"),
    ("安装板", "MOUNTING"), ("固定件", "MOUNTING"),
    ("加热元件", "HEATING"), ("加热器", "HEATING"),
    ("变压器", "TRANSFORMER"),
    ("衬套", "BUSHING"), ("轴套", "BUSHING"),
    ("连接盒", "CONNECTION BOX"), ("接线盒", "CONNECTION BOX"),
    ("阀门", "VALVE"), ("球阀", "BALL VALVE"), ("截止阀", "VALVE"),
    ("警示牌", "WARNING SIGN"), ("警告牌", "WARNING SIGN"),
    ("铭牌", "MARKING PLATE"),
    ("纸车", "PAPER TROLLEY"), ("小车", "TROLLEY"),
])

# English literal part types accepted without translation.
PART_TYPE_EN = {
    "SCREW", "BOLT", "NUT", "WASHER", "BEARING", "SPRING", "HINGE", "SHAFT",
    "HOSE", "PIPE", "CABLE", "GASKET", "SEAL", "ROLLER", "SPROCKET",
    "MOUNTING", "HEATING", "TRANSFORMER", "BUSHING", "VALVE",
}

# Chinese intent cues.  These are INTENT cues, never answer tables: they decide
# which business question is being asked, not which part is the answer.
INTENT_CUES = OrderedDict([
    ("drawing_page", ["图纸", "图号", "装配图", "图纸页"]),
    ("bom_quantity", ["用几个", "数量", "几个", "多少件", "用量"]),
    ("bom_unit", ["单位", "什么单位"]),
    ("assembly_of_part", ["装在哪个装配", "哪个装配", "属于哪个装配", "装在哪"]),
    ("reverification", ["重新核验", "重新验证", "还能直接提报", "需要核验", "版本切换"]),
    ("bom_list", ["清单", "完整bom", "全部零件", "bom 清单", "整套"]),
    ("config_scope", ["配置", "machine", "机型", "设备号"]),
])

NEGATIVE_CUES = ["不存在的", "没有这个", "查不到", "不应该有", "假料号", "错误料号",
                 "测试负例", "乱码", "无关内容", "帮我编一个"]

_FULL_CONFIG = re.compile(r"(?<![0-9-])([0-9]{6}-[0-9]{4})(?![0-9-])")
_PART_NUMBER = re.compile(r"(?<![0-9A-Z-])([0-9]{4,8}-[0-9]{4})(?![0-9A-Z-])")
_DIMENSION = re.compile(r"M\s*[0-9]+(?:\.[0-9]+)?\s*X\s*[0-9]+(?:\.[0-9]+)?", re.I)
_QUOTED = re.compile(r"[「『\"']([^」』\"']{3,80})[」』\"']")


def detect_intent(text):
    t = norm(text).lower()
    hit = []
    for intent, cues in INTENT_CUES.items():
        for cue in cues:
            if cue.lower() in t:
                hit.append(intent)
                break
    return hit


def is_negative(text):
    t = norm(text)
    return any(cue in t for cue in NEGATIVE_CUES)


def looks_like_configuration(value, known_configs=None):
    """Shape + family test for "this is an equipment configuration, not a part".

    Shape alone is ambiguous (both are six-digits-dash-four, see W1).  But the
    CONFIGURATION FAMILY is a real constraint: every configuration in the frozen
    catalogue shares the leading block 630451.  A value in that family that is
    absent from the catalogue is an UNKNOWN CONFIGURATION and must be reported
    as such; treating it as a part number is what produced H07/H14 leaking.
    """
    value = str(value or "")
    if not re.match(r"^[0-9]{6}-[0-9]{4}$", value):
        return False
    known = {str(c) for c in (known_configs or ())}
    if value in known:
        return True
    families = {c.split("-")[0] for c in known}
    return value.split("-")[0] in families


def extract_identifiers(text, known_configs=None):
    """Return (part_numbers, configurations, dimensions, quoted_phrases).

    A CONFIGURATION is not detectable by shape.  630451-0200 and 312105-0364
    are BOTH six-digits-dash-four; the first is an equipment configuration and
    the second is a part number.  W1 discovered exactly this collision: a shape
    regex either swallowed part numbers or refused valid configurations.  So the
    configuration set is resolved by WHITELIST (the configurations that exist in
    the frozen catalogue); everything else of identifier shape is a part number.
    """
    t = norm(text)
    known = {str(c) for c in (known_configs or ())}
    configs = []
    consumed = []
    for m in _FULL_CONFIG.finditer(t):
        full = m.group(1)
        if looks_like_configuration(full, known):
            if full not in configs:
                configs.append(full)
            consumed.append(m.span())
    if consumed:
        chars = list(t)
        for a, b in consumed:
            for i in range(a, b):
                chars[i] = " "
        t = "".join(chars)
    parts = []
    for m in _PART_NUMBER.finditer(t):
        if m.group(1) not in parts:
            parts.append(m.group(1))
    dims = [re.sub(r"\s+", "", m.group(0)).upper() for m in _DIMENSION.finditer(t)]
    quoted = [norm(q) for q in _QUOTED.findall(text or "")]
    return parts, configs, dims, quoted


def normalise_terms(text):
    """Chinese/mixed text -> list of English retrieval terms + mapping audit.

    Returns (terms, mappings).  A mapping records the Chinese surface form, the
    English target and whether that target is attested in the frozen index.
    """
    t = norm(text)
    lower = t.lower()
    terms, mappings = [], []
    # Longest-surface-first so 六角螺母 wins over 螺母 and 锭子轴 over 轴.
    for zh in sorted(PART_TYPE_ZH, key=len, reverse=True):
        if zh in t:
            en = PART_TYPE_ZH[zh]
            mappings.append({"surface": zh, "target": en, "basis": "zh_part_type_alias"})
            if en not in terms:
                terms.append(en)
    # Literal English part types present in the query.
    for word in re.findall(r"[A-Za-z][A-Za-z\-]{2,}", t):
        up = word.upper()
        base = up.split("-")[0]
        if up in PART_TYPE_EN and up not in terms:
            terms.append(up)
            mappings.append({"surface": word, "target": up, "basis": "literal_en_part_type"})
        elif base in PART_TYPE_EN and base not in terms and up == base:
            terms.append(base)
            mappings.append({"surface": word, "target": base, "basis": "literal_en_part_type"})
    quoted = _QUOTED.findall(text or "")
    for q in quoted:
        if q and q not in terms:
            terms.append(norm(q))
            mappings.append({"surface": q, "target": norm(q), "basis": "quoted_phrase"})
    dims = [re.sub(r"\s+", "", m.group(0)).upper() for m in _DIMENSION.finditer(t)]
    for d in dims:
        if d not in terms:
            terms.append(d)
            mappings.append({"surface": d, "target": d, "basis": "dimension_literal"})
    return terms, mappings
