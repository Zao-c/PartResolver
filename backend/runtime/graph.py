# -*- coding: utf-8 -*-
"""R03 graph: a maintenance case that survives process death.

Rework (round 2) — what changed and why
--------------------------------------
The first version kept the case INSIDE the graph state and never wrote to the
application's Case store. The acceptance proved the consequences:

  * process B resumed and the case id turned into CASE-DEMO, the version into
    issue-B: the CLI re-sent defaults instead of inheriting the stored values.
  * the checkpoint file held only checkpoints/writes tables -- no business rows.
  * two concurrent submissions both reported "revision 2"; one was lost.
  * a failed or budget-exhausted revision still carried the PREVIOUS revision's
    check=passed and a candidate.
  * engineering_check called evidence.full_bom() directly, bypassing call_tool().

Now the graph is a THIN layer over the Case store:
  * intake reads the case from the store, or creates it, and appends an
    observation revision with a compare-and-set on the revision number.
  * gather/check record their outcome onto the CURRENT revision only.
  * every read goes through call_tool(), so failure and budget are uniform.
"""
from __future__ import annotations

from contextlib import closing
from typing import Any, Dict, List, Optional, TypedDict

from partresolver import asset_context, bom, case, clarification_state, evidence, policy, retrieve

from . import provider as provider_mod
from .observability import timed


class CaseState(TypedDict, total=False):
    """Every key the graph may read or write MUST be declared here.

    Undeclared keys are silently dropped by LangGraph, which once made
    out-of-order input indistinguishable from a normal revision.
    """
    # identity (resolved from the store on resume, never re-defaulted)
    case_id: str
    case_origin: str
    thread_id: str
    principal_id: str
    # request
    requested_text: str
    routed_intent: Optional[str]
    requested_text_inherited: bool
    clarification_query: str
    clarification_parsed: dict
    clarification_version_supplied: bool
    requested_configuration: Optional[str]
    requested_version: Optional[str]
    asset_id: Optional[str]
    asset_context: Optional[Dict[str, Any]]
    # revision control
    applied_revision: int
    incoming_revision: Optional[int]
    expected_revision: int
    obs_revision: int
    # results
    observations: List[Dict[str, Any]]
    out_of_order: List[Dict[str, Any]]
    constraints: Dict[str, Any]
    candidate_refs: List[Dict[str, Any]]
    browsable_rows: int
    requires_position_selection: bool
    retrieval_decision: Optional[str]
    retrieval_status: Optional[str]
    resolved_version: Optional[str]
    evidence_gate: Optional[Dict[str, Any]]
    check: Optional[Dict[str, Any]]
    status: str
    reasons: List[Dict[str, Any]]
    tool_calls: List[Dict[str, Any]]
    tool_failed: bool
    budget_left: int
    budget_exhausted: bool
    trace: List[Dict[str, Any]]
    provider: Optional[Dict[str, Any]]
    approval: Optional[Dict[str, Any]]
    # R04
    confirmed_by: Optional[str]
    selected_position: Optional[str]
    # R09 reacceptance5: the EXACT row the caller is confirming, when it read one
    # before asking for the confirmation.
    requested_occurrence_id: Optional[str]
    request_quantity: Optional[float]
    quantity_supplied: bool
    operation_id: Optional[str]
    confirmation_revision: Optional[int]
    confirmation_supplied: Optional[bool]
    confirmation_fields: Optional[List[str]]
    position_supplied: Optional[bool]
    confirmed: Optional[Dict[str, Any]]
    confirmed_refs: List[Dict[str, Any]]
    inventory: Optional[Dict[str, Any]]
    request: Optional[Dict[str, Any]]


# --------------------------------------------------------- read-only tools
TOOL_WHITELIST = ("search_candidates", "get_bom", "get_evidence", "get_drawing_page")


@timed("retrieval_ms")
def _tool_search(text, version, configuration, inherited=False):
    result = retrieve.search(text, version, configuration, inherited=inherited)
    return {
        "status": result["status"],
        "decision": result.get("decision"),
        "verdict_reason": result.get("verdict_reason"),
        "document_version_id": result.get("document_version_id"),
        "candidates": [
            {"part_number": c.get("part_number"),
             "assembly_number": c.get("assembly_number"),
             "bom_position": c.get("bom_position"),
             "quantity": c.get("quantity"),
             "occurrence_id": c.get("occurrence_id"),
             "evidence_id": c.get("evidence_id"),
             "pdf_page": c.get("pdf_page"),
             "document_id": c.get("document_id"),
             "pdf_sha256": c.get("pdf_sha256")}
            for c in result.get("candidates") or []
        ],
        "constraints": result.get("constraints") or {},
        "clarification": result.get("clarification"),
        "positions": result.get("positions") or [],
    }


@timed("retrieval_ms")
def _tool_bom(assembly, version):
    data = evidence.full_bom(assembly, version)
    return {"assembly_number": assembly, "row_count": data["row_count"],
            "returned": data["returned"], "complete": data["complete"],
            "document_version_id": data["document_version_id"],
            "sample": [{"part_number": l["part_number"],
                        "bom_position": l["bom_position"],
                        "quantity": l["quantity"],
                        "evidence_id": l.get("evidence_id"),
                        "occurrence_id": l.get("occurrence_id")}
                       for l in data["lines"][:5]]}


@timed("retrieval_ms")
def _tool_evidence(occurrence_id, version):
    rec = bom.record_by_occurrence(occurrence_id, version)
    if rec is None:
        return {"found": False, "occurrence_id": occurrence_id}
    return {"found": True, "occurrence_id": rec["occurrence_id"],
            "evidence_id": rec["evidence_id"], "pdf_page": rec["pdf_page"],
            "document_id": rec["document_id"], "pdf_sha256": rec["pdf_sha256"],
            "document_version_id": rec.get("document_version_id"),
            "version_sha": evidence.version_sha(version),
            "quantity": rec["quantity"]}


@timed("retrieval_ms")
def _tool_drawing(assembly, version):
    return evidence.locate_drawing_page(assembly, version)


TOOLS = {
    "search_candidates": _tool_search,
    "get_bom": _tool_bom,
    "get_evidence": _tool_evidence,
    "get_drawing_page": _tool_drawing,
}


class ToolNotAllowed(PermissionError):
    pass


def call_tool(name, state, **arguments):
    """The ONLY way to run a tool: whitelist, budget, trace."""
    if name not in TOOL_WHITELIST:
        raise ToolNotAllowed("tool %r is not read-only/registered" % name)
    budget = int(state.get("budget_left", 0))
    if budget <= 0:
        raise RuntimeError("tool budget exhausted before %s" % name)
    handler = TOOLS[name]
    calls = list(state.get("tool_calls") or [])
    try:
        payload = handler(**arguments)
        calls.append({"tool": name, "arguments": arguments, "ok": True,
                      "payload_keys": sorted(payload.keys())[:12]})
        return payload, calls, True
    except Exception as exc:
        calls.append({"tool": name, "arguments": arguments, "ok": False,
                      "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
        return None, calls, False


# ------------------------------------------------------------ store helpers
def _store(path):
    return case.open_store(path)


def _resolve_case_id(state, store):
    """The case id comes from the STORE on resume, never from CLI defaults."""
    requested = state.get("case_id")
    thread = state.get("thread_id")
    existing = case.case_by_thread(store, thread) if thread else None
    if existing:
        # A caller-supplied id that contradicts the stored one is a hard error.
        if requested and requested != existing["case_id"]:
            return None, {"code": "case_thread_mismatch",
                          "requested": requested, "stored": existing["case_id"]}
        return existing["case_id"], None

    # This thread is NOT bound. If the caller names an existing case, that case
    # already belongs to a different thread: appending an observation here would
    # hand one case's history to another thread.
    if requested:
        row = case.get_case(store, requested)
        if row is not None:
            return None, {"code": "case_bound_to_another_thread",
                          "requested": requested,
                          "case_thread": row.get("thread_id"),
                          "thread": thread}
    return requested or None, None


def node_intake(state, store_path=None):
    # Each revision starts with an empty trace and tool list. LangGraph merges
    # state across invocations, so carrying them forward made rev 2 show rev 1's
    # tool calls and errors.
    trace = []
    budget = int(state.get("budget_left", 0)) - 1
    cleared = {"candidate_refs": [], "check": None, "evidence_gate": None, "approval": None,
               "tool_calls": [], "tool_failed": False, "budget_exhausted": False,
               "resolved_version": None, "browsable_rows": 0, "incoming_revision": None,
               "requires_position_selection": False, "asset_context": None,
               # A position chosen for an EARLIER revision is not a choice for
               # this one. Cleared only when the caller did NOT supply one this
               # run -- see the merge below.
               "confirmed": None, "confirmed_refs": []}

    principal = policy.resolve_principal(state.get("principal_id"))
    if "case:observe" not in principal["permissions"]:
        # Authorisation is checked BEFORE the thread is read or an observation
        # is written.
        return {**cleared, "status": "HUMAN_REVIEW", "budget_left": budget,
                "reasons": [{"code": "not_authorised",
                             "principal": state.get("principal_id"),
                             "needed": "case:observe"}],
                "trace": trace + [{"step": "intake", "verdict": "refused"}]}

    # R03-D: the normal flow must actually run the scripted provider and its
    # schema check. An invalid suggestion is recorded and the case pauses; it
    # must never reach configuration binding, approval or a tool call.
    # Note: if an active asset_id is passed on a multi-option symptom query (e.g.
    # "摆动滚轮磨损，申请更换滚轮"), provider still validates schema; if the caller
    # provided asset_id we can enrich the query text for provider/gather only when
    # asset_context resolves cleanly below.
    suggestion = provider_mod.suggest(state.get("requested_text") or "")
    accepted = bool(suggestion.get("ok"))
    provider_info = {
        "accepted": accepted,
        "reason": None if accepted else suggestion.get("error"),
        "intent": (suggestion.get("suggestion") or {}).get("intent") if accepted else None,
        "source": "scripted",
    }
    if not accepted:
        return {**cleared, "budget_left": budget, "status": "NEEDS_EVIDENCE",
                "provider": provider_info,
                "reasons": [{"code": "provider_schema_invalid",
                             "detail": suggestion.get("error")}],
                "trace": trace + [{"step": "intake", "verdict": "provider_rejected"}]}

    intent = state.get("routed_intent")
    if intent in ("lookup_part", "list_bom", "clarify") and not state.get("confirmed_by"):
        provider_info.update(intent=intent, source="routed_model")

    with closing(_store(store_path)) as store:
        merged = {**cleared, **_intake_observation(state, store, budget, provider_info)}
        # A stale position from an earlier revision must not survive, but the one
        # supplied by THIS call must. position_supplied is stamped at the graph
        # entry, the only place that can tell the two apart.
        merged.setdefault("selected_position", state.get("selected_position")
                          if state.get("position_supplied") else None)
        return merged


def _intake_observation(state, store, budget, provider_info):
    trace = []
    resolved, problem = _resolve_case_id(state, store)
    if problem:
        return {"status": "HUMAN_REVIEW", "budget_left": budget,
                "reasons": [problem],
                "trace": trace + [{"step": "intake", "verdict": "refused"}]}

    case_row = case.get_case(store, resolved) if resolved else None
    origin = state.get("case_origin")
    if not case_row:
        resolved = case.create_case(store, requested_configuration=state.get("requested_configuration"),
                                    requested_version=state.get("requested_version"),
                                    owner_principal=state.get("principal_id"), thread_id=state.get("thread_id"),
                                    case_id=resolved, case_origin=origin,
                                    asset_id=state.get("asset_id"))
    elif origin and case_row.get("case_origin") != origin and not case.claim_origin(store, resolved, origin):
        return {"status": "HUMAN_REVIEW", "budget_left": budget,
                "reasons": [{"code": "case_thread_mismatch"}],
                "trace": [{"step": "intake", "verdict": "refused"}]}

    # Inherit configuration/version/asset from the store when the caller omits them.
    stored_config = case_row["bound_configuration"] if case_row else None
    stored_version = case_row["bound_version"] if case_row else None
    stored_asset = case_row.get("asset_id") if case_row else None
    requested_config = state.get("requested_configuration")
    requested_version = state.get("requested_version")
    requested_asset = state.get("asset_id")
    if stored_asset and requested_asset and str(requested_asset) != str(stored_asset):
        return {"case_id": resolved, "status": "HUMAN_REVIEW", "budget_left": budget,
                "reasons": [{"code": "case_asset_mismatch",
                             "stored_asset": stored_asset,
                             "requested_asset": requested_asset}],
                "trace": trace + [{"step": "intake", "verdict": "asset_mismatch"}]}
    effective_asset = requested_asset or stored_asset
    configuration = requested_config or stored_config or (
        case_row.get("pending_configuration") or case_row.get("requested_configuration") if case_row else None)
    version = requested_version or stored_version or (
        case_row.get("pending_version") or case_row.get("requested_version") if case_row else None)

    applied = case_row["case_revision"] if case_row else 0
    incoming = int(state.get("incoming_revision") or (applied + 1))
    if applied and incoming <= applied:
        return {"case_id": resolved, "applied_revision": applied,
                "budget_left": budget, "provider": provider_info,
                "out_of_order": list(state.get("out_of_order") or []) +
                                [{"incoming": incoming, "applied": applied}],
                "status": "NEEDS_EVIDENCE",
                "reasons": [{"code": "observation_out_of_order",
                             "incoming": incoming, "applied": applied,
                             "policy": "stale_revision_never_overwrites_applied_state"}],
                "trace": trace + [{"step": "intake", "verdict": "out_of_order"}]}

    try:
        latest = case.latest_observation(store, resolved) if case_row else None
        turn = clarification_state.resolve_turn(state, latest, version, configuration, effective_asset)
        added = case.add_observation(store, resolved, state.get("principal_id"),
                                     state.get("requested_text"), parsed=turn.parsed,
                                     expected_revision=incoming)
    except case.RevisionConflict as exc:
        return {"case_id": resolved, "budget_left": budget,
                "status": "NEEDS_EVIDENCE",
                "reasons": [{"code": "revision_conflict", "detail": str(exc)}],
                "trace": trace + [{"step": "intake", "verdict": "revision_conflict"}]}

    trace.append({"step": "intake", "verdict": "recorded",
                  "revision": added["revision"], "case_id": resolved})
    # Stamp the confirmation ONLY when the caller supplied it in THIS payload.
    # LangGraph merges state across invocations, so "confirmed_by exists" does
    # not mean "the caller asked this time". confirmation_supplied records the
    # distinction, and the confirm node refuses to spend an unstamped one.
    # The payload marker is set by build_graph()'s entry wrapper, which is the
    # only place that can tell "caller supplied this" from "state carried it".
    if state.get("confirmation_supplied") or turn.choice:
        confirmation_revision = added["revision"]
    else:
        confirmation_revision = None
    out = {"case_id": resolved, "applied_revision": added["revision"],
            "obs_revision": added["revision"],
            "provider": provider_info,
            "asset_id": effective_asset,
            "requested_configuration": configuration,
            "requested_version": turn.version,
            "clarification_query": turn.query,
            "clarification_parsed": turn.parsed,
            "observations": case.observations(store, resolved),
            "confirmation_revision": confirmation_revision,
            "confirmation_supplied": bool(state.get("confirmation_supplied") or turn.choice),
            "budget_left": budget, "status": "EVIDENCE_GATHERING",
            "trace": trace, "reasons": [],
            "out_of_order": list(state.get("out_of_order") or [])}
    if turn.problem:
        out.update(status="NEEDS_EVIDENCE", reasons=[turn.problem], request=None)
        return _record(store, out, out, trace + [{"step": "intake", "verdict": "clarify"}])
    if turn.choice:
        fields = set(state.get("confirmation_fields") or [])
        out.update(
            confirmed_by=(state.get("confirmed_by") if "confirmed_by" in fields
                          else state.get("principal_id")),
            request_quantity=turn.quantity,
            requested_occurrence_id=turn.choice["occurrence_id"],
            selected_position=turn.choice["position"],
            confirmation_fields=sorted(fields | {"confirmed_by", "request_quantity"}),
            request=None,
        )
    if turn.version != version:
        version = requested_version = turn.version
    trusted = policy.may_bind_configuration(state.get("principal_id"))
    try:
        version_id = evidence.resolve_version(version)
        old_id = evidence.resolve_version(stored_version) if stored_version and not trusted else None
    except ValueError as exc:
        out.update(status="NEEDS_EVIDENCE", reasons=[{"code": "unknown_document_version",
                                                     "detail": str(exc)}])
        return _record(store, out, out, trace)

    revision = added["revision"]
    # Only a principal holding case:bind_configuration writes the TRUSTED
    # binding. Everyone else -- including a technician's very first statement --
    # records a pending claim. This is the semantics the R03 acceptance fixed:
    # "技术员的首条配置请求记录为待确认主张；具备绑定权限的工程员写受信配置".
    # An earlier draft of this file let the first declaration bind; that was a
    # regression against the acceptance contract and is deliberately not done.
    if trusted and (requested_config or requested_version or requested_asset):
        case.set_binding(store, resolved, bound_configuration=requested_config,
                         bound_version=requested_version, asset_id=requested_asset,
                         revision=revision)
    elif not trusted and (requested_config or requested_version):
        case.set_pending_binding(store, resolved, requested_configuration=requested_config,
                                 requested_version=requested_version, revision=revision)

    binding_conflicts = []
    if not trusted:
        if stored_config and requested_config and stored_config != requested_config:
            binding_conflicts.append("configuration")
        if old_id and requested_version and old_id != version_id:
            binding_conflicts.append("version")
    if binding_conflicts:
        out.update(status="NEEDS_EVIDENCE", reasons=[{"code": "binding_requires_engineer",
                                                     "fields": binding_conflicts}])
        return _record(store, out, out, trace)
    return out


def node_gather(state, store_path=None):
    with closing(_store(store_path)) as store:
        return _gather(state, store)


def _gather(state, store):
    trace = list(state.get("trace") or [])
    budget = int(state.get("budget_left", 0)) - 1
    # A failed or exhausted revision must not inherit an earlier verdict.
    cleared = {"check": None, "evidence_gate": None, "candidate_refs": [],
               "retrieval_decision": None, "retrieval_status": None}

    if budget <= 0:
        out = {"budget_left": 0, "budget_exhausted": True, "status": "HUMAN_REVIEW",
               "reasons": [{"code": "budget_exhausted", "at": "gather"}]}
        out.update(cleared)
        return _record(store, state, out, trace + [{"step": "gather",
                                                    "verdict": "budget_exhausted"}])

    # R10: resolve asset installation & retrofit context BEFORE retrieval.
    # When an asset_id is supplied (or when a multi-option query requires one),
    # missing / unapproved / unactivated / conflicting records block immediately.
    raw_text = state.get("clarification_query") or state.get("requested_text") or ""
    effective_asset_id = state.get("asset_id")
    asset_ctx = None
    if effective_asset_id or asset_context.match_option_rule(raw_text) is not None:
        asset_context.ensure(store, seed=True)
        asset_ctx = asset_context.resolve_asset_context(
            store,
            effective_asset_id,
            query_text=raw_text,
            version=state.get("requested_version"),
            require_asset=bool(effective_asset_id),
        )
        if asset_ctx.get("status") != "ok":
            out = dict(
                cleared,
                budget_left=budget,
                asset_context=asset_ctx,
                status="HUMAN_REVIEW" if asset_ctx.get("status") == "blocked" else "NEEDS_EVIDENCE",
                reasons=[{
                    "code": asset_ctx.get("code") or "asset_context_unresolved",
                    "message": asset_ctx.get("message"),
                    "missing_fields": asset_ctx.get("missing_fields"),
                    "detail": asset_ctx,
                }],
            )
            return _record(store, state, out, trace + [{"step": "gather", "verdict": asset_ctx.get("code") or "asset_blocked"}])
        if policy.may_bind_configuration(state.get("principal_id")):
            case.set_binding(
                store,
                state.get("case_id"),
                bound_configuration=asset_ctx.get("configuration_id"),
                bound_version=asset_ctx.get("document_version_id"),
                asset_id=asset_ctx.get("asset_id"),
                bound_asset_digest=asset_ctx.get("fact_digest"),
                revision=state.get("obs_revision") or state.get("applied_revision"),
            )

    # A position supplied by the engineer is part of the REQUEST, so it must
    # reach retrieval; otherwise R02 keeps seeing an ambiguous query.
    query_text = raw_text
    if state.get("requested_text_inherited"):
        query_text = retrieve.without_position_claims(query_text)
    positions = retrieve.positions_from_text(query_text)
    if len(positions) > 1:
        out = dict(cleared, status="NEEDS_EVIDENCE", budget_left=budget,
                   reasons=[{"code": "multiple_positions_requested", "positions": positions}])
        return _record(store, state, out, trace + [{"step": "gather",
                                                    "verdict": "position_conflict"}])
    selected = state.get("selected_position")
    if selected and str(selected).upper() not in positions:
        query_text = ("%s Pos %s" % (query_text, selected)).strip()
    # ARC-01: ONE normalisation for the execution path too. The workbench
    # pre-check and this node used to derive their query text independently, so
    # an explicit "装配 X 位号 Y" was answered before the draft and refused
    # during it. Both now call retrieve.normalize_structured_query().
    structured = retrieve.normalize_structured_query(
        query_text, version=state.get("requested_version"),
        configuration=state.get("requested_configuration"),
        position=selected,
    )
    effective_query_text = structured["query_text"] or query_text
    effective_version = state.get("requested_version")
    effective_configuration = state.get("requested_configuration")
    if asset_ctx and asset_ctx.get("status") == "ok":
        target_rec = asset_ctx.get("target_record") or {}
        if asset_context.match_option_rule(raw_text) is not None and target_rec.get("part_number"):
            effective_query_text = "%s %s Pos %s" % (
                raw_text, target_rec["part_number"], target_rec.get("bom_position") or ""
            )
        effective_version = effective_version or asset_ctx.get("document_version_id")
        effective_configuration = effective_configuration or asset_ctx.get("configuration_id")
    try:
        payload, calls, ok = call_tool("search_candidates",
                                       dict(state, budget_left=budget),
                                       text=effective_query_text.strip(),
                                       version=effective_version,
                                       configuration=effective_configuration,
                                       inherited=bool(state.get("requested_text_inherited")))
    except Exception as exc:
        out = {"budget_left": budget, "tool_failed": True, "status": "NEEDS_EVIDENCE",
               "reasons": [{"code": "budget_exhausted", "detail": str(exc)[:160]}]}
        out.update(cleared)
        return _record(store, state, out, trace + [{"step": "gather",
                                                    "verdict": "budget_exhausted"}])

    if not ok:
        out = {"budget_left": budget, "tool_failed": True, "tool_calls": calls,
               "status": "NEEDS_EVIDENCE",
               "reasons": [{"code": "tool_error", "tool": "search_candidates"}]}
        out.update(cleared)
        return _record(store, state, out, trace + [{"step": "gather",
                                                    "verdict": "tool_error"}])

    # R03-B: flow by R02's STRUCTURED DECISION, not by the literal status string.
    # A BOM listing answers with status "answer_assembly_bom", so matching only
    # "answer" stopped a perfectly valid 35-row listing.
    decision = payload.get("decision")
    status = payload.get("status")
    actionable = decision in ("answer", "answer_with_options")

    # A listing is browsable, but only a SPECIFIC candidate may be verified.
    listing = payload["candidates"] if status == "answer_assembly_bom" else []

    if not actionable or not payload["candidates"]:
        out = {"budget_left": budget, "tool_calls": calls,
               "status": "NEEDS_EVIDENCE",
               "constraints": payload.get("constraints") or {},
               "retrieval_decision": decision,
               "retrieval_status": status,
               "reasons": [{"code": payload.get("verdict_reason") or status,
                            "retrieval_status": status,
                            "clarification": payload.get("clarification")}]}
        out.update(cleared)
        out["retrieval_decision"] = decision
        out["retrieval_status"] = status
        return _record(store, state, out, trace + [{"step": "gather",
                                                    "verdict": status}])

    refs = [{k: c.get(k) for k in ("part_number", "assembly_number", "bom_position",
                                   "quantity", "occurrence_id", "evidence_id",
                                   "pdf_page", "document_id", "pdf_sha256")}
            for c in payload["candidates"]]
    out = {"candidate_refs": refs,
           "browsable_rows": len(listing),
           "requires_position_selection": len(listing) > 1,
           "constraints": payload.get("constraints") or {},
           "resolved_version": payload.get("document_version_id"),
           "asset_context": asset_ctx,
           "retrieval_decision": decision,
           "retrieval_status": status,
           "tool_calls": calls, "budget_left": budget, "tool_failed": False,
           "budget_exhausted": False,
           "status": "ENGINEERING_CHECK"}
    return _record(store, state, out,
                   trace + [{"step": "gather", "verdict": status,
                             "candidates": len(refs)}])




def _record(store, state, out, trace):
    """Persist the node outcome onto the CURRENT revision (never an older one)."""
    out = dict(out)
    out["trace"] = trace
    if out.get("status") in ("NEEDS_EVIDENCE", "HUMAN_REVIEW"):
        out["candidate_refs"] = []
    case_id = state.get("case_id")
    revision = state.get("obs_revision") or state.get("applied_revision")
    if case_id and revision:
        # Only overwrite a column when this node actually produced a value.
        # Passing check=None unconditionally erased the engineering verdict that
        # node_check had just written, so the writer could no longer tell which
        # occurrence the revision had approved.
        fields = {"status": out.get("status"), "reasons": out.get("reasons")}
        if out.get("check") is not None:
            fields["check"] = out.get("check")
        if out.get("tool_calls") is not None:
            fields["tool_calls"] = out.get("tool_calls")
        if out.get("evidence_gate") is not None:
            fields["evidence_gate"] = out.get("evidence_gate")
        if out.get("asset_context") is not None:
            fields["asset_context"] = out.get("asset_context")
        parsed = clarification_state.record_outcome(state, out)
        if parsed is not None:
            fields["parsed"] = parsed
        case.update_revision(store, case_id, revision, **fields)
    return out


def node_check(state, store_path=None):
    with closing(_store(store_path)) as store:
        return _check(state, store)


def _check(state, store):
    trace = list(state.get("trace") or [])
    budget = int(state.get("budget_left", 0)) - 1

    if budget <= 0:
        out = {"budget_left": 0, "budget_exhausted": True, "status": "HUMAN_REVIEW",
               "check": None, "evidence_gate": None,
               "reasons": [{"code": "budget_exhausted", "at": "check"}]}
        return _record(store, state, out, trace + [{"step": "check",
                                                    "verdict": "budget_exhausted"}])

    version = state.get("resolved_version") or evidence.resolve_version(state.get("requested_version"))

    # Every evidence read goes through call_tool(), so a failure is a tool
    # failure with a trace entry -- not an exception escaping the graph.
    records = []
    discrepancy = []
    version_sha = None
    # Continue THIS revision's calls only; intake cleared the list.
    calls = list(state.get("tool_calls") or [])
    for ref in state.get("candidate_refs") or []:
        occ = ref.get("occurrence_id")
        if not occ:
            continue
        try:
            payload, calls, ok = call_tool("get_evidence",
                                           dict(state, budget_left=budget,
                                                tool_calls=calls),
                                           occurrence_id=occ, version=version)
        except Exception as exc:
            out = {"budget_left": budget, "tool_failed": True,
                   "status": "NEEDS_EVIDENCE", "check": None, "evidence_gate": None,
                   "tool_calls": calls,
                   "reasons": [{"code": "budget_exhausted", "detail": str(exc)[:160]}]}
            return _record(store, state, out, trace + [{"step": "check",
                                                        "verdict": "budget_exhausted"}])
        if not ok:
            out = {"budget_left": budget, "tool_failed": True,
                   "status": "NEEDS_EVIDENCE", "check": None, "evidence_gate": None,
                   "tool_calls": calls,
                   "reasons": [{"code": "tool_error", "tool": "get_evidence"}]}
            return _record(store, state, out, trace + [{"step": "check",
                                                        "verdict": "tool_error"}])
        if payload and payload.get("found"):
            # R03-B: the record must carry what the SOURCE returned, and every
            # identity field must still agree with the candidate it came from.
            bound = {
                "part_number": ref.get("part_number"),
                "document_version_id": payload.get("document_version_id"),
                "document_id": payload.get("document_id"),
                "occurrence_id": payload.get("occurrence_id"),
                "evidence_id": payload.get("evidence_id"),
                "pdf_page": payload.get("pdf_page"),
                "pdf_sha256": payload.get("pdf_sha256"),
                "quantity": payload.get("quantity"),
            }
            mismatched = []
            if bound["occurrence_id"] != ref.get("occurrence_id"):
                mismatched.append("occurrence_id")
            if bound["evidence_id"] != ref.get("evidence_id"):
                mismatched.append("evidence_id")
            if bound["document_version_id"] != version:
                mismatched.append("document_version_id")
            if bound["pdf_page"] != ref.get("pdf_page"):
                mismatched.append("pdf_page")
            if bound["document_id"] != ref.get("document_id"):
                mismatched.append("document_id")
            if bound["pdf_sha256"] != ref.get("pdf_sha256"):
                mismatched.append("pdf_sha256")
            if records and payload.get("version_sha") != version_sha:
                mismatched.append("version_sha")
            if mismatched:
                discrepancy.append({"part_number": ref.get("part_number"),
                                    "mismatched": mismatched,
                                    "requested_version": version,
                                    "returned_version": payload.get("document_version_id")})
                continue
            version_sha = payload.get("version_sha")
            records.append(bound)

    if discrepancy:
        out = {"budget_left": budget, "status": "NEEDS_EVIDENCE",
               "check": None, "evidence_gate": None, "tool_calls": calls,
               "reasons": [{"code": "evidence_identity_mismatch",
                            "detail": discrepancy}]}
        return _record(store, state, out, trace + [{"step": "check",
                                                    "verdict": "identity_mismatch"}])

    if len(records) != len(state.get("candidate_refs") or []):
        out = {"budget_left": budget, "status": "NEEDS_EVIDENCE",
               "check": None, "evidence_gate": None, "tool_calls": calls,
               "reasons": [{"code": "evidence_lookup_incomplete",
                            "expected": len(state.get("candidate_refs") or []),
                            "found": len(records)}]}
        return _record(store, state, out, trace + [{"step": "check",
                                                    "verdict": "incomplete"}])

    asset_ctx = state.get("asset_context")
    if asset_ctx and asset_ctx.get("status") == "ok":
        eff_assy = str(asset_ctx.get("effective_assembly_number") or "")
        eff_pos = str(asset_ctx.get("effective_bom_position") or "")
        eff_pn = str(asset_ctx.get("effective_part_number") or "")
        for ref in (state.get("candidate_refs") or []):
            if (str(ref.get("assembly_number") or "") == eff_assy
                    and str(ref.get("bom_position") or "") == eff_pos
                    and str(ref.get("part_number") or "") != eff_pn):
                out = {"budget_left": budget, "status": "HUMAN_REVIEW",
                       "check": None, "evidence_gate": None, "tool_calls": calls,
                       "reasons": [{"code": "asset_option_mismatch",
                                    "asset_id": asset_ctx.get("asset_id"),
                                    "expected_part_number": eff_pn,
                                    "claimed_part_number": ref.get("part_number"),
                                    "basis_summary": asset_ctx.get("basis_summary")}]}
                return _record(store, state, out, trace + [{"step": "check",
                                                            "verdict": "asset_option_mismatch"}])

    constraints = state.get("constraints") or {}
    verdict = policy.engineering_check(records, constraints, version,
                                       principal_id=state.get("principal_id"), version_sha=version_sha)
    # Stamp the evidence set into the verdict so the draft can cite what the
    # engineering decision actually looked at. Without it the draft has a
    # document version but no way to prove which evidence it was based on.
    verdict["evidence_digest"] = policy.evidence_digest(records)
    # Record WHICH occurrences this revision actually approved. The writer uses
    # this to refuse a genuine-but-unrelated citation, which string equality of
    # the digest alone cannot catch.
    verdict["occurrence_ids"] = sorted(
        r.get("occurrence_id") for r in records if r.get("occurrence_id"))
    verdict["evidence_records"] = len(records)
    status = policy.state_for_verdict(verdict["verdict"])
    trace.append({"step": "check", "verdict": verdict["verdict"],
                  "blocks": [b["code"] for b in verdict["blocks"]]})
    out = {"check": verdict, "evidence_gate": verdict.get("evidence_gate"),
           "status": status, "reasons": list(verdict["blocks"]),
           "budget_left": budget, "tool_calls": calls,
           "approval": policy.approval_state(state.get("case_id"))}
    return _record(store, state, out, trace)


def _valid_quantity(value, unit=None):
    """The unit-aware quantity rule, delegated to the request service.

    This used to ask only "is it a finite positive number", which is why 0.5 件
    survived the confirmation node and reached the draft. The rule now lives in
    partresolver.request (one home, shared with every other write path); this
    wrapper keeps the graph's (value, problem) shape.
    """
    from partresolver import request as request_mod
    try:
        return request_mod.validate_quantity(value, unit), None
    except request_mod.DraftRefused as exc:
        return None, exc.code


def node_confirm(state, store_path=None):
    """Human confirmation: an ENGINEER picks ONE occurrence and a quantity.

    R04-A: every guard here is a precondition for writing a draft.

      * the confirmer must be resolved server-side AND hold check:approve,
      * the quantity must be a finite positive number,
      * if the pool holds several occurrences, a position is REQUIRED,
      * exactly one occurrence must remain after selection,
      * the confirmation is stored ON the revision it belongs to.
    """
    store = _store(store_path)
    trace = list(state.get("trace") or [])
    calls = list(state.get("tool_calls") or [])
    budget = int(state.get("budget_left", 0)) - 1
    store_state = {"status": "REVIEW_PENDING", "budget_left": budget,
                   "tool_calls": calls, "confirmed": None, "confirmed_refs": []}

    if budget < 0:
        out = dict(store_state, reasons=[{"code": "budget_exhausted",
                                          "at": "confirm"}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "budget_exhausted"}])

    principal_id = state.get("confirmed_by")
    requester = state.get("principal_id")
    # A confirmation must come from an INDEPENDENT operation. Letting the
    # requester name the confirmer in the same call produced a persistent
    # "engineer confirmed" record that no engineer ever made.
    # The confirmer must be the AUTHENTICATED principal of this operation. A
    # requester that merely names an engineer is not that engineer acting, so the
    # confirmation is only legitimate when the caller IS the confirmer.
    if principal_id and requester and principal_id != requester:
        # A single graph run is ONE operation. The requester cannot also produce
        # another role's confirmation inside it -- that is how a technician naming
        # "eng:demo" created a record crediting an engineer who never acted.
        # (The service layer still accepts confirmed_by: there, the confirmation
        # is presumed to be an already-authorised separate act.)
        out = dict(store_state, request=None,
                   reasons=[{"code": "confirmation_must_be_the_acting_principal",
                             "requester": requester, "named_confirmer": principal_id}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "confirmer_not_acting"}])


    # The confirmation must have been supplied for THIS revision. State merges
    # across invocations, so a value carried in from an earlier revision would
    # otherwise authorise a draft nobody asked for.
    current_revision = state.get("obs_revision") or state.get("applied_revision")
    stamped = state.get("confirmation_revision")
    if principal_id and (stamped is None or stamped != current_revision):
        out = dict(store_state,
                   # Do NOT echo a previous revision's request id here: a caller
                   # reading .request would think this run created it.
                   request=None,
                   reasons=[{"code": "confirmation_from_other_revision",
                             "stamped": stamped, "current": current_revision}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "stale_confirmation"}])

    # A PARTIAL confirmation is not a confirmation. Naming only the confirmer
    # left the position and quantity to be picked up from the merged state, i.e.
    # from the previous revision.
    fields = list(state.get("confirmation_fields") or [])
    # confirmer and quantity are always required; the position only becomes
    # required once we know the pool is ambiguous (checked below).
    required = {"confirmed_by", "request_quantity"}
    missing = sorted(required - set(fields))
    if principal_id and missing:
        out = dict(store_state, request=None,
                   reasons=[{"code": "confirmation_incomplete",
                             "missing": missing}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "incomplete"}])
    # A confirmer must be NAMED. Falling back to the requester silently made the
    # technician their own engineer.
    if not principal_id:
        out = dict(store_state, reasons=[{"code": "confirmation_required"}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "no_confirmer"}])

    try:
        policy.require(principal_id, "check:approve")
    except policy.NotAuthorised:
        out = dict(store_state,
                   reasons=[{"code": "confirmation_requires_engineer",
                             "principal": principal_id}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "refused"}])

    # The unit travels with the amount: "0.5 件" and "0.5 m" are not the same
    # claim, and only the unit can tell them apart.
    quantity, problem = _valid_quantity(state.get("request_quantity"),
                                        state.get("request_unit"))
    if problem:
        out = dict(store_state, reasons=[{"code": problem,
                                          "value": state.get("request_quantity"),
                                          "unit": state.get("request_unit")}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": problem}])

    refs = list(state.get("candidate_refs") or [])
    if not refs:
        out = dict(store_state, reasons=[{"code": "no_candidate_to_confirm"}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "no_candidate"}])

    selected = state.get("selected_position")
    if len(refs) > 1 and selected is None:
        # A listing is browsable but NOT a draftable candidate. Picking the first
        # row silently is how an arbitrary BOM line becomes an order line.
        out = dict(store_state, status="NEEDS_EVIDENCE",
                   reasons=[{"code": "position_selection_required",
                             "candidates": len(refs)}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "needs_position"}])

    # R09 reacceptance5: the caller may name the EXACT row it is confirming (the
    # page read it with /api/row first). Then the confirmation must be about that
    # row -- not about "whatever row of this position retrieval happened to land
    # on". A submitted occurrence that is absent from this revision's candidate
    # pool is refused, because a confirmation the check never looked at is not a
    # confirmation.
    claimed_occ = state.get("requested_occurrence_id")
    if claimed_occ:
        claimed = [r for r in refs if str(r.get("occurrence_id")) == str(claimed_occ)]
        if not claimed:
            out = dict(store_state, status="NEEDS_EVIDENCE",
                       reasons=[{"code": "claimed_occurrence_absent_from_candidates",
                                 "occurrence_id": claimed_occ,
                                 "candidates": [r.get("occurrence_id") for r in refs]}])
            return _record(store, state, out,
                           trace + [{"step": "confirm", "verdict": "claimed_absent"}])
        match = claimed
    else:
        match = [r for r in refs
                 if selected is None or str(r.get("bom_position")) == str(selected)]
    if not match:
        out = dict(store_state, status="NEEDS_EVIDENCE",
                   reasons=[{"code": "selected_position_not_found",
                             "selected": selected}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "position_missing"}])
    if len(match) != 1:
        out = dict(store_state, status="NEEDS_EVIDENCE",
                   reasons=[{"code": "selected_position_not_unique",
                             "matched": len(match)}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "ambiguous"}])

    # R04-D: an unauthorised lead must be refused at the REAL draft entry, not
    # only in the dedicated bracket command.
    lead = evidence.unauthorised_lead(match[0].get("part_number"))
    if lead is not None:
        out = dict(store_state, status="HUMAN_REVIEW",
                   reasons=[{"code": "unauthorised_lead",
                             "part_number": lead["part_number"],
                             "detail": lead["detail"],
                             "required_evidence": lead["required_evidence"]}])
        return _record(store, state, out,
                       trace + [{"step": "confirm", "verdict": "unauthorised_lead"}])

    confirmed = {"by": principal_id, "position": match[0].get("bom_position"),
                 "quantity": quantity,
                 "unit": state.get("request_unit") or "件",
                 "unit_source": "engineer_confirmed" if state.get("request_unit")
                 else "default_request_unit",
                 "occurrence_id": match[0].get("occurrence_id"),
                 "evidence_id": match[0].get("evidence_id")}
    # Persist the confirmation as a FACT about this revision. The writer reads it
    # inside its own transaction; without this row a request naming an engineer
    # would be indistinguishable from that engineer having actually confirmed.
    from partresolver import request as request_mod
    request_mod.record_confirmation(
        store, state.get("case_id"), current_revision, principal_id,
        confirmed["occurrence_id"], confirmed["quantity"], confirmed.get("unit"))

    out = {"confirmed": confirmed, "confirmed_refs": match,
           "budget_left": budget, "tool_calls": calls,
           "status": "CONFIRMED_FOR_DRAFT", "reasons": []}
    return _record(store, state, out,
                   trace + [{"step": "confirm", "verdict": "confirmed",
                             "quantity": quantity}])


def node_draft(state, store_path=None):
    """Create the draft from the CONFIRMED candidate, with inventory checked.

    R04-A/B: this is the only writer. Before it writes it re-reads the CURRENT
    revision from the store, so a stale in-memory revision cannot produce a draft.
    """
    from partresolver import inventory, request as request_mod

    store = _store(store_path)
    trace = list(state.get("trace") or [])
    budget = int(state.get("budget_left", 0)) - 1
    case_id = state.get("case_id")

    # Re-read the CURRENT revision: the graph's copy may be older than the store.
    case_row = case.get_case(store, case_id) if case_id else None
    current = case.latest_observation(store, case_id) if case_id else None
    applied = state.get("obs_revision") or state.get("applied_revision")
    if case_row is None or current is None:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": "case_or_revision_missing"}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "no_case"}])
    if applied is not None and current["revision"] != applied:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": "revision_superseded",
                            "graph_revision": applied,
                            "store_revision": current["revision"]}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "superseded"}])

    if budget < 0:
        out = {"status": "REVIEW_PENDING", "budget_left": budget,
               "reasons": [{"code": "budget_exhausted", "at": "draft"}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "budget_exhausted"}])

    confirmed = state.get("confirmed") or {}
    refs = state.get("confirmed_refs") or []
    if not refs or not confirmed:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": "no_confirmed_candidate"}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "no_candidate"}])

    ref = refs[0]
    stock = inventory.check(ref.get("part_number"), confirmed.get("quantity"))
    if stock.get("status") != "available":
        out = {"status": "REVIEW_PENDING", "budget_left": budget,
               "inventory": stock,
               "reasons": [{"code": "inventory_%s" % stock.get("status")}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "inventory_blocked"}])

    # Resolve the evidence identity from the RECORD, not from the graph's
    # projection: the projection drops document_version_id.
    #
    # The version must be the one the ENGINEERING CHECK actually used. When the
    # caller supplied only text ("... issue-B"), requested_version is None while
    # the check resolved issue-B from the text; looking the record up with the
    # raw field then failed with evidence_record_missing after a passed check.
    check = current.get("check") or {}
    lookup_version = (state.get("resolved_version")
                      or check.get("document_version_id")
                      or state.get("requested_version"))
    record = bom.record_by_occurrence(ref.get("occurrence_id"), lookup_version)
    if record is None and lookup_version != state.get("requested_version"):
        # fall back once, so a resolved-but-unstored version still resolves
        record = bom.record_by_occurrence(ref.get("occurrence_id"),
                                          state.get("requested_version"))
    if record is None:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": "evidence_record_missing"}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "no_record"}])

    line = {
        "part_number": record.get("part_number"),
        "assembly_number": record.get("assembly_number"),
        "bom_position": record.get("bom_position"),
        "bom_quantity": record.get("quantity"),
        "bom_quantity_source": "bom_row",
        "request_quantity": confirmed.get("quantity"),
        "request_quantity_source": "engineer_confirmed",
        # The unit comes from the ENGINEER, never from stock. Stock units
        # describe the warehouse, not the request.
        "unit": confirmed.get("unit"),
        "unit_source": confirmed.get("unit_source"),
        "occurrence_id": record.get("occurrence_id"),
        "evidence_id": record.get("evidence_id"),
        "document_id": record.get("document_id"),
        "document_version_id": record.get("document_version_id"),
        "pdf_page": record.get("pdf_page"),
        "pdf_sha256": record.get("pdf_sha256"),
        "evidence_digest": check.get("evidence_digest"),
        "confirmed_by": confirmed.get("by"),
        "supersedes_request_id": state.get("supersedes_request_id"),
    }
    obs_asset = current.get("asset_context") or state.get("asset_context")
    if obs_asset and obs_asset.get("status") == "ok":
        line["asset_id"] = obs_asset.get("asset_id")
        line["asset_fact_digest"] = obs_asset.get("fact_digest")
        line["asset_basis"] = {
            "asset_id": obs_asset.get("asset_id"),
            "display_name": obs_asset.get("display_name"),
            "configuration_id": obs_asset.get("configuration_id"),
            "document_version_id": obs_asset.get("document_version_id"),
            "basis_kind": obs_asset.get("basis_kind"),
            "basis_id": obs_asset.get("basis_id"),
            "basis_summary": obs_asset.get("basis_summary"),
            "effective_option_code": obs_asset.get("effective_option_code"),
            "effective_part_number": obs_asset.get("effective_part_number"),
            "installed_source": obs_asset.get("installed_source"),
            "active_retrofit": obs_asset.get("active_retrofit"),
            "excluded_options": obs_asset.get("excluded_options"),
            "fact_digest": obs_asset.get("fact_digest"),
        }
    from partresolver import reservation as reservation_mod
    try:
        made = request_mod.create_draft(
            store, case_row, current, line,
            state.get("principal_id"),
            confirmed_by=confirmed.get("by"),
            operation_id=state.get("operation_id"), inventory=stock)
    except request_mod.DraftRefused as exc:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": exc.code, "detail": exc.detail}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "refused"}])
    except reservation_mod.InsufficientAvailableStock as exc:
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": exc.code, "detail": exc.as_detail()}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": exc.code}])
    except Exception as exc:
        # R04-C: a failed write (e.g. the audit append) must roll back and become
        # a pending state with a reason, not escape the graph.
        out = {"status": "NEEDS_EVIDENCE", "budget_left": budget,
               "reasons": [{"code": "draft_write_failed",
                            "detail": "%s: %s" % (type(exc).__name__, str(exc)[:140])}]}
        return _record(store, state, out,
                       trace + [{"step": "draft", "verdict": "write_failed"}])

    out = {"status": "REQUEST_DRAFTED", "budget_left": budget,
           "inventory": stock, "request": made}
    return _record(store, state, out,
                   trace + [{"step": "draft", "verdict": "drafted",
                             "request_id": made["request_id"]}])


def route_after_check(state):
    check = state.get("check") or {}
    if check.get("verdict") != "passed":
        return "stop"
    # A confirmation request needs BOTH a named confirmer and a quantity.
    if not state.get("confirmed_by") or state.get("request_quantity") is None:
        return "stop"
    return "confirm"


def route_after_confirm(state):
    return "draft" if state.get("status") == "CONFIRMED_FOR_DRAFT" else "stop"


def route_after_intake(state):
    if state.get("status") in ("NEEDS_EVIDENCE", "HUMAN_REVIEW"):
        return "stop"
    return "gather"


def route_after_gather(state):
    if state.get("tool_failed") or state.get("budget_exhausted"):
        return "stop"
    if state.get("status") in ("NEEDS_EVIDENCE", "HUMAN_REVIEW"):
        return "stop"
    return "check"


class _ConfirmedGraph:
    """Compiled graph wrapper that marks the CALLER's confirmation.

    LangGraph merges state across invocations, so once a caller confirms once,
    every later invoke on the same thread still sees confirmed_by in state. The
    only place that can tell "supplied now" from "carried over" is where the
    payload is handed in -- so the wrapper stamps it before delegating.
    """

    def __init__(self, compiled):
        self._compiled = compiled

    def invoke(self, payload, config=None, **kwargs):
        marked = dict(payload)
        marked["routed_intent"] = payload.get("routed_intent")
        # A confirmation is only "supplied" when the caller provided the WHOLE
        # thing: confirmer, position and quantity. Passing just confirmed_by used
        # to let the node spend the previous revision's position and quantity.
        # A confirmation is: who confirmed + how many. The position is only
        # required when the pool is ambiguous, which the confirm node decides
        # because only it has the candidate list. Requiring the position here
        # rejected every legitimate single-candidate lookup.
        supplied = (bool(payload.get("confirmed_by"))
                    and payload.get("request_quantity") is not None)
        marked["confirmation_supplied"] = supplied
        marked["quantity_supplied"] = payload.get("request_quantity") is not None
        marked["clarification_version_supplied"] = payload.get(
            "clarification_version_supplied", payload.get("requested_version") is not None
        )
        # Whether a position was supplied THIS time. The agent must not treat a
        # leftover value as a new choice.
        marked["position_supplied"] = payload.get("selected_position") is not None
        # The row the caller says it is confirming (read before the confirmation).
        # Absent for callers that do not name one; the confirm node then falls back
        # to position-based selection exactly as before.
        marked["requested_occurrence_id"] = payload.get("occurrence_id")
        # CLI can supply a copy from the case. The checkpointer can also retain
        # the old text when this invocation omits it.
        marked["requested_text_inherited"] = (
            bool(payload.get("requested_text_inherited")) or "requested_text" not in payload
        )
        marked["confirmation_fields"] = sorted(
            k for k in ("confirmed_by", "request_quantity", "selected_position")
            if payload.get(k) is not None)
        if config is None:
            return self._compiled.invoke(marked, **kwargs)
        return self._compiled.invoke(marked, config, **kwargs)

    def get_state(self, config):
        return self._compiled.get_state(config)

    def __getattr__(self, name):
        return getattr(self._compiled, name)


def build_graph(saver=None, store_path=None):
    from langgraph.graph import StateGraph, END

    graph = StateGraph(CaseState)
    graph.add_node("intake", lambda s: node_intake(s, store_path))
    graph.add_node("gather", lambda s: node_gather(s, store_path))
    graph.add_node("check", lambda s: node_check(s, store_path))
    graph.add_node("confirm", lambda s: node_confirm(s, store_path))
    graph.add_node("draft", lambda s: node_draft(s, store_path))
    graph.set_entry_point("intake")
    graph.add_conditional_edges("intake", route_after_intake,
                                {"gather": "gather", "stop": END})
    graph.add_conditional_edges("gather", route_after_gather,
                                {"check": "check", "stop": END})
    # After the engineering check: only a passed verdict may be confirmed, and
    # confirmation is only attempted when the caller asked for it.
    graph.add_conditional_edges("check", route_after_check,
                                {"confirm": "confirm", "stop": END})
    graph.add_conditional_edges("confirm", route_after_confirm,
                                {"draft": "draft", "stop": END})
    graph.add_edge("draft", END)
    compiled = graph.compile(checkpointer=saver) if saver is not None else graph.compile()
    return _ConfirmedGraph(compiled)
