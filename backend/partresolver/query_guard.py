"""Normalize part-number typos and parse model JSON with bounded repairs."""
from __future__ import annotations

import json
import re
from typing import Any

_PART = re.compile(
    r"(?<![A-Za-z0-9Ａ-Ｚａ-ｚ０-９])"
    r"([0-9０-９OoＯｏ]{5,7})([ \t\u00a0\u3000_/／＿\-－—–−]+)"
    r"([0-9０-９OoＯｏ]{4})(?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９])"
)
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_OCR_DIGITS = str.maketrans("OoＯｏ", "0000")
_DASHES = str.maketrans("－—–−", "----")
_TOOL_CALL = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>\Z", re.S)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```\Z", re.S | re.I)
_JSON_START = re.compile(r"[\[{]")
_TRAILING_BRACKET_TYPO = re.compile(r"\}\)\}?\Z")


def normalize_ood_query(text: str) -> tuple[str, list[str]]:
    """Repair only part-shaped spans. Preserve edition, position and other text."""
    applied = set()

    def replace_part(match: re.Match[str]) -> str:
        left, separator, right = match.groups()
        digits = (left + right).translate(_FULLWIDTH_DIGITS)
        if not any(c.isdecimal() for c in digits):
            return match[0]
        if digits != left + right:
            applied.add("fullwidth_digits")
        corrected = digits.translate(_OCR_DIGITS)
        if corrected != digits:
            applied.add("ocr_O_to_0")
        dash = separator.translate(_DASHES)
        if dash != separator:
            applied.add("fullwidth_dash")
        if dash != "-":
            applied.add("part_separator_to_hyphen")
        return f"{corrected[:len(left)]}-{corrected[len(left):]}"

    normalized = _PART.sub(replace_part, text)
    return normalized, sorted(applied)


def repair_model_json(raw_text: str) -> tuple[Any, list[str]]:
    """Parse JSON and report each successful repair. Schema validation belongs to callers."""
    text = (raw_text or "").strip()
    repairs = []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        for pattern, rule in ((_TOOL_CALL, "strip_tool_call_tags"), (_FENCE, "strip_code_fence")):
            wrapper = pattern.search(text)
            if wrapper:
                text = wrapper[1].strip()
                repairs.append(rule)
        start = _JSON_START.search(text)
        if start and start.start():
            text = text[start.start():]
            repairs.append("trim_leading_prose")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            ending = _TRAILING_BRACKET_TYPO.search(text)
            if ending is None:
                raise
            for suffix in ("}}", "}"):
                try:
                    parsed = json.loads(text[:ending.start()] + suffix)
                except json.JSONDecodeError:
                    continue
                repairs.append("fix_trailing_bracket_typo")
                break
            else:
                raise

    if isinstance(parsed, dict) and isinstance(parsed.get("refusal_code"), str):
        code = parsed["refusal_code"]
        if code != code.upper():
            parsed["refusal_code"] = code.upper()
            repairs.append("uppercase_refusal_code")
    return parsed, repairs
