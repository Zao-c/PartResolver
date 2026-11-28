# -*- coding: utf-8 -*-
"""Scripted model provider with schema validation.

R03 does not call a remote model. The provider is deterministic, and every
suggestion it makes is validated against a schema BEFORE it can influence the
case. A suggestion that fails validation is dropped with a reason; it is never
silently coerced.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from partresolver import policy

SCHEMA = {
    "type": "object",
    "required": ["intent", "claims", "confidence"],
    "additionalProperties": False,
    "properties": {
        "intent": {"enum": ["lookup_part", "list_bom", "clarify"]},
        "claims": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "part_number": {"type": ["string", "null"]},
                "configuration": {"type": ["string", "null"]},
                "position": {"type": ["string", "null"]},
                "size": {"type": ["string", "null"]},
                "version_hint": {"type": ["string", "null"]},
            },
        },
        # confidence is REQUIRED and must be a real number: null is not a valid
        # "unknown confidence" encoding here, it is a malformed suggestion.
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "note": {"type": ["string", "null"]},
    },
}


class SchemaError(ValueError):
    pass


def validate(suggestion) -> dict:
    """Minimal, explicit validator (no external jsonschema dependency).

    Returns the normalised suggestion or raises SchemaError naming the field.
    """
    if not isinstance(suggestion, dict):
        raise SchemaError("suggestion must be an object")
    for key in suggestion:
        if key not in SCHEMA["properties"]:
            raise SchemaError("unknown field: %s" % key)
    for key in SCHEMA["required"]:
        if key not in suggestion:
            raise SchemaError("missing required field: %s" % key)
    if suggestion["intent"] not in SCHEMA["properties"]["intent"]["enum"]:
        raise SchemaError("intent not one of %s" % SCHEMA["properties"]["intent"]["enum"])
    claims = suggestion["claims"]
    if not isinstance(claims, dict):
        raise SchemaError("claims must be an object")
    allowed = SCHEMA["properties"]["claims"]["properties"]
    for key, value in claims.items():
        if key not in allowed:
            raise SchemaError("unknown claim: %s" % key)
        if value is not None and not isinstance(value, str):
            raise SchemaError("claim %s must be a string or null" % key)
    # type checks that the earlier version skipped:
    note = suggestion.get("note")
    if note is not None and not isinstance(note, str):
        raise SchemaError("note must be a string or null, got %s" % type(note).__name__)
    conf = suggestion["confidence"]
    # bool is a subclass of int in Python; reject it explicitly. None is rejected
    # too: the schema says "number", so null is malformed, not "unknown".
    if isinstance(conf, bool) or not isinstance(conf, (int, float)):
        raise SchemaError("confidence must be a number, got %s"
                          % ("null" if conf is None else type(conf).__name__))
    if not (0 <= conf <= 1):
        raise SchemaError("confidence must be within [0, 1]")
    return suggestion


def scripted(text):
    """Deterministic 'understanding' of a maintenance sentence.

    Not a language model: a small set of rules that is stable for tests. The
    point of R03 is the contract around the suggestion, not the suggestion.
    """
    raw = str(text or "")
    lower = raw.lower()
    claims = {"part_number": None, "configuration": None, "position": None,
              "size": None, "version_hint": None}
    import re

    m = re.search(r"(?<![0-9-])([0-9]{6}-[0-9]{4})(?![0-9-])", raw)
    if m:
        token = m.group(1)
        # a configuration claim must be worded like one; otherwise it is a part
        if any(c in raw[max(0, m.start() - 8):m.end() + 12] for c in ("配置", "configuration")):
            claims["configuration"] = token
        else:
            claims["part_number"] = token
    m = re.search(r"(?:pos\.?|position|位号)\s*[:：]?\s*([A-Za-z]?\d+(?:\.\d+)?)", raw, re.IGNORECASE)
    if m:
        claims["position"] = m.group(1).upper()
    m = re.search(r"\bM\d+(?:[Xx]\d+)?\b", raw)
    if m:
        claims["size"] = m.group(0).upper()
    if "issue-b" in lower:
        claims["version_hint"] = "issue-B"
    elif "2003" in lower:
        claims["version_hint"] = "2003"

    # Intent is about what the user WANTS, so the BOM wording wins even when the
    # identifier looks like an assembly rather than a part number.
    wants_bom = any(k in raw for k in ("BOM", "bom", "清单", "明细", "零件"))
    intent = "list_bom" if wants_bom else "lookup_part"
    # Only a LOOKUP needs an identifier to be actionable. A BOM listing is
    # actionable from the sentence itself, so it must not be demoted to clarify
    # just because no part number was extracted.
    if intent == "lookup_part" and not any(
            claims[k] for k in ("part_number", "configuration", "position")):
        intent = "clarify"
    return {"intent": intent, "claims": claims,
            "confidence": 0.5 if intent == "clarify" else 0.9,
            "note": "scripted provider (no remote model)"}


def suggest(text, validator=validate):
    """Produce and validate. A failure is reported, never swallowed."""
    raw = scripted(text)
    try:
        return {"ok": True, "suggestion": validator(raw)}
    except SchemaError as exc:
        return {"ok": False, "error": str(exc), "raw": raw}


def apply_claims(base_constraints, suggestion, principal_id):
    """Merge validated claims into constraints, keeping the server authoritative.

    The provider can SUGGEST a configuration; policy.require decides whether the
    caller may bind it. Nothing here trusts the suggestion's confidence.
    """
    claims = dict((suggestion or {}).get("claims") or {})
    merged = dict(base_constraints or {})
    if claims.get("configuration"):
        merged["argument_configuration"] = claims["configuration"]
    if claims.get("position"):
        merged["position_claim"] = claims["position"]
    if claims.get("size"):
        merged["size_claims"] = [claims["size"]]
    return merged
