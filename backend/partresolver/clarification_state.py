"""Evidence-backed selections scoped to the latest case observation."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from . import evidence, retrieve

_APPLY = (
    r"(?:就)?(?:申请|建单)(?:这个|这件|这一项|刚才选的)"
    r"|(?:就)?(?:按|用)(?:刚才|之前|上轮)选的(?:来)?(?:申请|建单)"
    r"|(?:这个|刚才选的)(?:就)?(?:申请|建单)"
)
_REQUEST = re.compile(_APPLY)
_QUANTITY = r"(?P<quantity>[0-9]+(?:\.[0-9]+)?)\s*件"
_COMPLETE_REQUEST = re.compile(
    rf"(?:请(?:帮我)?\s*)?(?:{_APPLY})(?:[\s，,：:]*{_QUANTITY})?[\s。！!]*"
)
_EDITION = r"(?<![0-9-])(?:issue[-_ ]B|2003)(?![0-9-])"
_EDITION_RE = re.compile(_EDITION, re.IGNORECASE)
_SELECTION = re.compile(
    rf"(?:我)?(?:就|请)?(?:选择|选定|确认|选|用|定)\s*"
    rf"(?:(?:位号|pos\.?|position)\s*[:：]?\s*)?"
    rf"(?P<choice>{_EDITION}|[A-Z]?\d+(?:\.\d+)?)"
    rf"(?:[\s，,：:]+{_QUANTITY})?[\s。！!]*",
    re.IGNORECASE,
)
_CLAIMS = {
    "clarification_selection_required": "请先明确选择料号、版次和 BOM 位号。",
    "clarification_scope_changed": "本轮包含新的描述或证据范围，请重新确认料号、版次和 BOM 位号。",
    "clarification_quantity_required": "请明确本次要申请多少件。",
    "invalid_quantity": "申请数量不合法：整件类单位必须是正整数，可拆分单位最多两位小数。",
}


@dataclass(frozen=True)
class Turn:
    query: str
    version: Optional[str]
    parsed: dict
    choice: Optional[dict] = None
    quantity: Optional[float] = None
    problem: Optional[dict] = None


def application_requested(text):
    return bool(_REQUEST.search(text or ""))


def _problem(code):
    return {"code": code, "clarification": {"ask": _CLAIMS[code]}}


def _quantity_is_legal(quantity, state, selected):
    """Apply the writer's unit-aware quantity rule at the conversational entry.

    The unit is taken from the request context first and from the selected row
    second, mirroring how the draft is built; an absent unit keeps the default
    件, so a bare "0.5" is refused rather than accepted as half a part.
    """
    from . import request as request_mod
    unit = state.get("request_unit") or (selected or {}).get("unit")
    try:
        request_mod.validate_quantity(quantity, unit)
    except request_mod.DraftRefused:
        return False
    return True


def _same_version(version, selected):
    try:
        return evidence.resolve_version(version) == evidence.resolve_version(selected)
    except ValueError:
        return False


def resolve_turn(state, latest, version, configuration, asset_id):
    """Resolve a new turn against the acting principal's immediately prior turn."""
    raw = state.get("requested_text") or ""
    if state.get("requested_text_inherited"):
        return Turn(raw, version, {})
    previous = {}
    # Legacy convenience IDs are shared defaults. A conversational selection
    # is available only in an explicitly addressed case thread.
    if (latest and latest["reporter_principal"] == state.get("principal_id")
            and state.get("thread_id") not in (None, "", "WORKBENCH", "THREAD-DEMO")):
        previous = latest.get("parsed") or {}
    scope = previous.get("clarification_scope")
    selected = previous.get("clarification_selection")
    if application_requested(raw):
        match = _COMPLETE_REQUEST.fullmatch(raw.strip())
        # Preserve a clean scope for a later selection. Novel or conflicting
        # text consumes the previous selection by recording an empty revision.
        if not match:
            return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
        if not selected:
            parsed = {"clarification_scope": scope} if scope else {}
            return Turn(raw, version, parsed, problem=_problem("clarification_selection_required"))
        position = state.get("selected_position") if state.get("position_supplied") else None
        occurrence = state.get("requested_occurrence_id")
        explicit_version = state.get("clarification_version_supplied") and version is not None
        if ((explicit_version and not _same_version(version, selected["document_version_id"]))
                or configuration != selected["configuration"]
                or asset_id != selected["asset_id"]
                or (position and str(position).upper() != selected["position"])
                or (occurrence and occurrence != selected["occurrence_id"])):
            return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
        text_quantity = match["quantity"]
        explicit_quantity = state.get("request_quantity") if state.get("quantity_supplied") else None
        try:
            quantity = float(text_quantity if text_quantity is not None else explicit_quantity)
            if explicit_quantity is not None and float(explicit_quantity) != quantity:
                return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
        except (ValueError, TypeError, OverflowError):
            quantity = selected.get("quantity") if explicit_quantity is None else None
        if quantity is None:
            return Turn(raw, version, previous, problem=_problem("clarification_quantity_required"))
        # The same unit-aware rule the writer applies, enforced at the
        # conversational entry point too: "0.5 件" must be refused HERE, before
        # a confirmation or a draft exists, not silently rounded into an order.
        if not _quantity_is_legal(quantity, state, selected):
            return Turn(raw, version, {}, problem=_problem("invalid_quantity"))
        return Turn(selected["query"], selected["document_version_id"], {},
                    choice=selected, quantity=quantity)

    supplemental = _SELECTION.fullmatch(raw.strip())
    if supplemental and scope:
        if configuration != scope["configuration"] or asset_id != scope["asset_id"]:
            return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
        claim = supplemental["choice"]
        claimed_version = retrieve.version_from_text(claim)
        if claimed_version:
            if (state.get("clarification_version_supplied") and version is not None
                    and not _same_version(version, claimed_version)):
                return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
            query = f"{_EDITION_RE.sub(' ', scope['query']).strip()} {claimed_version}"
            version = claimed_version
        else:
            if (state.get("clarification_version_supplied")
                    and not _same_version(version, scope["version"])):
                return Turn(raw, version, {}, problem=_problem("clarification_scope_changed"))
            query = f"{retrieve.without_positions(scope['query'], scope['positions'])} Pos {claim}"
        quantity = supplemental["quantity"]
        scope = {**scope, "query": query, "version": version, "positions": []}
        return Turn(query, version, {"clarification_scope": scope,
                                     "clarification_quantity": float(quantity) if quantity else None})

    scope = {"query": raw, "version": retrieve.version_from_text(raw) or version,
             "configuration": configuration, "asset_id": asset_id,
             "positions": []}
    return Turn(raw, version, {"clarification_scope": scope})


def record_outcome(state, out):
    """Emit observation metadata only for scope or selection outcomes."""
    parsed = state.get("clarification_parsed") or {}
    scope = parsed.get("clarification_scope")
    if not scope:
        return None
    refs = out.get("candidate_refs")
    if refs is not None and out.get("retrieval_status"):
        positions = set(retrieve.positions_from_text(scope["query"]))
        positions.update(str(ref["bom_position"]).upper() for ref in refs if ref.get("bom_position"))
        parsed = {**parsed, "clarification_scope": {**scope, "positions": sorted(positions)}}
    check = out.get("check")
    if not check or check.get("verdict") != "passed" or state.get("confirmation_supplied"):
        return parsed
    refs = state.get("candidate_refs") or []
    if len(refs) != 1:
        return parsed
    ref = refs[0]
    position = str(ref.get("bom_position") or "").upper()
    if (not all(ref.get(key) for key in ("occurrence_id", "part_number", "assembly_number"))
            or not position or state.get("retrieval_status") == "answer_assembly_bom"):
        return parsed
    query = scope["query"]
    positional = set(retrieve.positions_from_text(query) + retrieve.bare_positions_in(query, [position]))
    if not (position in positional or (state.get("position_supplied")
            and str(state.get("selected_position")).upper() == position)
            or retrieve.version_from_text(query)):
        return parsed
    query = f"{retrieve.without_positions(query, [position])} Pos {position}"
    return {**parsed, "clarification_selection": {
        "part_number": ref["part_number"], "position": position,
        "document_version_id": state["resolved_version"],
        "assembly_number": ref["assembly_number"], "occurrence_id": ref["occurrence_id"],
        "configuration": scope["configuration"], "asset_id": scope["asset_id"],
        "query": query, "quantity": parsed.get("clarification_quantity"),
    }}
