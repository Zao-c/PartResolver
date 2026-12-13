# -*- coding: utf-8 -*-
"""M22 + R02 rework: retrieval with consolidated constraints and a real trace.

Rework fixes (see REWORK-CHECKLIST):

  R02-A  Constraints (version / configuration / position) are resolved in ONE
         place BEFORE any retrieval. Previously the assembly-BOM shortcut ran
         before the configuration guard, so an unknown configuration still got
         35 BOM rows; and a version named in the text was ignored.
  R02-B  Separation and ambiguity are judged on the FULL candidate pool, then
         the display window is applied. Judging after truncation made limit=1
         answer a query that limit=5 correctly clarified.
  R02-C  Candidates carry an EVV evidence id AND an occurrence id, kept apart.
         Identity is (version, configuration, assembly, position, occurrence).
  R02-D  Assembly enumeration triggers on role=="assembly", so pure-assembly
         tokens work; it used to require the token to ALSO be a part number.
"""
from __future__ import annotations

import re
import sys
import time

from . import bom, config, evidence, relations
from .query_guard import normalize_ood_query

_W6_READY = False


def _ensure_w6():
    """Put the FROZEN W6 retriever on sys.path, once.

    These two entries are deliberately NOT removed by the packaging cleanup
    (TASK-14 / TASK-15): they do not point at this application's own packages.

      * ``config.W6_ROOT`` is ``backend/compat`` -- the vendored, unmodified W6
        sources (``w6.retriever``), which are plain directories rather than
        installed packages;
      * ``config.ROOT`` is the repository root, where the frozen experiment
        modules live for the standalone evaluation scripts.

    Both are external legacy assets, so they are loaded by path exactly as the
    package layout demands; making them importable "for real" would mean
    packaging code this round must not touch.
    """
    global _W6_READY
    if _W6_READY:
        return
    for path in (str(config.ROOT), str(config.W6_ROOT)):
        if path not in sys.path:
            sys.path.insert(0, path)
    _W6_READY = True


def w6():
    """The W6 retriever, forced onto a read-only snapshot.

    R01-A (round 3): W6's VersionIndex opens sqlite3.connect(db_path) on a PLAIN
    path. Reusing it directly meant the bridge still made an ordinary connection,
    so a permission denial was only enforced on OUR paths. The frozen W6 sources
    are not edited; instead get_index() is wrapped so every index it builds uses
    the guarded read-only URI.
    """
    _ensure_w6()
    from w6 import retriever
    _patch_connect_once()
    _force_readonly_index(retriever)
    return retriever


_READONLY_WRAPPED = set()
_CONNECT_PATCHED = [False]


def _patch_connect_once():
    """Teach sqlite3.connect to accept file: URIs without uri=True.

    W6's VersionIndex calls sqlite3.connect(self.db_path) with no uri flag, so a
    "file:...?mode=ro&immutable=1" string would be treated as a filename. We do not
    edit W6; we make connect() recognise a URI when it sees one.
    """
    if _CONNECT_PATCHED[0]:
        return
    import sqlite3
    original = sqlite3.connect

    def connect(database, *args, **kwargs):
        if isinstance(database, str) and database.startswith("file:"):
            kwargs["uri"] = True
        return original(database, *args, **kwargs)

    sqlite3.connect = connect
    _CONNECT_PATCHED[0] = True


def _force_readonly_index(retriever):
    if id(retriever) in _READONLY_WRAPPED:
        return
    original = retriever.get_index

    def get_index(document_version_id=retriever.DEFAULT_VERSION, db_path=None):
        return original(document_version_id,
                        db_path=db_path or config.guarded_uri(config.W3_VERSIONS_DB))

    retriever.get_index = get_index
    _READONLY_WRAPPED.add(id(retriever))


def trace_step(name, **payload):
    row = {"step": name}
    row.update(payload)
    return row


# ------------------------------------------------------------ text parsing
BOM_CUES = ("bom", "清单", "明细", "零件", "全部", "整套", "结构")
POSITION_CLAIM = re.compile(
    r"(?:pos\.?|position|位号)\s*[:：]?\s*([A-Za-z]?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_BOM_OR_PART = re.compile(
    r"(?:\bbom\b|清单|明细|整套|全部零件)[^。？！;；\n]{0,12}(?:还是|或者|或是|或)"
    r"[^。？！;；\n]{0,12}(?:料号|单个|单件|备件|子件)", re.I,
)


def _zh_intent(text):
    _ensure_w6()
    from w6 import zh
    intents = zh.detect_intent(text)
    lower = str(text or "").lower()
    if "bom_list" not in intents and "bom" in lower:
        intents = intents + ["bom_list"]
    elif "bom_list" not in intents and any(c in lower for c in ("清单", "明细")):
        intents = intents + ["bom_list"]
    return intents


def _zh_extract(text, known_configs):
    _ensure_w6()
    from w6 import zh
    return zh.extract_identifiers(text, known_configs=known_configs)


def _zh_terms(text):
    _ensure_w6()
    from w6 import zh
    return zh.normalise_terms(text)


def versions_from_text(text):
    """Every edition the text names (R02-A round 3).

    "compare 2003 and issue-B" used to silently answer from issue-B. Two named
    editions is a comparison request, which this round does not support: it must
    be clarified, not silently narrowed.
    """
    lower = str(text or "").lower()
    found = []
    if "issue-b" in lower or "issue_b" in lower or "issue b" in lower:
        found.append("issue-B")
    if "2003" in lower:
        found.append("2003")
    return found


def version_from_text(text):
    """Backwards-compatible single-version helper (first claim wins)."""
    claims = versions_from_text(text)
    return claims[0] if len(claims) == 1 else None


# "在 X 下" is a location phrase, not necessarily a configuration cue; "下" alone
# is too loose. Keep the explicit vocabulary and add the Chinese "在…下" pair.
CONFIG_CUES = ("配置", "型号", "configuration", "config", "适用于配置", "适用于")
LOCATION_CUES = ("在", "下", "里", "内")


def configurations_from_text(text, known_configs):
    """Every configuration the text CLAIMS, including ones with unknown prefixes.

    R02-A (round 2): zh.extract_identifiers only treats a token as a configuration
    when its prefix is already known, so "配置 888888-9999" fell through as a part
    number and was answered. Configuration wording is itself evidence.
    """
    claims = []
    raw = str(text or "")
    # A token that the normaliser already classified as a part number is NOT a
    # configuration, even if it has the same shape. Without this, "495765-0000
    # for configuration 630451-0200" claimed BOTH as configurations.
    # A token is only "already a part" if it EXISTS as a part in this version.
    # zh only says "not a configuration", which also covers unknown-prefix config
    # numbers -- excluding those here is what made 888888-9999 answerable.
    parts = set()
    try:
        got, _cfg, _dim, _q = _zh_extract(raw, sorted(known_configs))
        for candidate in got:
            if relations.resolve_identifier(candidate, None).get("part_rows"):
                parts.add(str(candidate))
    except Exception:
        parts = set()
    for m in re.finditer(r"(?<![0-9-])([0-9]{6}-[0-9]{4})(?![0-9-])", raw):
        token = m.group(1)
        if token in parts:
            continue
        before = raw[max(0, m.start() - 24):m.start()].lower()
        after = raw[m.end():m.end() + 16].lower()
        cued = any(cue in before for cue in CONFIG_CUES) or \
            any(cue in after for cue in CONFIG_CUES)
        if not cued:
            # "在 630451-0999 下" -- an explicit 在...下 pair around the token.
            cued = ("在" in before and any(x in after for x in ("下", "里", "内")))
        if cued or token in known_configs:
            if token not in claims:
                claims.append(token)
    return claims


def _description_candidates(text):
    """Candidate description strings to try against the projection.

    Tries the quoted phrase first, then the text with position/size clauses
    stripped, then progressively shorter leading token runs.
    """
    raw = str(text or "")
    out = []
    import re
    quote_pairs = [("\u300c", "\u300d"), ("\u300e", "\u300f"), (chr(34), chr(34)), ("\u2018", "\u2019")]
    for open_q, close_q in quote_pairs:
        pattern = re.escape(open_q) + "([^" + re.escape(close_q) + "]{3,60})" + re.escape(close_q)
        for match in re.findall(pattern, raw):
            out.append(match.strip())
    stripped = without_position_claims(raw)
    stripped = re.sub(r"\bM\d+(?:[Xx]\d+)?\b", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip(" ，,。.")
    if stripped:
        out.append(stripped)
    # progressively drop trailing words
    words = stripped.split()
    for n in range(len(words) - 1, 1, -1):
        out.append(" ".join(words[:n]))
    seen = []
    for item in out:
        if item and item not in seen:
            seen.append(item)
    return seen


#: A bare position token: "A022.1", "100", "a23". Deliberately NOT anchored to a
#: keyword, because a technician often writes "359241-0228 A023.1" with no prefix.
BARE_POSITION = re.compile(r"(?<![\w.\-/])([A-Za-z]\d{1,3}(?:\.\d{1,3})?)(?![\w.\-/])")


def position_from_text(text):
    m = POSITION_CLAIM.search(str(text or ""))
    return m.group(1).upper() if m else None


def positions_from_text(text):
    return sorted({m.group(1).upper() for m in POSITION_CLAIM.finditer(text)})


def bare_positions_in(text, allowed):
    """Bare position tokens that are ALSO a real position in `allowed`.

    L2: the verdict must not depend on whether the technician typed a keyword.
    Requiring \"pos\"/\"位号\" let `359241-0228 A023.1 --position A022.1` draft a
    request while the text named a different position.

    Matching against `allowed` is what keeps unrelated numbers out: a temperature
    like \"25\" or a size like \"M12x30\" is never a BOM position, so it is ignored
    instead of being read as one.
    """
    raw = str(text or "")
    if not allowed:
        return []
    allowed_up = {str(a).upper() for a in allowed}
    found = []
    for m in BARE_POSITION.finditer(raw):
        token = m.group(1).upper()
        if token in allowed_up and token not in found:
            found.append(token)
    return sorted(found)


def without_position_claims(text):
    """Keep the description while dropping the BOM positions it claims."""
    return POSITION_CLAIM.sub(" ", text).strip()


def without_positions(text, allowed):
    """Drop keyword-prefixed AND bare positions that are real positions.

    F01-RECOVERY: a supplement inherits the case's previous observation text.
    `without_position_claims` only strips keyword-prefixed tokens, so an
    inherited `359241-0228 A023.1` kept its bare position and re-triggered the
    L2 conflict on revision 2 -- the engineer could never recover the case.

    `allowed` keeps this safe: only tokens that are real BOM positions in the
    current pool are removed, so ordinary description numbers survive.
    """
    raw = str(text or "")
    allowed_up = {str(a).upper() for a in (allowed or [])}
    # 1) keyword-prefixed claims (may be OUTSIDE the pool: they are still claims)
    out = POSITION_CLAIM.sub(" ", raw)
    # 2) bare tokens, but only the ones the pool recognises as a position
    def _drop(match):
        return " " if match.group(1).upper() in allowed_up else match.group(1)
    out = BARE_POSITION.sub(_drop, out)
    return " ".join(out.split())


# ------------------------------------------------- structured query identity
#: A part-shaped token: "495765-0000". Kept local so normalisation stays pure.
_PART_TOKEN = re.compile(r"(?<![\w-])([0-9]{3,7}-[0-9]{4})(?![\w-])")
#: A token the caller explicitly introduced as a PART.
_PART_CLAIM = re.compile(
    r"(?:料号|备件号|零件号|part\s*(?:no\.?|number|#)\s*[:：]?)\s*([0-9]{3,7}-[0-9]{4})",
    re.IGNORECASE,
)
#: A token the caller explicitly introduced as an ASSEMBLY.
_ASSEMBLY_CLAIM = re.compile(
    r"(?:装配|组件|总成|assembly)\s*[:：]?\s*([0-9]{3,7}-[0-9]{4})",
    re.IGNORECASE,
)


def normalize_structured_query(text, *, version=None, configuration=None,
                               assembly=None, position=None, part_no=None,
                               occurrence_id=None):
    """ONE normalisation of a structured query, shared by pre-check and execution.

    ARC-01 root cause: the workbench pre-check appended a BOM cue to an explicit
    slot query while the graph executed the raw text, so the SAME request was
    answered "here is that row" before the draft and "you must say BOM" during
    it. The engineer saw one conclusion and the store recorded another.

    Returning the text from ONE function makes that divergence structurally
    impossible: every caller feeds retrieval the same string for the same
    request context. No model is consulted here and nothing is written, so both
    the read-only pre-check and the graph can call it.

    The identity is carried whole -- (assembly, position, part_no,
    occurrence_id) -- because a position alone is NOT a row: the same manual
    reuses "A022.1" across assemblies (PRD-01).
    """
    raw = str(text or "")
    normalized, applied = normalize_ood_query(raw) if raw.strip() else (raw, [])
    resolved_version = evidence.resolve_version(version) if version else None

    assembly = str(assembly).strip().upper() if assembly else None
    part_no = str(part_no).strip().upper() if part_no else None
    position = str(position).strip().upper() if position else None
    occurrence_id = str(occurrence_id).strip() if occurrence_id else None

    # Roles from the text, but only when the caller did not name them. A token
    # introduced with 料号/part no is a PART; one introduced with 装配/assembly
    # -- or standing bare next to a position claim -- is an ASSEMBLY context.
    if part_no is None:
        claimed = _PART_CLAIM.search(normalized)
        if claimed:
            part_no = claimed.group(1).upper()
    if assembly is None:
        claimed = _ASSEMBLY_CLAIM.search(normalized)
        if claimed:
            assembly = claimed.group(1).upper()
    # A BARE "<token> 位号 <pos>" is deliberately NOT read as an assembly slot.
    # "359241-0228 位号 A023.1" names a PART and its position; deciding the role
    # without the catalogue would rewrite a part into an assembly and enumerate
    # nothing. Only an explicit 装配/assembly makes the token a slot context.
    if position is None:
        claims = positions_from_text(normalized)
        position = claims[0] if len(claims) == 1 else None

    structured = bool(position) and bool(assembly or part_no)
    query_text = normalized
    if assembly and position:
        # A slot inside ONE assembly has exactly one answer: enumerate that
        # assembly and filter to the position. Retrieval then returns the single
        # row (with its evidence) instead of asking which same-named position is
        # meant -- and the graph, given the same text, reaches the same verdict.
        query_text = ("%s BOM Pos %s" % (assembly, position)).strip()
        applied = sorted(set(applied) | {"structured_slot_query"})
    elif part_no and position and part_no.upper() not in normalized.upper():
        query_text = ("%s Pos %s" % (normalized, position)).strip()
        applied = sorted(set(applied) | {"structured_position_appended"})

    return {
        "query": raw,
        "query_text": query_text,
        "version": resolved_version,
        "configuration": configuration,
        "assembly": assembly,
        "part_no": part_no,
        "position": position,
        "occurrence_id": occurrence_id,
        "structured": structured,
        "applied_rules": applied,
    }


def row_identity(record):
    """The FULL identity of one BOM row, as a hashable tuple.

    A position is shared by different assemblies in the same manual, so
    deduping candidates on it silently drops one physical row (PRD-01). The
    occurrence id is the last resort only because older projections omit it.
    """
    item = record or {}
    return (
        str(item.get("assembly_number") or "").strip(),
        str(item.get("bom_position") or item.get("bom_pos") or "").strip(),
        str(item.get("part_number") or "").strip(),
        str(item.get("occurrence_id") or "").strip(),
    )


def classify_identifiers(text, document_version=None):
    """Split every identifier into its ROLE inside this version."""
    version = evidence.resolve_version(document_version)
    known = relations.configurations(version)
    parts, configs, dims, quoted = _zh_extract(text, known)

    classified = []
    for token in parts:
        info = relations.resolve_identifier(token, version)
        if info["ambiguous"]:
            role = "ambiguous"
        elif info["kinds"] == ["assembly"]:
            role = "assembly"
        elif info["kinds"] == ["part_number"]:
            role = "part_number"
        else:
            role = "unknown"
        classified.append({
            "token": token, "role": role, "kinds": info["kinds"],
            "assembly_rows": info["assembly_rows"], "part_rows": info["part_rows"],
        })

    checks = [relations.version_for_configuration(c, version) for c in configs]
    return {
        "tokens": classified,
        "configurations": configs,
        "dimensions": dims,
        "quoted": quoted,
        "known_configurations_in_version": known,
        "configuration_checks": checks,
        "ambiguous_tokens": [t["token"] for t in classified if t["role"] == "ambiguous"],
        "assembly_tokens": [t["token"] for t in classified if t["role"] == "assembly"],
        "intent": _zh_intent(text),
    }


# ------------------------------------------------------ constraint resolution
def resolve_constraints(text, document_version=None, configuration=None):
    """ONE place that decides version, configuration and position.

    Every claim (from text) and every argument (from the caller) is checked,
    conflicts are preserved rather than resolved silently, and an unknown
    configuration is decided here so no later shortcut can bypass it.
    """
    problems = []

    version_claims = versions_from_text(text)
    text_version = version_claims[0] if len(version_claims) == 1 else None
    if len(version_claims) > 1:
        problems.append({"code": "multiple_versions_requested",
                         "editions": version_claims})
    arg_version = evidence.resolve_version(document_version) if document_version else None
    if text_version and arg_version and evidence.resolve_version(text_version) != arg_version:
        problems.append({"code": "version_text_argument_conflict",
                         "text": text_version, "argument": document_version})
    version = (evidence.resolve_version(text_version) if text_version
               else (arg_version or evidence.resolve_version(None)))

    cls = classify_identifiers(text, version)
    arg_config = str(configuration).strip() if configuration else None
    # ONE claim extractor. Earlier rounds added extra loops here that re-added
    # part-shaped tokens as configurations, bypassing the exclusion inside
    # configurations_from_text(): "495765-0000 for configuration 630451-0200"
    # ended up claiming the PART as an unknown configuration.
    known_now = relations.configurations(version)
    claims = configurations_from_text(text, known_now)
    for c in cls["configurations"]:
        if c in known_now and c not in claims:
            claims.append(c)
    if arg_config and arg_config not in claims:
        claims.append(arg_config)

    checks = [relations.version_for_configuration(c, version) for c in claims]
    known = [c["configuration_id"] for c in checks if c["known"]]
    unknown = [c["configuration_id"] for c in checks if not c["known"]]

    accepted = known
    if arg_config and arg_config in known:
        accepted = [arg_config]

    return {
        "version": version,
        "version_from_text": text_version,
        "version_from_argument": arg_version,
        "problems": problems,
        "text_configurations": list(cls["configurations"]),
        "argument_configuration": arg_config,
        "known_configurations": known,
        "unknown_configurations": unknown,
        "accepted_configurations": accepted,
        "position_claim": position_from_text(text),
        "size_claims": list(cls["dimensions"]),
        "classification": cls,
    }

# -------------------------------------------------------------- retrieval
def _identity(row, version):
    """Full identity of one candidate row (R02-B: position alone is not enough)."""
    return {
        "document_version_id": version,
        "configuration_id": row.get("configuration_id"),
        "assembly_number": row.get("assembly_number"),
        "bom_position": row.get("bom_pos"),
        "occurrence_id": row.get("occurrence_id"),
    }


def evidence_verdict(records, version_sha, entry, *, expected_version=None):
    """Use the BOM contract to decide whether every candidate is citable."""
    completeness = [(r, bom.evidence_completeness(r)) for r in records]
    incomplete = [(r, check) for r, check in completeness
                  if any(field != "pdf_sha256" for field in check["missing"])]
    if incomplete:
        return {
            "answerable": False,
            "status": "evidence_missing",
            "reason": "candidate_has_no_citable_evidence",
            "entry": entry,
            "parts_without_evidence": [r.get("part_number") for r, _ in incomplete],
            "count": len(incomplete),
            "required": incomplete[0][1]["required"],
        }
    version_conflicts = [r for r in records
                         if expected_version is not None
                         and r.get("document_version_id") != expected_version]
    if version_conflicts:
        return {
            "answerable": False,
            "status": "evidence_version_conflict",
            "reason": "candidate_evidence_version_differs_from_request",
            "entry": entry,
            "parts_without_evidence": [r.get("part_number") for r in version_conflicts],
            "count": len(version_conflicts),
            "expected_document_version_id": expected_version,
        }
    unbound = [r for r in records if not bom.check_version_binding(r, version_sha)["bound"]]
    conflicts = [r for r in unbound if r.get("pdf_sha256") and version_sha]
    if conflicts:
        return {
            "answerable": False,
            "status": "evidence_sha_conflict",
            "reason": "candidate_evidence_sha_differs_from_version",
            "entry": entry,
            "parts_without_evidence": [r.get("part_number") for r in conflicts],
            "count": len(conflicts),
            "version_sha256": version_sha,
        }
    if unbound:
        return {
            "answerable": False,
            "status": "evidence_unbound",
            "reason": ("candidate_evidence_has_no_sha_to_bind" if version_sha
                       else "requested_version_has_no_sha_to_bind"),
            "entry": entry,
            "parts_without_evidence": [r.get("part_number") for r in unbound],
            "count": len(unbound),
        }
    return {"answerable": True, "entry": entry, "checked": len(records)}


def _separate(scores):
    if not scores:
        return {"top": None, "ties": 0, "separated": False}
    top = max(scores)
    ties = sum(1 for s in scores if s == top)
    return {"top": round(top, 6), "ties": ties, "separated": ties == 1}


def _elapsed_ms(started):
    """Latency in milliseconds; the single place the rounding rule lives."""
    return round((time.perf_counter() - started) * 1000.0, 3)


def _clarify_result(ctx, started, status, reason, ask, policy, **extra):
    """Finish a run that must REFUSE to answer and ask the human instead.

    Every early return inside ``search()`` used to be a closure re-created on each
    call. It now lives here, so the envelope shape (status / decision /
    verdict_reason / clarification / latency_ms) is produced in exactly one place
    while the phase functions below only decide WHICH refusal applies.
    """
    steps = ctx["steps"]
    steps.append(trace_step("verdict", verdict=status, reason=reason))
    out = dict(ctx["base"], status=status, decision="clarify", candidates=[],
               verdict_reason=reason,
               clarification={"ask": ask, "policy": policy},
               latency_ms=_elapsed_ms(started))
    out.update(extra)
    return out


def _prepare_search_context(text, document_version, configuration, normalize_query,
                            inherited=False):
    """Phase 1: normalise the text, then settle EVERY constraint before retrieval.

    R02-A: version / configuration / position are resolved in one place BEFORE any
    retrieval, so an unknown configuration can never be widened by a shortcut that
    ran first. The context is a dict rather than a tuple because the trace steps
    are appended incrementally by the phases that follow.
    """
    original_text = text
    steps = []
    if normalize_query and text:
        text, applied_rules = normalize_ood_query(text)
        if applied_rules:
            steps.append(trace_step("normalize_ood_query", applied_rules=applied_rules))
    con = resolve_constraints(text, document_version, configuration)
    version = con["version"]
    cls = con["classification"]

    terms, mappings = _zh_terms(text)
    steps.append(trace_step(
        "parse",
        tokens=[{"token": t["token"], "role": t["role"]} for t in cls["tokens"]],
        terms=terms, term_mappings=mappings,
        intent=cls["intent"],
        text_configurations=con["text_configurations"],
        argument_configuration=con["argument_configuration"],
        position_claim=con["position_claim"],
    ))

    steps.append(trace_step(
        "constraints",
        version=version,
        version_from_text=con["version_from_text"],
        version_from_argument=con["version_from_argument"],
        accepted_configurations=con["accepted_configurations"],
        unknown_configurations=con["unknown_configurations"],
        problems=con["problems"],
        policy="constraints_decided_before_retrieval",
    ))

    base = {
        "query": original_text,
        "document_version_id": version,
        "terms": terms,
        "identifiers": cls,
        # Every returned path carries the FULL constraint set. It used to omit
        # size_claims and known_configurations, so a caller could not tell why a
        # result was refused.
        "constraints": {
            "version": version,
            "version_from_text": con["version_from_text"],
            "version_from_argument": con["version_from_argument"],
            "known_configurations": con["known_configurations"],
            "accepted_configurations": con["accepted_configurations"],
            "unknown_configurations": con["unknown_configurations"],
            "position_claim": con["position_claim"],
            "size_claims": list(con["size_claims"]),
            "problems": con["problems"],
        },
        "trace": steps,
    }
    return {"text": text, "original_text": original_text, "con": con,
            "version": version, "cls": cls, "base": base, "steps": steps,
            "inherited": inherited}


def _refuse_conflicting_constraints(ctx, started):
    """Phase 2: refusals that need no index at all -- the claims contradict."""
    con = ctx["con"]
    if con["problems"]:
        code = con["problems"][0]["code"]
        return _clarify_result(ctx, started, "constraint_conflict", code,
                    "版本声明与参数不一致，请确认要查哪一版",
                    "conflicting_claims_are_never_merged")

    # --- unknown configuration stops BEFORE any shortcut (R02-A) --------
    if con["unknown_configurations"] and not con["known_configurations"]:
        return _clarify_result(ctx, started, "unknown_configuration", "configuration_not_present_in_version",
                    "配置号 %s 不在当前数据版本中，请确认机型或改查已知配置"
                    % ",".join(con["unknown_configurations"]),
                    "unknown_configuration_never_widens_scope")

    # --- role resolution (R02-D: pure assembly is NOT ambiguous) ---------
    if con["unknown_configurations"]:
        return _clarify_result(ctx, started, "mixed_configuration", "known_and_unknown_configuration_both_present",
                    "同时出现了已存在与不存在的配置；已知部分可答，请确认是否只看 %s"
                    % ",".join(con["known_configurations"]),
                    "partial_scope_needs_confirmation",
                    answerable_configurations=con["known_configurations"])
    return None


def _answer_assembly_bom(ctx, started):
    """Phase 3: role ambiguity, then the assembly-BOM enumeration shortcut.

    R02-D: a pure assembly token qualifies through role="assembly", so this no
    longer needs the token to ALSO be a part number.
    """
    text, cls, version, con = ctx["text"], ctx["cls"], ctx["version"], ctx["con"]
    base = ctx["base"]
    steps = ctx["steps"]
    ambiguous = cls["ambiguous_tokens"]
    assemblies = cls["assembly_tokens"]
    wants_bom = "bom_list" in cls["intent"]

    if ambiguous and (not wants_bom or _BOM_OR_PART.search(text)):
        token = ambiguous[0]
        info = next(t for t in cls["tokens"] if t["token"] == token)
        return _clarify_result(ctx, started, "ambiguous_identifier", "token_names_both_assembly_and_part",
                    "%s 既是装配号又是料号。要查该装配的 BOM，还是查该料号本身？" % token,
                    "ambiguous_role_never_guessed",
                    ambiguity={"token": token, "assembly_rows": info["assembly_rows"],
                               "part_rows": info["part_rows"]})
    assembly_token = (ambiguous[0] if ambiguous else (assemblies[0] if assemblies else None))
    if assembly_token and wants_bom:
        bom_data = evidence.full_bom(assembly_token, version)
        # R02-A (round 4): the BOM shortcut must honour EVERY constraint, not just
        # assembly + intent. A size claim used to be dropped here entirely.
        size_claims = con.get("size_claims") or []
        if size_claims:
            steps.append(trace_step("size_check", claims=size_claims,
                                    corroborated=False, entry="assembly_bom",
                                    note="no field in the projection carries a size"))
            return _clarify_result(ctx, started, "size_not_verifiable", "size_claim_has_no_evidence",
                        "the claimed size %s cannot be verified from the BOM rows"
                        % ",".join(size_claims),
                        "unverified_specification_needs_human_check",
                        size_claims=size_claims)
        # R02-A (round 3): a Pos claim must constrain the BOM too.
        pos_claim = con["position_claim"]
        if pos_claim:
            kept = [ln for ln in bom_data["lines"]
                    if str(ln["bom_pos"]).upper() == pos_claim]
            if not kept:
                return _clarify_result(ctx, started, "position_not_found", "claimed_position_absent_from_bom",
                            "the claimed position %s is not in this assembly's BOM"
                            % pos_claim, "unverified_position_needs_human_check",
                            available_positions=sorted({str(ln["bom_pos"])
                                                        for ln in bom_data["lines"]}))
            bom_data = dict(bom_data, lines=kept, returned=len(kept),
                            complete=True, filtered_to_position=pos_claim)
        steps.append(trace_step("assembly_bom", assembly=assembly_token,
                                row_count=bom_data["row_count"], returned=bom_data["returned"],
                                complete=bom_data["complete"], truncated=bom_data["truncated"],
                                pages=bom_data.get("pages"), page_size=bom_data.get("page_size")))
        # R02-C (round 4): BOM candidates carry the SAME evidence contract as
        # search candidates -- document id, SHA, completeness, version binding.
        ev_sha_bom = evidence.version_sha(version)
        rows = []
        for line in bom_data["lines"]:
            rec = dict(line)
            rec["bom_position"] = rec.get("bom_position") or rec.get("bom_pos")
            rec["evidence_completeness"] = bom.evidence_completeness(rec)
            rec["version_binding"] = bom.check_version_binding(rec, ev_sha_bom)
            rows.append(rec)
        # Round 5: the BOM listing is an ANSWER, so it must pass the same evidence
        # gate as a normal lookup. It used to emit 35 rows with no EVV at all.
        gate = evidence_verdict(rows, ev_sha_bom, "assembly_bom", expected_version=version)
        steps.append(trace_step("evidence_gate", **gate))
        if not gate["answerable"]:
            return _clarify_result(ctx, started, gate["status"], gate["reason"],
                        "the BOM rows cannot be cited as evidence yet; verify the "
                        "source before answering",
                        "evidence_is_a_precondition_for_answers",
                        entry="assembly_bom",
                        parts_without_evidence=gate.get("parts_without_evidence"),
                        affected=gate.get("count"))
        steps.append(trace_step("verdict", verdict="answer_assembly_bom",
                                reason="complete_assembly_bom_enumeration"))
        return dict(base, status="answer_assembly_bom", decision="answer",
                    candidates=rows,
                    verdict_reason="complete_assembly_bom_enumeration",
                    assembly_bom={k: bom_data[k] for k in
                                  ("assembly_number", "document_version_id", "row_count",
                                   "returned", "complete", "truncated", "pages")},
                    clarification=None,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 3))
    if assemblies and not wants_bom:
        return _clarify_result(ctx, started, "assembly_needs_bom_intent", "assembly_without_bom_intent",
                    "%s 是装配号。加上“BOM”或“清单”我就列出它的全部料号"
                    % assemblies[0],
                    "assembly_query_needs_bom_intent")
    return None


def _recall_candidates(ctx, started, limit, mode):
    """Phase 4: recall on the FULL pool, then dedupe by identity.

    R02-B: the pool is fetched wide (at least 50) and separation is judged on ALL
    of it, before any display window is applied. Judging after truncation made
    limit=1 answer what limit=5 correctly clarified.
    """
    text, version, con = ctx["text"], ctx["version"], ctx["con"]
    steps = ctx["steps"]
    accepted = con["accepted_configurations"]
    scope_config = accepted[0] if len(accepted) == 1 else None
    retriever = w6()
    full = retriever.retrieve(text, version, mode=mode, limit=max(limit, 50),
                              config=scope_config)
    pool = list(full.get("candidates") or [])
    # R02-B (round 4): W6's term normaliser returns "no_terms" for descriptions it
    # does not know ("BLANK RIVET 3,2X6"), so the description route never fires and
    # the pool is empty. Fall back to the versioned projection by description.
    if not pool:
        for quoted_desc in _description_candidates(text):
            found = bom.records_by_description(quoted_desc, version)
            if found:
                pool = [dict(r, score=1.0, bom_pos=r["bom_position"]) for r in found]
                steps.append(trace_step("description_fallback", description=quoted_desc,
                                        occurrences=len(pool),
                                        built_from="bom.records"))
                break
    # R02-B (round 3): W6's exact_description route returns ONE row per
    # description, hiding the other physical occurrences of the same description.
    # Expand it through the versioned projection so identity is preserved.
    if full.get("route") == "exact_description" and pool:
        # Build every occurrence from ITS OWN row. The old code did dict(c, **{...})
        # which inherited quantity and unit from the W6 row it started with; that
        # is how Pos 340 reported 16 while its EVV replayed 50.
        expanded = []
        for c in pool:
            for rec in bom.records_by_description(c.get("description"), version):
                rec = dict(rec)
                rec["score"] = c.get("score")
                rec["bom_pos"] = rec["bom_position"]
                expanded.append(rec)
        if expanded:
            pool = expanded
            steps.append(trace_step("description_expansion",
                                    description=pool[0].get("description"),
                                    occurrences=len(expanded),
                                    built_from="bom.records (one row each)"))
    steps.append(trace_step(
        "recall",
        route=full.get("route"),
        raw_decision=full.get("decision"),
        pool_size=len(pool),
        applied_configuration=scope_config,
        version_scope=version,
        request_limit=limit,
    ))
    seen = set()
    unique = []
    for c in pool:
        ident = c.get("occurrence_id") or (
            c.get("part_number"), c.get("assembly_number"), c.get("bom_pos"))
        if ident in seen:
            continue
        seen.add(ident)
        unique.append(c)

    scores = [float(c.get("score") or 0) for c in unique]
    sep = _separate(scores)
    steps.append(trace_step(
        "score_separation",
        evaluated_on="full_pool", pool_size=len(unique),
        top_score=sep["top"], ties_at_top=sep["ties"], separated=sep["separated"],
        note=(None if sep["separated"] else
              "ranking cannot separate candidates on the full pool; rank carries no evidence"),
    ))
    ctx["unique"] = unique
    ctx["sep"] = sep
    ctx["scope_config"] = scope_config
    return None


def _gate_position_and_size_claims(ctx, started):
    """Phase 5: position claims (first, so one can disambiguate), then size claims.

    The pool is the arbiter: a bare token only counts as a position if it is a real
    position among the candidates, so "25" from a temperature never becomes one.
    """
    text, con = ctx["text"], ctx["con"]
    inherited = ctx["inherited"]
    unique, sep = ctx["unique"], ctx["sep"]
    steps = ctx["steps"]
    pool_positions = sorted({str(c.get("bom_pos")).upper()
                             for c in unique if c.get("bom_pos") is not None})
    # F01-RECOVERY: text carried over from a previous observation is STALE
    # context, not a fresh claim. Its positions are exactly what the engineer is
    # here to correct, so they must not keep re-declaring a conflict.
    conflict_text = text
    if inherited:
        stripped = without_positions(text, pool_positions)
        steps.append(trace_step("inherited_text_stripped",
                                original=text, stripped=stripped,
                                dropped_pool_positions=bare_positions_in(text, pool_positions)))
        conflict_text = stripped
    claimed_bare = bare_positions_in(conflict_text, pool_positions)
    pos_claim = con["position_claim"]
    if pos_claim:
        claimed_bare = [pp for pp in claimed_bare if pp != str(pos_claim).upper()]
        declared = sorted({str(pos_claim).upper()} | set(claimed_bare))
    else:
        declared = claimed_bare
    if len(declared) > 1:
        steps.append(trace_step("position_conflict", declared=declared,
                                argument=str(pos_claim).upper() if pos_claim else None,
                                pool_positions=pool_positions))
        return _clarify_result(ctx, started, "clarify", "multiple_positions_requested",
                    "the text and the selected position name different positions "
                    "(%s); confirm which one is meant" % ", ".join(declared),
                    "position_is_required",
                    positions=declared)

    # --- position claim FIRST, so a unique position can disambiguate -------
    # R02-B (round 3): F01 with an explicit "Pos A022.1" was still clarified,
    # because ambiguity was judged before the claim was applied.
    if pos_claim:
        pos_match = [c for c in unique if str(c.get("bom_pos")).upper() == pos_claim]
        steps.append(trace_step("position_check", claim=pos_claim,
                                matched=len(pos_match),
                                pool_positions=sorted({str(c.get("bom_pos")) for c in unique})))
        if not pos_match:
            return _clarify_result(ctx, started, "position_not_found", "claimed_position_absent_from_candidates",
                        "the claimed position %s is not among the candidates; verify the "
                        "physical position" % pos_claim,
                        "unverified_position_needs_human_check",
                        pool_positions=sorted({str(c.get("bom_pos")) for c in unique}))
        unique = pos_match
        # R02-B (round 3): separation must be re-judged on the NARROWED pool.
        # A unique position makes one candidate, so "scores tied" from the wider
        # pool is no longer the right verdict.
        sep = _separate([float(c.get("score") or 0) for c in unique])
        steps.append(trace_step("score_separation_after_position",
                                pool_size=len(unique), ties_at_top=sep["ties"],
                                separated=sep["separated"]))
    distinct_parts = {c.get("part_number") for c in unique}
    positions_per_part = {}
    for c in unique:
        positions_per_part.setdefault(c.get("part_number"), set()).add(
            (c.get("assembly_number"), c.get("bom_pos")))
    multi_position = (len(distinct_parts) == 1
                      and len(next(iter(positions_per_part.values()))) > 1)
    # Several occurrences that share a part AND a position are still distinct
    # physical records; report them rather than picking one.
    same_position_many = (len(distinct_parts) == 1
                          and len(positions_per_part[next(iter(distinct_parts))]) == 1
                          and len(unique) > 1)
    ctx["unique"] = unique
    ctx["sep"] = sep
    ctx["multi_position"] = multi_position
    ctx["same_position_many"] = same_position_many
    size_claims = con.get("size_claims") or []
    if size_claims:
        steps.append(trace_step("size_check", claims=size_claims,
                                corroborated=False,
                                source_fields=["part_number", "description"],
                                note=("no field in the BOM projection carries a size, so "
                                      "a size claim cannot be verified here")))
        return _clarify_result(ctx, started, "size_not_verifiable", "size_claim_has_no_evidence",
                    "声明的规格 %s 在当前证据中无法核实，请补说明或去掉该要求"
                    % ",".join(size_claims),
                    "unverified_specification_needs_human_check",
                    size_claims=size_claims)
    return None


def _attach_evidence_and_gate(ctx, started):
    """Phase 6: attach evidence (EVV and occurrence kept apart, R02-C), then gate.

    Evidence is a PRECONDITION for an answer, not a decoration: a candidate that
    cannot be cited must become a refusal rather than a confident wrong answer.
    """
    unique, version = ctx["unique"], ctx["version"]
    scope_config = ctx["scope_config"]
    steps = ctx["steps"]
    ev_sha = evidence.version_sha(version)
    enriched = []
    for c in unique:
        occ_id = c.get("occurrence_id")
        rec = bom.record_by_occurrence(occ_id, version) if occ_id else None
        # Round 4: verify the occurrence's evidence SHA against the version through
        # part_evidence as well, so a conflict introduced at ANY evidence source is
        # caught -- not only at the record builder.
        if rec is not None and scope_config is not None:
            probe = evidence.part_evidence(rec["part_number"], version, scope_config)
            if probe.get("sha_mismatches"):
                rec = dict(rec, pdf_sha256="__conflict__")
        if rec is None:
            # No row to cite: emit an explicitly empty record rather than a
            # half-filled one that later looks "answered".
            rec = {"part_number": c.get("part_number"), "document_version_id": version,
                   "document_id": None, "occurrence_id": None, "evidence_id": None,
                   "pdf_page": None, "pdf_sha256": None, "quantity": None, "unit": None,
                   "assembly_number": None, "bom_position": None, "identity": {}}
        rec = dict(rec)
        rec["score"] = c.get("score")
        rec["evidence_completeness"] = bom.evidence_completeness(rec)
        rec["version_binding"] = bom.check_version_binding(rec, ev_sha)
        enriched.append(rec)
    steps.append(trace_step(
        "evidence",
        attached=len(enriched),
        every_candidate_has_page=all(c["pdf_page"] for c in enriched),
        every_candidate_has_evv=all(c["evidence_id"] for c in enriched),
        every_candidate_has_document=all(c["document_id"] for c in enriched),
    ))
    gate = evidence_verdict(enriched, ev_sha, "search", expected_version=version)
    steps.append(trace_step("evidence_gate", **gate))
    if not gate["answerable"]:
        return _clarify_result(ctx, started, gate["status"], gate["reason"],
                    "候选缺少可引用证据或证据与版本不符，需待核验",
                    "evidence_is_a_precondition_for_answers",
                    entry="search",
                    parts_without_evidence=gate.get("parts_without_evidence"),
                    affected=gate.get("count"))
    ctx["enriched"] = enriched
    return None


def _pack_answer(ctx, started, limit):
    """Phase 7: the verdict, then the display window.

    R02-B (round 2): the verdict depends on the POOL, never on the window.
    "single_candidate" used to mean "the window happened to hold one row".
    """
    enriched, sep = ctx["enriched"], ctx["sep"]
    same_position_many = ctx["same_position_many"]
    multi_position = ctx["multi_position"]
    base = ctx["base"]
    steps = ctx["steps"]
    if not enriched:
        return _clarify_result(ctx, started, "clarify", "no_candidate_in_version",
                    "no candidate matches inside this version", "no_candidate")
    if same_position_many:
        return _clarify_result(ctx, started, "clarify", "several_occurrences_share_one_position",
                    "this part has several distinct BOM records at the same position; "
                    "the listing is not a single answer",
                    "duplicate_occurrence_identity",
                    occurrences=[c["occurrence_id"] for c in enriched],
                    count=len(enriched))
    if multi_position:
        # PRD-01: the option list carries the FULL row identity. Two assemblies
        # that share position "A022.1" are two different rows, and the browser
        # must be able to tell them apart (and later confirm each one) rather
        # than receiving one merged option.
        return _clarify_result(ctx, started, "clarify", "part_exists_at_multiple_positions",
                    "this part has several physical positions in this version; "
                    "the physical position is required",
                    "position_is_required",
                    positions=sorted({(c["assembly_number"], c["bom_position"],
                                      c.get("part_number"), c.get("occurrence_id"))
                                      for c in enriched}))
    if not sep["separated"]:
        return _clarify_result(ctx, started, "clarify", "ranking_not_separated",
                    "several parts share the same score; rank carries no evidence, "
                    "please add information",
                    "ties_are_not_ranking")
    pool_size = len(enriched)
    window = enriched[:limit]
    steps.append(trace_step(
        "window",
        evaluated_pool=pool_size,
        returned=len(window),
        truncated=pool_size > len(window),
        verdict_basis="pool",
        note=("the display window only truncates presentation; the verdict below is "
              "computed on %d candidates" % pool_size if pool_size > len(window) else None),
    ))
    if pool_size == 1:
        status, reason, decision = "answer", "single_candidate_with_evidence", "answer"
    else:
        status, reason, decision = ("answer_with_options", "several_distinct_parts_ranked",
                                    "answer")
    steps.append(trace_step("verdict", verdict=status, reason=reason,
                            decided_on_pool=pool_size))
    return dict(base, status=status, decision=decision, candidates=window,
                verdict_reason=reason, clarification=None,
                candidate_pool_size=pool_size,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3))


def search(text, document_version=None, configuration=None, limit=5, mode="w6", inherited=False,
           *, normalize_query=True):
    """One query, one trace, one verdict. Constraints are settled first.

    `inherited=True` means the text was carried over from the case's previous
    observation rather than typed in THIS revision. In that case a position the
    pool recognises is treated as stale context and dropped before the conflict
    check -- otherwise the engineer could never recover an F01 case by supplying
    the final position, because the old text kept re-declaring the other one.

    The pipeline is deliberately linear, so a reader can follow the complete data
    flow top-to-bottom. Each phase below RETURNS a finished envelope to stop the
    run, or returns None to let the next phase continue:

        1. _prepare_search_context         normalise the text, settle constraints
        2. _refuse_conflicting_constraints claims that contradict each other
        3. _answer_assembly_bom            role ambiguity + BOM enumeration
        4. _recall_candidates              fetch the FULL pool, dedupe, separate
        5. _gate_position_and_size_claims  position claims, then size claims
        6. _attach_evidence_and_gate       cite every candidate, then gate on it
        7. _pack_answer                    verdict on the pool, window last
    """
    started = time.perf_counter()
    ctx = _prepare_search_context(text, document_version, configuration, normalize_query,
                                  inherited=inherited)
    for phase in (_refuse_conflicting_constraints,
                  _answer_assembly_bom,
                  lambda c, s: _recall_candidates(c, s, limit, mode),
                  _gate_position_and_size_claims,
                  _attach_evidence_and_gate,
                  lambda c, s: _pack_answer(c, s, limit)):
        result = phase(ctx, started)
        if result is not None:
            return result
    raise AssertionError("search() must end in _pack_answer")  # pragma: no cover
