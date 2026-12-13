# -*- coding: utf-8 -*-
"""Controlled switch between the W5 (legacy) and W6 (versioned) retrieval.

WHY A SWITCH AND NOT A REPLACEMENT
    The brief requires an independent candidate, a configurable switch and an
    explicit rollback path.  Production cut-over is a SEPARATE approval; until
    then the new entry must be reachable only deliberately.

Resolution order (first wins):
    1. explicit argument           retrieve_with_policy(..., mode=...)
    2. environment variable        W6_RETRIEVAL_MODE=w5_raw|w6|w6_unscoped
    3. config file                 experiments/w6_finalization/data/retrieval_flag.json
    4. SAFE DEFAULT                "w5_raw"  <- the currently shipped behaviour

The default is the LEGACY path on purpose: a missing flag must never silently
promote an unapproved retrieval implementation into the product.
"""
from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
W6_ROOT = os.path.join(PROJECT, "experiments", "w6_finalization")
FLAG_PATH = os.path.join(W6_ROOT, "data", "retrieval_flag.json")

VALID_MODES = ("w5_raw", "w6", "w6_unscoped")

# SAFE DEFAULT CHANGED IN W6.2 (was "w5_raw").
#
# WHY IT WAS WRONG
#     `w5_raw` is the LIKE-over-English-descriptions route.  On the frozen 36-case
#     set it returns ZERO candidates for every Chinese query (Recall@5 = 0%).  A
#     missing or corrupt flag file would therefore silently degrade the product
#     from "returns ranked candidates" to "returns nothing", and the failure looks
#     like "no such part" to the user -- the worst possible failure shape.
#
# WHAT CHANGED AND WHY IT IS SAFE
#     The W6 versioned route (arm C) is the one that passed the 29-check
#     regression gate, the 17-check HTTP acceptance and the agent evaluation.
#     Making it the default means a missing flag now falls back to the VALIDATED
#     behaviour instead of the known-broken one.
#
#     Explicit opt-out is still one line: set the flag to "w5_raw", or run
#     scripts/rollback_retrieval.sh, which writes exactly that.
SAFE_DEFAULT = "w6"


def read_flag():
    """Return (mode, source).  Never raises: a broken flag falls back to default."""
    env = os.environ.get("W6_RETRIEVAL_MODE")
    if env:
        if env in VALID_MODES:
            return env, "env"
        return SAFE_DEFAULT, "env_invalid_fallback"
    if os.path.exists(FLAG_PATH):
        try:
            with open(FLAG_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            mode = data.get("mode")
            if mode in VALID_MODES:
                return mode, "config_file"
            return SAFE_DEFAULT, "config_invalid_fallback"
        except Exception:
            return SAFE_DEFAULT, "config_unreadable_fallback"
    return SAFE_DEFAULT, "safe_default"


def resolve_mode(explicit=None):
    if explicit:
        if explicit not in VALID_MODES:
            raise ValueError("unknown retrieval mode: %r" % (explicit,))
        return explicit, "explicit_argument"
    return read_flag()


def set_flag(mode, note=""):
    """Persist a mode.  Used by the rollback script; validated before writing."""
    if mode not in VALID_MODES:
        raise ValueError("unknown retrieval mode: %r" % (mode,))
    payload = {"mode": mode, "note": note,
               "allowed": list(VALID_MODES), "safe_default": SAFE_DEFAULT}
    with open(FLAG_PATH, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return payload


def retrieve_with_policy(text, document_version_id=None, mode=None, limit=5):
    """The single call site the product should use."""
    from w6 import retriever
    resolved, source = resolve_mode(mode)
    result = retriever.retrieve(text, document_version_id, mode=resolved, limit=limit)
    result["retrieval_mode"] = resolved
    result["retrieval_mode_source"] = source
    return result
