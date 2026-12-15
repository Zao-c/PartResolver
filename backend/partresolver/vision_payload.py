"""Parse and normalize structured visual-model responses, without I/O."""
from __future__ import annotations

import json
import math
import re

FENCE = "```"

_JSON_OBJECT = re.compile(r"\{.*\}", re.S)


def parse_model_json(content):
    """Tolerant JSON extraction: models wrap JSON in fences or in prose."""
    if not content:
        return None
    text = content.strip()
    if text.startswith(FENCE):
        text = text[len(FENCE):]
        if text.startswith("json"):
            text = text[4:]
        end = text.rfind(FENCE)
        if end > 0:
            text = text[:end]
        text = text.strip()
    candidates = [text]
    match = _JSON_OBJECT.search(text)
    if match:
        candidates.append(match.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed

    # A model that runs out of tokens leaves the object unterminated. Salvaging
    # the readable prefix keeps the rows it did emit, and the caller is told the
    # payload was repaired rather than complete.
    repaired = repair_truncated_json(candidates[0]) if candidates else None
    if repaired is None:
        return None
    repaired["_repaired"] = True
    return repaired


def repair_truncated_json(text):
    """Close only at completed top-level fields or array elements."""
    if not text or not text.startswith("{"):
        return None

    stack = []
    candidates = []
    in_string = False
    escaped = False
    for index, character in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif character == chr(92):
                escaped = True
            elif character == chr(34):
                in_string = False
            continue
        if character == chr(34):
            in_string = True
        elif character in "{[":
            stack.append(character)
        elif character in "}]":
            if not stack or stack[-1] != ("[" if character == "]" else "{"):
                return None
            stack.pop()
            if stack in (["{"], ["{", "["]):
                candidates.append((index + 1, tuple(stack)))
        elif character == "," and stack in (["{"], ["{", "["]):
            candidates.append((index, tuple(stack)))

    if not stack:
        return None

    for cut, open_at_cut in reversed(candidates):
        closing = "".join("]" if opener == "[" else "}" for opener in reversed(open_at_cut))
        try:
            parsed = json.loads(text[:cut] + closing)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


ROW_FIELDS = ("position", "part_number", "quantity", "unit", "description", "page_no")


def _cell_text(value):
    return "" if value is None else str(value).strip()


def normalize_rows(raw_rows, max_rows):
    """Coerce model rows into the fixed field set; drop objects with nothing."""
    rows = []
    for item in raw_rows[:max_rows]:
        if not isinstance(item, dict):
            continue
        row = {key: _cell_text(item.get(key)) for key in ROW_FIELDS}
        if any(row[key] for key in ROW_FIELDS):
            rows.append(row)
    return rows


COLUMN_SYNONYMS = (
    ("position", ("position", "pos", "pos.", "designation", "ref", "reference",
                  "item", "位号")),
    ("part_number", ("part number", "part no", "partno", "part", "material",
                     "料号", "件号")),
    ("quantity", ("qty", "quantity", "amount", "数量")),
    ("unit", ("unit", "uom", "un", "单位")),
    ("description", ("description", "designation text", "name", "描述", "名称")),
    ("page_no", ("page", "page no", "sheet", "页码", "页")),
)


def _column_roles(columns):
    """Map column index -> ROW_FIELD name, honouring the printed headers."""
    roles = {}
    for index, header in enumerate(columns):
        text = str(header or "").strip().lower()
        if not text:
            continue
        for field, synonyms in COLUMN_SYNONYMS:
            if field in roles.values():
                continue
            if text in synonyms or any(text.startswith(s) for s in synonyms if len(s) > 2):
                roles[index] = field
                break
    return roles


def normalize_table_rows(payload, max_rows):
    """Turn {columns, rows[[]]} into the same row dicts the BOM path returns.

    A table whose headers match no known field (a POSITION SUMMARY prints three
    columns called Sheet/Position/Sheet) still has to be reportable, so every
    row keeps its raw cells in "cells" and a readable join in "text". Dropping
    those rows because they lack a part number would hide exactly the content
    the fallback was invoked to recover.
    """
    columns = [_cell_text(column) for column in (payload.get("columns") or [])]
    raw_rows = payload.get("rows") or []
    roles = _column_roles(columns)

    rows = []
    for item in raw_rows[:max_rows]:
        if isinstance(item, dict):
            cells = [_cell_text(item.get(column)) for column in columns]
            if not any(cells):
                cells = [_cell_text(value) for value in item.values()]
        elif isinstance(item, (list, tuple)):
            cells = [_cell_text(cell) for cell in item]
        else:
            continue
        if not any(cells):
            continue
        row = dict.fromkeys(ROW_FIELDS, "")
        for index, field in roles.items():
            if index < len(cells):
                row[field] = cells[index]
        row["cells"] = cells
        row["text"] = " | ".join(cell for cell in cells if cell)
        rows.append(row)
    return rows


def _clamp_confidence(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, number)) if math.isfinite(number) else None


