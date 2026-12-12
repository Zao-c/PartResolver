# -*- coding: utf-8 -*-
"""R09 workbench adapters: HTTP-facing wrappers over the ALREADY ACCEPTED business layer.

Design rule (the whole point of this module)
-------------------------------------------
This file contains NO new business rules. Every decision -- who may confirm, who
may approve, whether a part is citable, whether a draft is allowed, whether a
delivery is gated -- is still made by partresolver.policy / request / approval /
dispatch / runtime.graph, exactly as R01-R07 were accepted.

What the adapter adds is only the transport shape:
  * a stable JSON envelope for the three-column UI,
  * read projections (candidates, BOM rows, drawing page) that the browser needs,
  * an allow-list that refuses to let the browser name its own principal.

The one thing the adapter must NOT do is trust the client. A browser can post any
    {"principal_id": "eng:demo"}
so the server resolves the role from policy.PRINCIPALS and ignores any client
claim about permissions.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

# run.py installs the app dir on sys.path; the server can also be started
# directly, so make the same guarantee here.
APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from partresolver import asset_context, bom, case, clarification_state, config, evidence, inventory_risk, policy, replay, retrieve, sources  # noqa: E402
from . import drawing_hotspots
from partresolver import approval as approval_mod  # noqa: E402
from partresolver import leader_preview as leader_preview_mod  # noqa: E402
from partresolver import dispatch as dispatch_mod  # noqa: E402
from partresolver import request as request_mod  # noqa: E402
from partresolver import engineering_change, relations, work_order_impact  # noqa: E402
from partresolver.query_guard import normalize_ood_query  # noqa: E402
from runtime import graph as rgraph  # noqa: E402
from runtime import model_routing, routing  # noqa: E402
from runtime.observability import timed  # noqa: E402


class WorkbenchRefused(RuntimeError):
    """A refusal the browser is allowed to see, with a machine-readable code."""

    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


# ------------------------------------------------------------------ identity
# The browser sends an id string; the SERVER decides what it means.
# Anything not in policy.PRINCIPALS resolves to an unknown principal with no
# permissions, so a forged "confirmed_by" cannot pass policy.require().
def resolve_principal(principal_id):
    entry = policy.resolve_principal(principal_id)
    return {
        "principal_id": entry.get("principal_id"),
        "known": bool(entry.get("known")),
        "roles": list(entry.get("roles") or []),
        "permissions": list(entry.get("permissions") or []),
        "display": entry.get("display"),
        "synthetic": True,
    }


def require_permission(principal_id, permission):
    try:
        policy.require(principal_id, permission)
    except policy.NotAuthorised as exc:
        raise WorkbenchRefused(
            "not_authorised",
            "主体 %r 没有权限 %r，服务端拒绝" % (principal_id, permission),
            principal=principal_id, needed=permission) from exc


# ---------------------------------------------------------------- store access
def open_store(store_path):
    """Open (and migrate) the workbench's own SQLite store."""
    path = Path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = case.open_store(path)
    # The case module creates its own tables; the other three modules own
    # theirs. Calling ensure() here mirrors what the CLI does before a write.
    request_mod.ensure(conn)
    approval_mod.ensure(conn)
    dispatch_mod.ensure(conn)
    return conn


def open_store_readonly(store_path):
    return case.open_store_readonly(store_path)


def table_counts(conn, tables):
    present = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return {name: (conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                   if name in present else 0) for name in tables}


DRAFT_TABLES = ("part_request", "part_request_line", "revision_confirmation", "audit_event")
DELIVERY_TABLES = ("outbox_event", "work_order", "dispatch_receipt", "submission_review_task")


# ------------------------------------------------------------- search / browse
def _require_case_reader(principal_id, subject):
    resolved_p = policy.resolve_principal(principal_id)
    perms = set(resolved_p.get("permissions") or [])
    if not ({"case:observe", "case:read"} & perms):
        raise WorkbenchRefused(
            "not_authorised",
            "主体 %r 没有读取%s权限，服务端拒绝" % (principal_id, subject),
            principal=principal_id,
            needed="case:observe|case:read",
        )


def ask_inventory_risk(question, principal_id="tech:demo"):
    _require_case_reader(principal_id, "库存问数")
    try:
        params = inventory_risk.parse(question)
        action = ("clarify" if params is None else
                  "stock_for_part" if params["part_number"] else "low_stock")
        return model_routing.execute_business(action, "Inventory: " + model_routing.redact(question),
                                              inventory_risk.answer_plan, params)
    except sources.SourceNotAuthorized as exc:
        raise WorkbenchRefused("not_authorised", "模拟库存快照未授权读取") from exc


def _require_work_order_reader(principal_id):
    permissions = policy.resolve_principal(principal_id)["permissions"]
    if "request:submit" not in permissions:
        require_permission(principal_id, "case:read")


def find_work_order_impact(store_path, part_number, version, principal_id):
    _require_work_order_reader(principal_id)
    exact = work_order_impact.PART_NUMBER.fullmatch(str(part_number or "").strip()) and version
    action = "work_order_impact" if exact else "clarify"
    description = ("Read confirmed work orders for one part and one version."
                   if exact else "Read confirmed work orders with missing or malformed fields.")
    return model_routing.execute_business(action, description,
                                          work_order_impact.find, store_path, part_number, version)


def compare_engineering_change(store_path, assembly, position, principal_id):
    _require_work_order_reader(principal_id)
    exact = (work_order_impact.PART_NUMBER.fullmatch(str(assembly or "").strip())
             and engineering_change.POSITION.fullmatch(str(position or "").strip().upper()))
    action = "compare_slot" if exact else "clarify"
    description = ("Compare one assembly's one exact BOM slot across two editions."
                   if exact else "Compare editions with missing or conflicting assembly/slot fields.")
    try:
        return model_routing.execute_business(action, description,
                                              engineering_change.compare, store_path, assembly, position)
    except sources.SourceNotAuthorized as exc:
        raise WorkbenchRefused("not_authorised", "BOM 版次来源未授权读取") from exc


def list_assets(store_path=None, principal_id="tech:demo"):
    """Read-only list of synthetic demo assets and their retrofit histories."""
    _require_case_reader(principal_id, "资产清单")
    path = Path(store_path) if store_path else None
    if path and path.is_file():
        with closing(open_store_readonly(path)) as conn:
            return {"assets": asset_context.list_assets(conn), "synthetic": True}
    return {"assets": asset_context.list_assets(None), "synthetic": True}


def resolve_asset(store_path, asset_id, text="", version=None, principal_id="tech:demo"):
    """Read-only resolution of an asset's effective installation & retrofit context."""
    require_permission(principal_id, "case:observe")
    path = Path(store_path) if store_path else None
    if path and path.is_file():
        with closing(open_store_readonly(path)) as conn:
            return asset_context.resolve_asset_context(
                conn, asset_id, query_text=text, version=version, require_asset=True
            )
    return asset_context.resolve_asset_context(
        None, asset_id, query_text=text, version=version, require_asset=True
    )


def update_asset_retrofit(store_path, body, principal_id="eng:demo"):
    """Create/update a synthetic retrofit record inside the workbench store."""
    require_permission(principal_id, "case:bind_configuration")
    asset_id = (body or {}).get("asset_id")
    retrofit_id = (body or {}).get("retrofit_id")
    if not asset_id or not retrofit_id:
        raise WorkbenchRefused("asset_retrofit_fields_required", "需要 asset_id 和 retrofit_id")
    with closing(open_store(store_path)) as conn:
        try:
            ctx = asset_context.upsert_retrofit(
                conn,
                asset_id=asset_id,
                retrofit_id=retrofit_id,
                title=(body or {}).get("title") or ("改装记录 " + str(retrofit_id)),
                assembly_number=(body or {}).get("assembly_number") or "2523930-0100",
                bom_position=(body or {}).get("bom_position") or "130",
                from_option_code=(body or {}).get("from_option_code"),
                to_option_code=(body or {}).get("to_option_code") or "0200S",
                from_part_number=(body or {}).get("from_part_number"),
                target_part_number=(body or {}).get("target_part_number") or "2543086-0000",
                effective_from=(body or {}).get("effective_from"),
                effective_to=(body or {}).get("effective_to"),
                status=(body or {}).get("status") or "active",
                evidence_ref=(body or {}).get("evidence_ref"),
                approved_by=(body or {}).get("approved_by") or principal_id,
                note=(body or {}).get("note"),
                principal_id=principal_id,
            )
            return ctx
        except (KeyError, ValueError, policy.NotAuthorised, sqlite3.Error) as exc:
            raise WorkbenchRefused("asset_retrofit_refused", str(exc)) from exc


def search_candidates(text, configuration=None, version=None, principal_id="tech:demo",
                      asset_id=None, store_path=None):
    """Read-only candidate lookup. Uses the SAME retrieval tool the graph uses."""
    require_permission(principal_id, "case:observe")
    text, applied_rules = normalize_ood_query(text)
    intent = model_routing.lookup_intent(text, contextual=bool(asset_id))
    result = _search_candidates(text, configuration, version, asset_id, store_path)
    if applied_rules:
        result.setdefault("trace", []).insert(
            0, retrieve.trace_step("normalize_ood_query", applied_rules=applied_rules)
        )
    if intent is not None:
        result["query_intent"] = intent
    return result


@timed("retrieval_ms")
def _search_candidates(text, configuration, version, asset_id, store_path):
    asset_ctx = None
    explicit_slot = routing.explicit_slot(text) and not asset_id
    query_text = text.strip() + " BOM" if explicit_slot else text
    if asset_id or asset_context.match_option_rule(text) is not None:
        if store_path and Path(store_path).is_file():
            with closing(open_store_readonly(store_path)) as conn:
                asset_ctx = asset_context.resolve_asset_context(
                    conn, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
                )
        else:
            asset_ctx = asset_context.resolve_asset_context(
                None, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
            )
        if asset_ctx.get("status") != "ok":
            return {
                "status": "clarify",
                "decision": "clarify",
                "verdict_reason": asset_ctx.get("code"),
                "document_version_id": evidence.resolve_version(version),
                "candidates": [],
                "constraints": {},
                "clarification": {
                    "ask": asset_ctx.get("message") or "需要有效的资产编号与改装依据",
                    "policy": "asset_context_required",
                    "missing_fields": asset_ctx.get("missing_fields") or [],
                },
                "part_numbers": [],
                "position_options": [],
                "asset_context": asset_ctx,
                "tool_calls": [],
            }
        target_rec = asset_ctx.get("target_record") or {}
        if asset_context.match_option_rule(text) is not None and target_rec.get("part_number"):
            query_text = "%s %s Pos %s" % (
                text, target_rec["part_number"], target_rec.get("bom_position") or ""
            )
        version = version or asset_ctx.get("document_version_id")
        configuration = configuration or asset_ctx.get("configuration_id")

    result = rgraph.call_tool("search_candidates", {"budget_left": 4},
                              text=query_text.strip(), version=version,
                              configuration=configuration)
    if asset_ctx and asset_ctx.get("status") == "ok":
        eff_assy = str(asset_ctx.get("effective_assembly_number") or "")
        eff_pos = str(asset_ctx.get("effective_bom_position") or "")
        eff_pn = str(asset_ctx.get("effective_part_number") or "")
        raw_cands = (result[0] or {}).get("candidates") or []
        mismatch = [
            c for c in raw_cands
            if str(c.get("assembly_number") or "") == eff_assy
            and str(c.get("bom_position") or "") == eff_pos
            and str(c.get("part_number") or "") != eff_pn
        ]
        if mismatch and len(mismatch) == len(raw_cands):
            return {
                "status": "clarify",
                "decision": "clarify",
                "verdict_reason": "asset_option_mismatch",
                "document_version_id": (result[0] or {}).get("document_version_id"),
                "candidates": [],
                "constraints": (result[0] or {}).get("constraints") or {},
                "clarification": {
                    "ask": "所查料号 %s 与资产 %s 当前有效装机选件 %s（%s）不一致"
                    % (mismatch[0].get("part_number"), asset_ctx.get("asset_id"),
                       eff_pn, asset_ctx.get("effective_option_code")),
                    "policy": "asset_option_must_match_effective_record",
                },
                "part_numbers": [],
                "position_options": [],
                "asset_context": asset_ctx,
                "tool_calls": [{"tool": c["tool"], "ok": c["ok"]} for c in result[1]],
            }
    payload, calls, ok = result
    if not ok:
        raise WorkbenchRefused("tool_error", "检索工具失败", tool="search_candidates")
    if explicit_slot and len(payload.get("candidates") or []) > 1:
        payload.update(status="clarify", decision="clarify", candidates=[],
                       verdict_reason="slot_not_unique",
                       clarification={"ask": "该装配位号对应多条 BOM 行，请核对版次与证据。",
                                      "policy": "slot_requires_unique_occurrence"})
    return {
        "status": payload.get("status"),
        "decision": payload.get("decision"),
        "verdict_reason": payload.get("verdict_reason"),
        "document_version_id": payload.get("document_version_id"),
        # The graph's tool projection drops each candidate's own
        # document_version_id, but the browser must submit the EDITION THE ROW
        # CAME FROM. Enrich from the raw retrieval result, matched by occurrence.
        "candidates": _with_version(payload.get("candidates") or [],
                                    payload.get("document_version_id")),
        "constraints": payload.get("constraints") or {},
        "clarification": payload.get("clarification"),
        # A clarify response carries NO candidates on purpose -- a listing is
        # browsable, never draftable. The user still has to be able to say which
        # position they mean, so the options are exposed SEPARATELY and are
        # explicitly NOT candidates: choosing one re-runs the case with that
        # position, it does not pre-select a draft line.
        # Part numbers the clarification is about (the retrieve layer keeps them
        # out of "candidates" so nothing looks draftable; it reports them in the
        # clarify payload instead).
        "part_numbers": sorted({c.get("part_number") for c in payload.get("candidates") or []
                                if c.get("part_number")}),
        "position_options": _position_options(payload),
        "asset_context": asset_ctx,
        "tool_calls": [{"tool": c["tool"], "ok": c["ok"]} for c in calls],
    }


def _position_options(payload, version=None):
    """The physical positions a clarification is asking the user to choose from.

    The retrieve layer ALREADY computed them and attached them to the stop()
    call as ("positions": [(assembly_number, bom_position), ...]). Re-deriving
    them from the database would be a second, possibly divergent, source of
    truth -- and when a position claim was supplied it would resurrect the very
    ambiguity the layer just refused.
    """
    claim = (payload.get("constraints") or {}).get("position_claim")
    if claim:
        return []
    raw = payload.get("positions") or []
    out = []
    seen = set()
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            assembly, position = item[0], item[1]
        elif isinstance(item, dict):
            assembly, position = item.get("assembly_number"), item.get("bom_position")
        else:
            continue
        position = str(position or "")
        if not position or position in seen:
            continue
        seen.add(position)
        out.append({"bom_position": position, "assembly_number": assembly})
    return out[:12]


@timed("retrieval_ms")
def resolve_row(version=None, assembly_number="", position="", configuration=None,
                principal_id="tech:demo"):
    """Resolve ONE BOM row from (edition, assembly, position). READ-ONLY.

    R09 reacceptance4 P0: F01 supply-the-position used to confirm a row it had
    never read. The page sent {"position": "A023.1", "confirmed_by": ...} and the
    graph picked whatever row retrieval happened to land on; the BOM line, its
    evidence id and the edition id only appeared afterwards, when the page read
    the new draft back. The confirmation was therefore a statement about a row
    nobody had identified at the moment of confirming.

    The browser calls this BEFORE the confirmation and submits what it returns.
    Ambiguity is REFUSED rather than guessed: two rows with the same position in
    the same edition are not the same evidence.
    """
    require_permission(principal_id, "case:observe")
    pos = str(position or "").strip()
    if not pos:
        raise WorkbenchRefused("position_required", "需要位号才能绑定证据")
    rows = bom.records("1=1", (), version, include_text=False)
    match = [r for r in rows if str(r.get("bom_position") or "").strip() == pos]
    if str(assembly_number or "").strip():
        match = [r for r in match
                 if str(r.get("assembly_number") or "").strip()
                 == str(assembly_number).strip()]
    if str(configuration or "").strip():
        # R09 reacceptance5: an explicit configuration must NARROW, and a
        # configuration nothing matches must REFUSE. The previous version only
        # narrowed when the intersection was non-empty, so asking for
        # "630451-0300" quietly returned a row belonging to "630451-0200" -- the
        # read-only evidence step then vouched for a row the real confirmation
        # graph (which rejects the unknown configuration) could never confirm.
        # "Not applicable" is an answer, and it is not the answer "here is your row".
        known = {str(r.get("configuration_id") or "").strip() for r in rows}
        if str(configuration).strip() not in known:
            raise WorkbenchRefused(
                "unknown_configuration",
                "该配置不在本版次内，拒绝按它取证",
                configuration=configuration, position=pos,
                assembly_number=assembly_number,
                known_configurations=sorted(c for c in known if c))
        match = [r for r in match
                 if str(r.get("configuration_id") or "").strip()
                 == str(configuration).strip()]
        if not match:
            raise WorkbenchRefused(
                "row_not_in_configuration",
                "该位号不属于指定配置，拒绝按它取证",
                configuration=configuration, position=pos,
                assembly_number=assembly_number)
    if not match:
        raise WorkbenchRefused(
            "row_not_found", "该版次下找不到这个位号的 BOM 行",
            position=pos, assembly_number=assembly_number,
            resolved_version=evidence.resolve_version(version))
    if len(match) > 1:
        raise WorkbenchRefused(
            "row_ambiguous", "该位号在该版次下不唯一，需要装配或配置进一步限定",
            position=pos, assembly_number=assembly_number,
            candidates=[{"occurrence_id": r.get("occurrence_id"),
                         "assembly_number": r.get("assembly_number"),
                         "configuration_id": r.get("configuration_id")}
                        for r in match])
    rec = match[0]
    return {
        "occurrence_id": rec["occurrence_id"],
        "evidence_id": rec["evidence_id"],
        "document_version_id": rec.get("document_version_id"),
        "part_number": rec["part_number"],
        "bom_position": rec["bom_position"],
        "assembly_number": rec.get("assembly_number"),
        "quantity": rec.get("quantity"),
        "pdf_page": rec.get("pdf_page"),
        "document_id": rec.get("document_id"),
        "configuration_id": rec.get("configuration_id"),
    }


@timed("retrieval_ms")
def bom_rows(assembly_number, version=None, configuration=None, principal_id="tech:demo"):
    """Full BOM page listing for one assembly, with the occurrence identity."""
    require_permission(principal_id, "case:observe")
    data = evidence.full_bom(assembly_number, version)
    lines = []
    for line in data.get("lines") or []:
        lines.append({
            "part_number": line.get("part_number"),
            "bom_position": line.get("bom_position"),
            "quantity": line.get("quantity"),
            "description": line.get("description"),
            "occurrence_id": line.get("occurrence_id"),
            "evidence_id": line.get("evidence_id"),
            "pdf_page": line.get("pdf_page"),
            "document_id": line.get("document_id"),
            "assembly_number": line.get("assembly_number"),
        })
    return {
        "assembly_number": assembly_number,
        "document_version_id": data.get("document_version_id"),
        "row_count": data.get("row_count"),
        "returned": data.get("returned"),
        # R02-D: a truncated listing must SAY it is truncated.
        "complete": data.get("complete"),
        "lines": lines,
    }


@timed("retrieval_ms")
def drawing_page(assembly_number, version=None, principal_id="tech:demo",
                 occurrence_id=None):
    """The assembly drawing sheet, with byte identity and page verdict.

    R09 rework bug #4 (two parts):
      * pass the VERSION-MATCHED PDF explicitly, so a 2003 lookup verifies
        against the 2003 bytes instead of the issue-B file;
      * report the BOM page OF THIS OCCURRENCE, not the assembly's first BOM
        page. F01's A023.1/A025.1 rows live on page 471 while the assembly's
        first BOM page is 469, so preferring the latter jumped to the wrong page.
    """
    require_permission(principal_id, "case:observe")
    pdf = evidence_version_pdf(version)
    located = evidence.locate_drawing_page(assembly_number, version, pdf_path=pdf)
    record = None
    if occurrence_id:
        try:
            record = bom.record_by_occurrence(occurrence_id, version)
        except Exception:
            record = None
    if record and record.get("assembly_number") != located.get("assembly_number"):
        record = None
    hotspots = drawing_hotspots.lookup(located, record, pdf, sources.require_path)
    return dict(_drawing_review(located), **{
        "occurrence_pdf_page": record.get("pdf_page") if record else None,
        "pdf_path": located.get("pdf_path"),
        "hotspots": hotspots,
        "hotspot_status": ("LEADER" if hotspots[0]["leader"] else "LABEL_ONLY") if hotspots else "UNVERIFIED",
    })


def _drawing_review(located):
    return {
        "found": bool(located.get("found")),
        "assembly_number": located.get("assembly_number"),
        "drawing_reference": located.get("drawing_reference"),
        "drawing_reference_source": located.get("drawing_reference_source"),
        "drawing_pdf_page": located.get("drawing_pdf_page"),
        "bom_pdf_page": located.get("bom_pdf_page"),
        "verification": located.get("verification"),
        "reason": located.get("reason"),
        "pdf_sha256": located.get("pdf_sha256"),
        "expected_pdf_sha256": located.get("expected_pdf_sha256"),
        "candidates": located.get("candidates", []),
        "disambiguation": located.get("disambiguation"),
    }


@timed("render_ms")
def leader_preview(occurrence_id, version=None, principal_id="tech:demo",
                   require_demo_permission=True):
    """Candidate leader overlay for ONE bound BOM occurrence. Read-only.

    PR-DRAWING-WORKBENCH: the browser asks for this AFTER selecting a BOM
    record, so the occurrence is already bound. The server-side rules are not
    duplicated here -- permission, source gating, the annotation pin and the
    W3 version check all live in ``partresolver.leader_preview``. This wrapper
    only adds the workbench permission check and guarantees the caller never
    gets an exception instead of an answer.
    """
    require_permission(principal_id, "case:observe")
    # The overlay is drawn ON the original sheet, so it must pass the same
    # public_demo gate that ``render_page`` uses. Acceptance found the preview
    # returned matched geometry while the sheet itself was refused for the same
    # identity -- the overlay leaked a page the user may not see.
    if require_demo_permission:
        try:
            pdf = evidence_version_pdf(version)
            sources.require_path(pdf, "public_demo", "workbench_leader_preview")
        except PermissionError as exc:
            return {
                "status": "refused",
                "reason": "public_demo_not_authorised: %s" % str(exc)[:160],
                "leader": None,
                "bbox": None,
                "overlay_is": "candidate",
            }
    try:
        return leader_preview_mod.preview(
            occurrence_id=occurrence_id, version=version)
    except Exception as exc:  # the UI must get a reason, not a stack trace
        return {
            "status": "refused",
            "reason": "preview_error: %s" % str(exc)[:200],
            "leader": None,
            "bbox": None,
            "overlay_is": "candidate",
        }


def _page_render_gate(version=None):
    """Authorise PDF page rendering for PUBLIC DEMO before any pixel is drawn.

    R09: the owner explicitly authorised public_demo for the catalogue. The gate
    still runs, because "the owner said yes once" must be a registry fact, not an
    assumption baked into the UI. If the permission ever goes back to pending,
    rendering stops here and the UI falls back to the synthetic sheet.
    """
    from partresolver import sources as sources_mod
    pdf = evidence_version_pdf(version)
    sources_mod.require_path(pdf, "public_demo", "workbench_render")
    return pdf


def evidence_version_pdf(version=None):
    """Which PDF file backs a document version.

    R09 rework bug #4: this used to compare the SUBSTRING "2743b9" against
    resolve_version(version). But resolve_version already returns the ID, and the
    guard was written against the raw label ("2003"), so every edition fell
    through to the issue-B PDF. The workbench then opened the WRONG document for
    the 2003 anchors: locate_drawing_page saw a SHA mismatch, refused to locate,
    and the UI fell back while the BOM pager still reported issue-B pages.

    Map by the RECORDED SHA instead of by an ID substring: the SHA is the thing
    the locator verifies, so choosing the file by it cannot drift from the check.
    """
    from partresolver import config as _config
    resolved = evidence.resolve_version(version)
    sha = evidence.version_sha(resolved)
    candidates = [
        (_config.W3_PDF_ISSUE_B, "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"),
        (_config.ROOT / "data" / "private" / "tetrapak" / "raw" / "TP-A1-SPC-85603-0106.pdf",
         "5360c5c1f26c80c2ad57d800e5ceb21b5cdd2893648bd80726dc320e0eea0831"),
    ]
    if sha:
        for path, known_sha in candidates:
            if known_sha == sha:
                return path
    # Unknown edition: return the file whose recorded SHA matches, else raise
    # rather than silently falling back to the wrong document.
    raise WorkbenchRefused(
        "unknown_document_version",
        "无法为版次 %r 找到匹配的 PDF（recorded sha=%s）" % (version, str(sha)[:16]))


@timed("render_ms")
def render_page(version=None, page=None, dpi=150, principal_id="tech:demo"):
    """Render ONE real catalogue page to PNG, gated by public_demo permission."""
    require_permission(principal_id, "case:observe")
    if page is None:
        raise WorkbenchRefused("page_required", "需要页号")
    page = int(page)
    if page < 1:
        raise WorkbenchRefused("bad_page", "页号必须为正")
    try:
        from partresolver import sources as sources_mod
        pdf = evidence_version_pdf(version)
        sources_mod.require_path(pdf, "public_demo", "workbench_render")
    except PermissionError as exc:
        raise WorkbenchRefused("public_demo_not_authorised", str(exc)[:200]) from exc
    try:
        import fitz
    except ImportError as exc:
        raise WorkbenchRefused("no_pymupdf", "PyMuPDF 不可用，无法渲染真实页") from exc
    dpi = max(72, min(220, int(dpi)))
    pdf_bytes = pdf.read_bytes()
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if page > doc.page_count:
            raise WorkbenchRefused("page_out_of_range",
                                   "页号超出范围（共 %d 页）" % doc.page_count)
        sheet = doc[page - 1]
        page_rect = tuple(sheet.rect)
        rotation = sheet.rotation
        rendered = sheet.get_pixmap(dpi=dpi)
        import base64
        png = base64.b64encode(rendered.tobytes("png")).decode("ascii")
    expected_sha = evidence.version_sha(version)
    return {
        "page": page,
        "dpi": dpi,
        "png_base64": png,
        "media_type": "image/png",
        "width": rendered.width,
        "height": rendered.height,
        "page_rect": page_rect,
        "rotation": rotation,
        "pdf_path": str(pdf),
        "pdf_sha256": sha,
        "expected_pdf_sha256": expected_sha,
        "sha_matches": sha == expected_sha,
        "source_id": "DOC:TP-A1-SPC-85603-0106",
    }


@timed("retrieval_ms")
def occurrence_evidence(occurrence_id, version=None, principal_id="tech:demo"):
    """Evidence for ONE occurrence: the identity triple the UI must display."""
    require_permission(principal_id, "case:observe")
    record = bom.record_by_occurrence(occurrence_id, version)
    if record is None:
        raise WorkbenchRefused("occurrence_not_found",
                               "找不到该 occurrence", occurrence_id=occurrence_id)
    return {
        "occurrence_id": record["occurrence_id"],
        "evidence_id": record["evidence_id"],
        "part_number": record["part_number"],
        "bom_position": record["bom_position"],
        "quantity": record["quantity"],
        "pdf_page": record["pdf_page"],
        "document_id": record["document_id"],
        "document_version_id": record.get("document_version_id"),
        "pdf_sha256": record["pdf_sha256"],
        "version_sha": evidence.version_sha(version),
    }


# --------------------------------------------------------------- case actions
def _inherited_text(store_path, thread):
    """The case's own latest observation text, for a supplement run.

    Mirrors cli._inherited_text so the workbench and the accepted CLI cannot
    disagree about what "just add the position" means.
    """
    if not thread:
        return ""
    path = Path(store_path)
    if not path.is_file():
        return ""
    try:
        conn = case.open_store_readonly(path)
    except Exception:
        return ""
    try:
        row = case.case_by_thread(conn, thread)
        if row is None:
            return ""
        latest = case.latest_observation(conn, row["case_id"])
        return (latest or {}).get("text_raw") or ""
    except Exception:
        return ""
    finally:
        conn.close()


def _store_case_version(store_path, thread):
    """The version the CASE ITSELF is bound to, read-only; None when unknown.

    This mirrors graph._intake_observation's inheritance order
    (bound_version -> pending_version -> requested_version) so the adapter can
    resolve the edition the business layer will ACTUALLY run against instead of
    guessing its own default.
    """
    if not thread:
        return None
    path = Path(store_path)
    if not path.is_file():
        return None
    try:
        conn = case.open_store_readonly(path)
    except Exception:
        return None
    try:
        row = case.case_by_thread(conn, thread)
        if row is None:
            return None
        return (row["bound_version"] or row["pending_version"]
                or row["requested_version"])
    except Exception:
        return None
    finally:
        conn.close()


def _store_case_asset(store_path, thread):
    if not thread:
        return None
    path = Path(store_path)
    if not path.is_file():
        return None
    try:
        conn = case.open_store_readonly(path)
    except Exception:
        return None
    try:
        row = case.case_by_thread(conn, thread)
        if row is None:
            return None
        return row.get("asset_id")
    except Exception:
        return None
    finally:
        conn.close()


def _store_case_configuration(store_path, thread):
    """The configuration the CASE is bound to, read-only; None when unknown.

    Same inheritance order as graph._intake_observation (bound_configuration ->
    pending_configuration -> requested_configuration), so the adapter can predict
    with the configuration the graph will ACTUALLY run with.
    """
    if not thread:
        return None
    path = Path(store_path)
    if not path.is_file():
        return None
    try:
        conn = case.open_store_readonly(path)
    except Exception:
        return None
    try:
        row = case.case_by_thread(conn, thread)
        if row is None:
            return None
        return (row["bound_configuration"] or row["pending_configuration"]
                or row["requested_configuration"])
    except Exception:
        return None
    finally:
        conn.close()


def _resolve_run_version(store_path, thread, *, version, document_version_id):
    """Resolve the edition ONCE, BEFORE any evidence decision.

    R09 reacceptance3 P0 (the same defect twice, in two places): version
    resolution used to happen at the POINT OF USE. Every use that said
    "document_version_id or version" therefore invented the DEFAULT edition
    (2003) whenever a resume inherited the version from the case, while the
    graph inherited the case's real edition (issue-B). The two paths then
    disagreed -- accepting a fully cancelled pair of fields and refusing a
    correct one. One placeholder is resolved here and every later check,
    including the graph payload, consumes THAT value.

    Returns (version_text, version_id).
    """
    candidate = version
    if candidate in (None, ""):
        candidate = _store_case_version(store_path, thread)
    try:
        version_id = evidence.resolve_version(candidate)
    except ValueError as exc:
        raise WorkbenchRefused("unknown_document_version", str(exc),
                               version=candidate) from exc
    if document_version_id not in (None, ""):
        stated = evidence.resolve_version(document_version_id)
        if str(stated) != str(version_id):
            # The caller's two statements disagree: the run is against one
            # edition, the citation claims another.
            raise WorkbenchRefused(
                "citation_version_conflict",
                "提交的证据版次与本次办理的版次不一致，拒绝出单",
                run_version=version_id, citation_version=stated,
                occurrence_id=None)
    return (candidate if candidate not in (None, "") else version_id), version_id


def _assert_citation_belongs(store_path, case_id, revision, *, version,
                            occurrence_id, evidence_id, document_version_id,
                            position=None, run_version=None):
    """Refuse a draft whose citation does not belong to the case's own evidence.

    R09 rework bug #1 (P0): the browser posted the 2003 evidence identity while
    naming version=issue-B. The graph re-ran retrieval for issue-B, found the
    same part at the same position, and wrote a draft -- so the engineer saw the
    2003 line and the document saved an issue-B line. Nothing compared the two.

    R09 reacceptance3 (P0, twice): the comparison itself was made against a
    DEFAULT invented at the point of use, and an explicit occurrence that did
    not resolve fell back to the evidence id -- so "occurrence from 2003,
    evidence from issue-B" was accepted by silently keeping the half that
    happened to name a row. There is no fallback now: every field the caller
    supplied must resolve to the SAME row, and that row must be the one the
    case approved.
    """
    if not (occurrence_id or evidence_id or document_version_id):
        return None
    # The edition is resolved by the caller BEFORE this runs, and the value is
    # passed in so nothing here can invent a second, different default.
    claimed = evidence.resolve_version(
        run_version if run_version is not None else version)
    # An occurrence, when named, IS the citation: it is resolved in the claimed
    # edition and nowhere else. The rule is explicit -- "the row I named, in the
    # edition I named" -- not a wandering fallback.
    # (Falling back to the evidence id when the occurrence failed to resolve is
    # exactly what let contradicting fields through: the occurrence named
    # edition A, the evidence named edition B, and the adapter quietly adopted
    # whichever half still resolved.)
    if occurrence_id:
        record = bom.record_by_occurrence(occurrence_id, claimed)
    elif evidence_id:
        # Evidence-only callers keep working: with no occurrence named there is
        # nothing to fall back FROM, so this is the primary key, not a rescue.
        record = bom.record_by_evidence(evidence_id, claimed)
    else:
        record = None
    if record is None:
        raise WorkbenchRefused(
            "citation_not_in_claimed_version",
            "提交的证据在声明的版次里不存在", occurrence_id=occurrence_id,
            evidence_id=evidence_id, document_version_id=document_version_id,
            resolved_version=claimed)
    problems = []
    if str(record.get("document_version_id")) != str(claimed):
        problems.append({"field": "document_version_id",
                         "expected": claimed,
                         "found": record.get("document_version_id")})
    if evidence_id and str(record.get("evidence_id")) != str(evidence_id):
        problems.append({"field": "evidence_id", "expected": evidence_id,
                         "found": record.get("evidence_id")})
    if position is not None and str(record.get("bom_position")).strip() != str(position).strip():
        problems.append({"field": "bom_position", "expected": position,
                         "found": record.get("bom_position")})
    if problems:
        raise WorkbenchRefused("citation_identity_mismatch",
                               "提交的证据身份与声明版次不一致",
                               problems=problems)

    # Whether THIS revision approved the occurrence is checked AFTER the graph
    # runs (the revision does not exist yet at submit time). See run_request.
    return record


def run_request(store_path, *, text, thread, principal_id, confirmed_by=None,
                configuration=None, version=None, position=None, quantity=None,
                operation_id=None, budget=8, occurrence_id=None,
                evidence_id=None, document_version_id=None, asset_id=None, routed_intent=None):
    """One maintenance case -> (maybe) an evidence-backed draft.

    This is the SAME graph invoke() the accepted CLI uses (cli.cmd_request).
    Nothing about authorisation, position provenance or draft creation is
    re-implemented here.
    """
    require_permission(principal_id, "case:observe")
    if confirmed_by is not None:
        # The confirmation's authority is checked by the graph/service, but we
        # refuse early with an explicit reason instead of an obscure block.
        require_permission(confirmed_by, "check:approve")
        # R09 reacceptance4 P0: "confirm the part by its evidence" is the
        # project's core promise, so a confirmation that names no evidence is not
        # a confirmation. The workbench used to accept {"position": "A023.1"}
        # alone, let the graph pick a row, write the engineering confirmation and
        # the draft, and only afterwards did the page learn WHICH row it had
        # confirmed. Nothing in the record could show the engineer had seen it.
        # The browser now reads the row first (/api/row) and submits it; a caller
        # that names no row here is refused BEFORE any write.
        # (The accepted CLI does not come through this adapter -- cli.cmd_request
        # goes straight to the graph -- so its behaviour is untouched.)
        if not (occurrence_id or evidence_id or clarification_state.application_requested(text)):
            raise WorkbenchRefused(
                "confirmation_requires_bound_evidence",
                "工程确认必须先绑定所选 BOM 行与证据身份，拒绝出单",
                position=position, thread=thread)

    # Resolve the text the graph will ACTUALLY use BEFORE any evidence decision.
    # R09 rework #3: residue of the previous design was that a resume predicted on
    # the raw (empty) text and only later inherited the case's description, so the
    # prediction and the real confirmation looked at different queries -- and the
    # confirmation then picked a different row with nobody comparing it.
    # There is now ONE text for prediction and execution.
    inherited = False
    if not text:
        text = _inherited_text(str(store_path), thread)
        inherited = bool(text)

    # Resolve the edition ONCE, before ANY evidence decision or graph run.
    # A resume that names no version inherits the case's own edition here, so
    # the adapter, the graph payload and the post-write readback all consume the
    # SAME value. (Previously each site said "document_version_id or version",
    # invented the default 2003 on a resume, and disagreed with the graph, which
    # inherited issue-B -- refusing the correct submission and accepting a
    # contradictory one.)
    clarification_version_supplied = bool(version or document_version_id)
    if not (clarification_version_supplied or confirmed_by or occurrence_id or evidence_id or inherited):
        version = retrieve.version_from_text(text)
    version, run_version_id = _resolve_run_version(
        store_path, thread, version=version,
        document_version_id=document_version_id)

    # R09 reacceptance5: the CONFIGURATION needed the same treatment. On a resume
    # that omitted it, the adapter's prediction ran with configuration=None while
    # the graph inherited the case's 630451-0200 -- two different contexts, and the
    # prediction ("which row will be confirmed?") was answering a question nobody
    # was about to ask. One value is resolved here and used by both.
    configuration = configuration or _store_case_configuration(store_path, thread)
    stored_asset = _store_case_asset(store_path, thread)
    if stored_asset and asset_id and str(stored_asset) != str(asset_id):
        raise WorkbenchRefused(
            "case_asset_mismatch",
            "该维修单已绑定资产 %s，不能改用资产 %s 覆盖；请新建独立维修单"
            % (stored_asset, asset_id),
            stored_asset=stored_asset,
            requested_asset=asset_id,
        )
    asset_id = asset_id or stored_asset
    if asset_id or asset_context.match_option_rule(text) is not None:
        if Path(store_path).is_file():
            with closing(open_store_readonly(store_path)) as conn:
                pre_asset = asset_context.resolve_asset_context(
                    conn, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
                )
        else:
            pre_asset = asset_context.resolve_asset_context(
                None, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
            )
        if pre_asset.get("status") == "ok":
            configuration = configuration or pre_asset.get("configuration_id")

    # Refuse a citation that does not belong to the claimed version BEFORE the
    # graph runs, so a cross-edition submit never even reaches a write.
    citation = _assert_citation_belongs(
        store_path, None, None, version=version,
        occurrence_id=occurrence_id, evidence_id=evidence_id,
        document_version_id=document_version_id, position=position,
        run_version=run_version_id)

    # R09 rework #2 (P0): a citation can be REAL, in the right edition, and still
    # be the wrong ROW. Position "100" exists in several assemblies of the same
    # manual, so submitting another assembly's line passed every earlier check
    # while the graph resolved request 495765-0000 and wrote ITS row -- the
    # engineer saw one BOM line, the order recorded another.
    # The submitted citation must therefore decide WHICH row is confirmed. We
    # pin the selection to it: the graph may only confirm the occurrence the
    # caller actually submitted, and the position is taken from that row.
    if citation is not None:
        resolved_row = citation
        if str(resolved_row.get("bom_position")).strip() != str(
                (position if position is not None else resolved_row.get("bom_position"))).strip():
            raise WorkbenchRefused(
                "citation_position_mismatch",
                "提交的证据行与所选位号不一致，拒绝出单",
                row_position=resolved_row.get("bom_position"), selected=position)
        position = resolved_row.get("bom_position")
        # A position alone does not identify a row: the same manual reuses
        # position 100 across assemblies, so retrieval can legitimately resolve a
        # DIFFERENT line for the same position. Predict what retrieval will
        # confirm BEFORE the graph writes a confirmation, and refuse if it is not
        # the submitted row.
        # Predict with the EXACT text/position the graph will run with
        # (inherited text included, position taken from the submitted row).
        verdict, value = _predict_confirmed_occurrence(
            text, version, configuration, position, principal_id, inherited,
            asset_id=asset_id, store_path=store_path)
        if verdict != "ok":
            if value == "asset_option_mismatch":
                raise WorkbenchRefused(
                    "asset_option_mismatch",
                    "提交的料号与资产当前有效装机选件不一致，拒绝出单",
                    position=position,
                    submitted_occurrence=resolved_row["occurrence_id"])
            # Cannot prove WHICH row would be confirmed -> do not write a
            # confirmation at all. Treating "unknown" as "allowed" is what let a
            # resume confirm a different row.
            raise WorkbenchRefused(
                "citation_row_unresolved",
                "无法确定本次会确认哪一条 BOM 行，拒绝出单",
                reason=value, position=position,
                submitted_occurrence=resolved_row["occurrence_id"])
        if str(value) != str(resolved_row["occurrence_id"]):
            raise WorkbenchRefused(
                "citation_row_mismatch",
                "所选位号在本次检索中会解析到另一条 BOM 行，拒绝出单",
                submitted_occurrence=resolved_row["occurrence_id"],
                resolved_occurrence=value, position=position)

    payload = {
        "thread_id": thread,
        "principal_id": principal_id,
        "requested_text": text,
        "routed_intent": routed_intent,
        "requested_text_inherited": inherited,
        "requested_configuration": configuration,
        "requested_version": version,
        "clarification_version_supplied": clarification_version_supplied,
        "asset_id": asset_id,
        "budget_left": budget,
        "confirmed_by": confirmed_by,
        "selected_position": position,
        "request_quantity": quantity,
        "operation_id": operation_id,
        "position_supplied": position is not None,
        # The occurrence the caller already read and selected. Handing it to the
        # graph means the confirmation is about THAT row, not about whichever row
        # retrieval happens to land on for the position.
        "occurrence_id": occurrence_id,
    }
    out = rgraph.build_graph(None, str(store_path)).invoke(payload)

    # --- post-write verification (this is what bug #1 was really about) ------
    # A draft must not be written from evidence the caller did NOT submit. If the
    # caller supplied a citation, the stored line has to BE that citation; if the
    # graph resolved a different occurrence, the draft is refused and rolled back
    # by deleting the rows it just created.
    written = out.get("request") or {}
    request_id = written.get("request_id")
    produced = (out.get("readback") or {}).get("lines") or []

    # Did the revision that just ran actually approve the occurrence the caller
    # submitted? If not, the draft cites evidence the engineering check never
    # looked at -- refuse and roll back.
    if occurrence_id and request_id and out.get("case_id"):
        approved = _approved_occurrences(store_path, out.get("case_id"),
                                         out.get("applied_revision"))
        if approved and str(occurrence_id) not in {str(x) for x in approved}:
            _discard_draft(store_path, request_id)
            raise WorkbenchRefused(
                "citation_not_approved_by_this_revision",
                "提交的证据不在本次修订的工程核验范围内，草稿已撤回",
                submitted_occurrence=occurrence_id, approved=sorted(approved),
                request_id=request_id)
    if occurrence_id and request_id and produced:
        stored = produced[0]
        if str(stored.get("occurrence_id")) != str(occurrence_id):
            _discard_draft(store_path, request_id)
            raise WorkbenchRefused(
                "server_citation_diverged",
                "服务端解析出的证据与提交的证据不一致，草稿已撤回",
                submitted_occurrence=occurrence_id,
                server_occurrence=stored.get("occurrence_id"),
                request_id=request_id)
        claimed_version = run_version_id
        if str(stored.get("document_version_id")) != str(claimed_version):
            _discard_draft(store_path, request_id)
            raise WorkbenchRefused(
                "server_version_diverged",
                "服务端写出的版次与提交的版次不一致，草稿已撤回",
                submitted_version=run_version_id,
                server_version=stored.get("document_version_id"),
                request_id=request_id)

    result = {
        "case_id": out.get("case_id"),
        # Echo the thread so the browser can keep addressing the SAME case when
        # it later supplies the missing position (F01 recovery).
        "thread": thread,
        "status": out.get("status"),
        "revision": out.get("applied_revision"),
        "check": (out.get("check") or {}).get("verdict"),
        "reasons": out.get("reasons") or [],
        "candidates": out.get("candidate_refs") or [],
        "requires_position_selection": bool(out.get("requires_position_selection")),
        "asset_id": out.get("asset_id") or asset_id,
        "asset_context": out.get("asset_context"),
        "inventory": out.get("inventory"),
        "request": out.get("request"),
        "trace": [s.get("step") for s in out.get("trace") or []],
        "tool_calls": [{"tool": c.get("tool"), "ok": c.get("ok")}
                       for c in (out.get("tool_calls") or [])],
    }
    if out.get("request") and out["request"].get("request_id"):
        with closing(open_store(store_path)) as conn:
            result["readback"] = request_mod.read_back(
                conn, out["request"]["request_id"])
    return result


def _approved_occurrences(store_path, case_id, revision):
    """The occurrences the engineering check approved for one revision.

    The draft cites occurrence X; the revision's engineering check approved the
    set S. If X is not in S, the draft is citing evidence this revision never
    verified -- the exact defect the acceptance found with cross-edition submits.
    """
    if not case_id:
        return None
    try:
        with closing(open_store_readonly(store_path)) as conn:
            # R09 reacceptance4: this used to ask for a column named "check",
            # while the schema (case.py:67) and every other reader (case.py:346,
            # request.py:189) use "check_json". The query raised, the except
            # swallowed it, and the answer was always None -- which every caller
            # read as "cannot prove, do not assert". The post-write verification
            # this function exists for has therefore never actually run.
            row = conn.execute(
                'SELECT "check_json" AS check_json FROM observation'
                " WHERE case_id=? AND revision=?",
                (case_id, revision)).fetchone()
    except Exception:
        return None
    if row is None or not row["check_json"]:
        return None
    try:
        verdict = (json.loads(row["check_json"])
                   if isinstance(row["check_json"], str) else row["check_json"])
        if not isinstance(verdict, dict):
            return None
        return set(verdict.get("occurrence_ids") or [])
    except (ValueError, TypeError):
        return None


def _discard_draft(store_path, request_id):
    """Remove a draft the server just wrote from the WRONG evidence.

    Deleting is the honest rollback here: leaving the row would mean "we refused
    you" while the order still exists, which is exactly the inconsistency the
    acceptance found. The audit event explains it.
    """
    try:
        with closing(case.open_store(store_path)) as conn:
            with conn:
                row = conn.execute("SELECT case_id, case_revision FROM part_request"
                                   " WHERE request_id=?", (request_id,)).fetchone()
                if row is None:
                    return False
                case_id, revision = row["case_id"], row["case_revision"]
                # revision_confirmation is keyed by case_id+revision, NOT by
                # request_id. Deleting by a non-existent column raised, the bare
                # except swallowed it, and the shared transaction rolled back
                # every delete -- so the wrong-evidence draft survived.
                conn.execute("DELETE FROM part_request_line WHERE request_id=?", (request_id,))
                conn.execute("DELETE FROM revision_confirmation"
                             " WHERE case_id=? AND revision=?",
                             (case_id, revision))
                conn.execute("DELETE FROM part_request WHERE request_id=?", (request_id,))
                columns = {r[1] for r in conn.execute("PRAGMA table_info(audit_event)")}
                payload = json.dumps({"reason": "citation_diverged"}, ensure_ascii=False)
                stamp = __import__("datetime").datetime.utcnow().isoformat(timespec="seconds")
                if "revision" in columns:
                    conn.execute(
                        "INSERT INTO audit_event (event_id, case_id, request_id, revision,"
                        " event_kind, payload, created_at) VALUES (?,?,?,?,?,?,?)",
                        ("AUD:" + request_id[-12:] + ":rollback", case_id, request_id,
                         revision, "draft_rolled_back", payload, stamp))
                else:
                    conn.execute(
                        "INSERT INTO audit_event (event_id, case_id, request_id,"
                        " event_kind, payload, created_at) VALUES (?,?,?,?,?,?)",
                        ("AUD:" + request_id[-12:] + ":rollback", case_id, request_id,
                         "draft_rolled_back", payload, stamp))
            left = conn.execute("SELECT COUNT(*) FROM part_request WHERE request_id=?",
                                (request_id,)).fetchone()[0]
            return left == 0
    except Exception:
        # Rollback is best-effort; the refusal still stands.
        return False


def approve(store_path, request_id, principal_id, version=None):
    """Engineer approval, bound to the draft's document version."""
    require_permission(principal_id, "check:approve")
    with closing(open_store(store_path)) as conn:
        row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                           (request_id,)).fetchone()
        if row is None:
            raise WorkbenchRefused("request_not_found", "没有这张需求单",
                                   request_id=request_id)
        line = conn.execute(
            "SELECT document_version_id FROM part_request_line WHERE request_id=?",
            (request_id,)).fetchone()
        resolved = version or (line["document_version_id"] if line else None)
        try:
            return approval_mod.approve(conn, request_id, row["case_id"],
                                        principal_id, resolved,
                                        actor_principal=principal_id)
        except approval_mod.ApprovalRefused as exc:
            raise WorkbenchRefused(exc.code, str(exc), detail=exc.detail) from exc


def submit(store_path, request_id, principal_id, version=None,
           operation_id=None, simulate_lost_reply=False):
    """Simulated submission: gate -> enqueue -> deliver, version checked twice."""
    require_permission(principal_id, "request:submit")
    with closing(open_store(store_path)) as conn:
        try:
            enq = dispatch_mod.enqueue(conn, request_id, version,
                                       principal_id=principal_id,
                                       operation_id=operation_id)
        except dispatch_mod.DispatchRefused as exc:
            return {"submitted": False, "code": exc.code, "detail": exc.detail}
        existing = enq.get("event")
        if enq.get("enqueued"):
            event_id = enq["event_id"]
        elif existing and existing["status"] == dispatch_mod.PENDING:
            event_id = existing["event_id"]
        else:
            return {"submitted": False, "gate": enq.get("gate"),
                    "existing": enq.get("existing")}
        delivered = dispatch_mod.deliver(conn, event_id, version,
                                         lose_reply=simulate_lost_reply)
    return {"submitted": delivered.get("delivered", False),
            "event_id": event_id, "result": delivered}


def reconcile(store_path, principal_id="eng:demo"):
    """Work orders vs receipts vs audit, read-only unless recovery is asked."""
    with closing(open_store(store_path)) as conn:
        return dispatch_mod.reconcile(conn)


# ------------------------------------------------------------------- read back
def read_request(store_path, request_id, principal_id="auditor:demo"):
    require_permission(principal_id, "case:read")
    with closing(open_store_readonly(store_path)) as conn:
        if not request_mod._has_requests_table(conn):
            raise WorkbenchRefused("request_not_found", "该库没有需求单表")
        data = request_mod.read_back(conn, request_id)
    if not data:
        raise WorkbenchRefused("request_not_found", "没有这张需求单",
                               request_id=request_id)
    return data


def trace_chain(store_path, case_id, request_id=None, principal_id="auditor:demo"):
    """Full audit chain: observations, requests, audit events, tool calls.

    READ-ONLY by construction (open_store_readonly); the UI's 'audit replay'
    must never mutate the business store. test_r07_release asserts the same
    property with a sha256 before/after.
    """
    require_permission(principal_id, "case:read")
    with closing(open_store_readonly(store_path)) as conn:
        chain = request_mod.trace_chain(conn, case_id, request_id)
    return chain


def case_state(store_path, case_id, principal_id="auditor:demo"):
    """Reload ONE case with its blocked reason, so a refresh can continue it.

    R09 rework bug #2: a refresh reset the page to the demo example because the
    case identity lived only in page memory. The server must be able to hand back
    the case, its latest observation, why it stopped, and the positions that
    would unblock it.
    """
    require_permission(principal_id, "case:read")
    path = Path(store_path)
    if not path.is_file():
        raise WorkbenchRefused("case_not_found", "业务库不存在")
    with closing(open_store_readonly(path)) as conn:
        row = conn.execute("SELECT * FROM maintenance_case WHERE case_id=?",
                           (case_id,)).fetchone()
        if row is None:
            raise WorkbenchRefused("case_not_found", "没有这张维修单", case_id=case_id)
        item = dict(row)
        obs = conn.execute(
            # "check" is a reserved word in SQLite; quote it or the query
            # dies with a syntax error (found by the R09 rework probe).
            # Alias away from the reserved word entirely: SQLite rejects
            # "... AS check" even when the column itself is quoted.
            'SELECT revision, text_raw, status, reasons, "check" AS check_json, asset_context_json'
            " FROM observation WHERE case_id=? ORDER BY revision DESC LIMIT 1",
            (case_id,)).fetchone()
        item["latest_observation"] = dict(obs) if obs else None
        if item["latest_observation"] and item["latest_observation"].get("asset_context_json"):
            try:
                item["asset_context"] = json.loads(item["latest_observation"]["asset_context_json"])
            except (ValueError, TypeError):
                item["asset_context"] = None
        elif item.get("asset_id"):
            try:
                item["asset_context"] = asset_context.resolve_asset_context(
                    conn, item.get("asset_id"), version=item.get("bound_version") or item.get("requested_version")
                )
            except Exception:
                item["asset_context"] = None
        else:
            item["asset_context"] = None
        requests = []
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "part_request" in present:
            for req in conn.execute(
                    # part_request has no request_quantity column: the quantity
                    # lives on part_request_line. Selecting a guessed column made
                    # the whole reload fail, so a refreshed page could not resume.
                    "SELECT request_id, status FROM part_request"
                    " WHERE case_id=? ORDER BY created_at", (case_id,)).fetchall():
                entry = dict(req)
                if "work_order" in present:
                    wo = conn.execute("SELECT work_order_id FROM work_order WHERE request_id=?",
                                      (req["request_id"],)).fetchone()
                    entry["work_order_id"] = wo[0] if wo else None
                if "dispatch_receipt" in present:
                    rc = conn.execute("SELECT receipt_id FROM dispatch_receipt WHERE request_id=?",
                                      (req["request_id"],)).fetchone()
                    entry["receipt_id"] = rc[0] if rc else None
                requests.append(entry)
        item["requests"] = requests
    item["blocked"] = bool(item.get("status") in ("NEEDS_EVIDENCE", "HUMAN_REVIEW")
                           and not requests)
    item["reasons"] = []
    if item["latest_observation"]:
        try:
            item["reasons"] = json.loads(item["latest_observation"].get("reasons") or "[]")
        except (ValueError, TypeError):
            item["reasons"] = []
    item["position_options"] = []
    item["candidates"] = []
    if item["blocked"] and item.get("latest_observation"):
        # Derive the candidate positions from the STORED observation text using
        # the same retrieval the workbench uses. An auditor has case:read only,
        # so the lookup runs internally (read-only, no new authority granted):
        # the caller still cannot create or confirm anything.
        text = item["latest_observation"].get("text_raw") or ""
        options = _position_options_for_text(
            text, item.get("requested_configuration"), item.get("requested_version"))
        item["position_options"] = options
    return item


def _with_version(candidates, resolved_version):
    """Attach each candidate's own document_version_id.

    The row identity the browser submits must be the row's edition. The graph's
    projection keeps only a fixed key set, so the version per candidate is
    re-attached here from the resolved answer. This is a transport fix, not a
    business rule: the value comes from retrieval, not from the client.
    """
    out = []
    for candidate in candidates:
        item = dict(candidate)
        if not item.get("document_version_id"):
            item["document_version_id"] = item.get("version") or resolved_version
        out.append(item)
    return out


def _predict_confirmed_occurrence(text, version, configuration, position, principal_id,
                                  inherited=False, asset_id=None, store_path=None):
    """Which occurrence WILL the confirm step pick for this request?

    Mirrors the graph's own retrieval (same tool, same text transformations,
    including "inherited text drops position claims") so there is ONE decision
    chain rather than an adapter guess next to a real confirmation.

    Returns ("ok", occurrence_id) only when the outcome is UNAMBIGUOUS.
    Returns ("unpredictable", reason) otherwise -- and callers must treat that as
    a refusal, not as permission. Skipping the check when prediction is
    impossible is exactly how the resume path confirmed a different row.
    """
    try:
        query_text = text
        if inherited:
            query_text = retrieve.without_position_claims(query_text)
        positions = retrieve.positions_from_text(query_text)
        if position is not None and str(position).upper() not in positions:
            # Same rule as node_gather: append the selected position.
            query_text = ("%s Pos %s" % (query_text, position)).strip()
        result = search_candidates(query_text, configuration, version, principal_id,
                                   asset_id=asset_id, store_path=store_path)
    except WorkbenchRefused:
        return "unpredictable", "retrieval_refused"
    except Exception:
        return "unpredictable", "retrieval_error"
    candidates = result.get("candidates") or []
    if not candidates:
        if result.get("verdict_reason") == "asset_option_mismatch":
            return "unpredictable", "asset_option_mismatch"
        return "unpredictable", "no_candidates"
    if position is not None:
        match = [c for c in candidates
                 if str(c.get("bom_position")).strip() == str(position).strip()]
        if len(match) != 1:
            return "unpredictable", "position_not_unique(%d)" % len(match)
        return "ok", match[0].get("occurrence_id")
    if len(candidates) != 1:
        return "unpredictable", "several_candidates"
    return "ok", candidates[0].get("occurrence_id")


def _position_options_for_text(text, configuration=None, version=None):
    """Read-only: which physical positions would resolve this blocked query."""
    if not text:
        return []
    try:
        from partresolver import retrieve as _retrieve
        raw = _retrieve.search(text, version, configuration)
    except Exception:
        return []
    return _position_options({"positions": raw.get("positions") or [],
                              "constraints": raw.get("constraints") or {}})


def work_order_chain(store_path, work_order_id, principal_id="auditor:demo"):
    """Enter the audit from a DELIVERED WORK ORDER (not from a case id).

    R09 rework bug #3: after working F01 there was no way back to the P01 audit,
    and the old script accepted any trace text. This resolves
    work_order -> request -> case -> audit, so the entry point is the actual
    business document.
    """
    require_permission(principal_id, "case:read")
    path = Path(store_path)
    if not path.is_file():
        raise WorkbenchRefused("store_missing", "业务库不存在")
    with closing(open_store_readonly(path)) as conn:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "work_order" not in present:
            raise WorkbenchRefused("work_order_not_found", "该库没有工单表")
        wo = conn.execute("SELECT * FROM work_order WHERE work_order_id=?",
                          (work_order_id,)).fetchone()
        if wo is None:
            raise WorkbenchRefused("work_order_not_found", "没有这张工单",
                                   work_order_id=work_order_id)
        order = dict(wo)
        receipt = None
        if "dispatch_receipt" in present:
            rc = conn.execute("SELECT * FROM dispatch_receipt WHERE work_order_id=?",
                              (work_order_id,)).fetchone()
            receipt = dict(rc) if rc else None
        chain = request_mod.trace_chain(conn, order["case_id"], order["request_id"])
    return {"work_order": order, "receipt": receipt, "case_id": order["case_id"],
            "request_id": order["request_id"], "trace": chain}


def _product_version(version):
    try:
        return evidence.resolve_version(version)
    except ValueError as exc:
        raise WorkbenchRefused("unknown_version", "请选择已登记的资料版次") from exc


@timed("retrieval_ms")
def product_catalogue(version, configuration, principal):
    require_permission(principal, "case:observe")
    version_id = _product_version(version)
    configurations = relations.configurations(version_id)
    if configuration and configuration not in configurations:
        raise WorkbenchRefused("unknown_configuration", "当前版次没有该配置")
    return {"document_version_id": version_id, "configurations": configurations,
            "assemblies": relations.assemblies_in_configuration(configuration, version_id)
            if configuration else []}


def product_assembly_links(version, configuration, principal):
    catalogue = product_catalogue(version, configuration, principal)
    if not configuration:
        raise WorkbenchRefused("unknown_configuration", "请选择当前版次的有效配置")
    version_id = catalogue["document_version_id"]
    return {"document_version_id": version_id, "configuration": configuration,
            "links": relations.assembly_links(configuration, version_id)}


@timed("retrieval_ms")
def product_drawing_check(assemblies, version, configuration, principal):
    catalogue = product_catalogue(version, configuration, principal)
    requested = list(dict.fromkeys(item.strip() for item in (assemblies or "").split(",") if item.strip()))
    if not 1 <= len(requested) <= 8:
        raise WorkbenchRefused("bad_batch", "请选择 1 至 8 个装配进行核对")
    known = {item["assembly_number"] for item in catalogue["assemblies"]}
    if not known.issuperset(requested):
        raise WorkbenchRefused("unknown_assembly", "待核对装配必须属于当前配置与版次")
    try:
        pdf = _page_render_gate(version)
        located = evidence.locate_drawing_pages(requested, catalogue["document_version_id"], pdf_path=pdf)
    except PermissionError as exc:
        raise WorkbenchRefused("drawing_source_not_authorised", "当前资料未授权审图查页") from exc
    return {"configuration": configuration, "document_version_id": catalogue["document_version_id"],
            "results": [_drawing_review(item) for item in located]}


@timed("retrieval_ms")
def product_bom(assembly, version, configuration, principal):
    require_permission(principal, "case:observe")
    version_id = _product_version(version)
    if not configuration or configuration not in relations.configurations(version_id):
        raise WorkbenchRefused("unknown_configuration", "请选择当前版次的有效配置")
    if not assembly:
        raise WorkbenchRefused("assembly_required", "需要装配号")
    lines = bom.records("o.assembly_number=? AND o.configuration_id=?", (assembly, configuration),
                        version_id)
    return {"assembly_number": assembly, "document_version_id": version_id,
            "row_count": len(lines), "returned": len(lines), "complete": True, "lines": lines}


def replay_product_request(store_path, body):
    """Return an already-written product draft without re-entering its case graph."""
    if not Path(store_path).is_file():
        return None
    with closing(open_store_readonly(store_path)) as conn:
        conn.execute("BEGIN")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(part_request)")}
        if "operation_id" not in columns:
            return None
        row = conn.execute(
            "SELECT r.request_id, r.requested_by, r.confirmed_by, r.case_id, r.case_revision,"
            " c.thread_id, c.bound_configuration, c.requested_configuration, o.text_raw"
            " FROM part_request r LEFT JOIN maintenance_case c ON c.case_id=r.case_id"
            " LEFT JOIN observation o ON o.case_id=r.case_id AND o.revision=r.case_revision"
            " WHERE r.operation_id=?", (body["operation_id"],)).fetchone()
        if row is None:
            return None
        if (row["thread_id"], row["requested_by"], row["confirmed_by"]) != (
                body["thread"], body["principal_id"], body["confirmed_by"]):
            raise WorkbenchRefused("operation_id_conflict", "操作编号已关联另一笔申请")
        record = request_mod.read_back(conn, row["request_id"])
        lines = record["lines"]
        line = lines[0] if len(lines) == 1 else {}
        version = line.get("document_version_id")
        try:
            same_version = all(
                body.get(key) in (None, "") or evidence.resolve_version(body[key]) == version
                for key in ("version", "document_version_id"))
            same_quantity = float(body.get("quantity")) == line.get("request_quantity")
        except (ValueError, TypeError, OverflowError):
            same_version = same_quantity = False
        configuration = row["bound_configuration"] or row["requested_configuration"]
        position = body.get("position")
        if not (line and same_version and same_quantity
                and (body.get("text") or "") == row["text_raw"]
                and body.get("configuration") in (None, "", configuration)
                and (body.get("asset_id") or None) == (line.get("asset_id") or None)
                and (position is None or str(position).strip() == line.get("bom_position"))
                and (body.get("occurrence_id") or body.get("evidence_id"))
                and all(not body.get(key) or body[key] == line.get(key)
                        for key in ("occurrence_id", "evidence_id"))):
            raise WorkbenchRefused("operation_id_conflict", "同一操作编号的申请内容已变化，请重新确认")
        return {
            "case_id": row["case_id"], "thread": row["thread_id"],
            "status": "REQUEST_DRAFTED", "revision": row["case_revision"],
            "request": dict(record["request"], created=False, existing=True, same_operation=True),
            "readback": record,
        }


def _product_request_scope(principal):
    _require_case_reader(principal, "需求申请")
    return "case:read" in policy.resolve_principal(principal)["permissions"]


def product_request_queue(store_path, status, page, principal):
    audit_reader = _product_request_scope(principal)
    try:
        page = int(page or "1")
    except ValueError:
        page = 0
    if not 1 <= page <= 100000 or status not in (None, "DRAFT", "APPROVED", "DELIVERED", "BLOCKED"):
        raise WorkbenchRefused("invalid_queue_filter", "请选择有效的申请状态和页码")
    result = {"items": [], "total": 0, "page": page, "page_size": 20}
    if not Path(store_path).is_file():
        return result
    conditions, params = [], []
    if not audit_reader:
        conditions.append("r.requested_by=?")
        params.append(principal)
    if status:
        conditions.append("r.status=?")
        params.append(status)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with closing(open_store_readonly(store_path)) as conn:
        if request_mod._has_requests_table(conn):
            line_columns = {row["name"] for row in conn.execute("PRAGMA table_info(part_request_line)")}
            asset_column = "l.asset_id" if "asset_id" in line_columns else "NULL AS asset_id"
            result["total"] = conn.execute("SELECT COUNT(*) FROM part_request r" + where, params).fetchone()[0]
            result["items"] = [dict(row) for row in conn.execute(
                "SELECT r.request_id, r.status, r.updated_at, l.part_number, " + asset_column + ","
                " l.request_quantity, l.unit FROM part_request r LEFT JOIN part_request_line l"
                " ON l.request_id=r.request_id AND l.line_no=1" + where +
                " ORDER BY r.updated_at DESC, r.request_id DESC LIMIT 20 OFFSET ?",
                [*params, (page - 1) * 20])]
    return result


def product_request(store_path, request_id, principal, *, own=False):
    audit_reader = _product_request_scope(principal) and not own
    if Path(store_path).is_file():
        with closing(open_store_readonly(store_path)) as conn:
            if request_mod._has_requests_table(conn):
                data = request_mod.read_back(conn, request_id)
                if data["found"] and (audit_reader or data["request"]["requested_by"] == principal):
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    decision = approval_mod.latest(conn, request_id) if {
                        "part_request_approval", "approval_request_snapshot"} <= tables else None
                    order = conn.execute(
                        "SELECT w.work_order_id, w.part_number, w.quantity, w.created_at, w.synthetic,"
                        " d.receipt_id, d.received_at FROM work_order w"
                        " JOIN dispatch_receipt d ON d.work_order_id=w.work_order_id AND d.request_id=w.request_id"
                        " WHERE w.request_id=?", (request_id,)).fetchone() if {
                            "work_order", "dispatch_receipt"} <= tables else None
                    data["approval"] = {key: decision[key] for key in (
                        "approval_id", "decision", "approved_by", "approved_at")} if decision else None
                    data["delivery"] = dict(order, synthetic=bool(order["synthetic"])) if order else None
                    return data
    raise WorkbenchRefused("not_authorised", "当前身份无法读取此申请")


def product_request_action(store_path, request_id, principal, action, operation_id=None):
    require_permission(principal, "check:approve" if action == "approve" else "request:submit")
    data = product_request(store_path, request_id, principal, own=True)
    version = data["lines"][0]["document_version_id"] if data["lines"] else None
    if action == "approve":
        if not data["delivery"]:
            approve(store_path, request_id, principal, version)
    elif not data["delivery"]:
        result = submit(store_path, request_id, principal, version, operation_id)
        if not result["submitted"]:
            reason = (result.get("gate") or result.get("result") or {}).get("code") or result.get("code")
            messages = {"not_approved": "需求申请须先审批", "version_changed_since_approval": "资料版次已变化，请重新核对",
                        "payload_mismatch": "需求证据或数量已变化，请重新核对"}
            raise WorkbenchRefused(reason or "delivery_pending",
                                   messages.get(reason, "提报尚未完成，请刷新查询回执后重试"))
    return product_request(store_path, request_id, principal, own=True)


def product_work_order(store_path, work_order_id, principal):
    _product_request_scope(principal)
    if Path(store_path).is_file():
        with closing(open_store_readonly(store_path)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_order'").fetchone():
                order = conn.execute("SELECT request_id FROM work_order WHERE work_order_id=?",
                                     (work_order_id,)).fetchone()
                if order:
                    data = product_request(store_path, order["request_id"], principal)
                    if data["delivery"] and data["delivery"]["work_order_id"] == work_order_id:
                        return data
    raise WorkbenchRefused("not_authorised", "当前身份无法读取此工单回执")


def product_overview(store_path, version, principal):
    _require_case_reader(principal, "产品工作台")
    tasks = []
    total = 0
    if Path(store_path).is_file():
        with closing(open_store_readonly(store_path)) as conn:
            if request_mod._has_requests_table(conn):
                query = " FROM part_request WHERE requested_by=? AND status IN ('DRAFT', 'APPROVED')"
                total = conn.execute("SELECT count(*)" + query, (principal,)).fetchone()[0]
                tasks = [dict(row) for row in conn.execute(
                    "SELECT request_id, status, updated_at" + query
                    + " ORDER BY updated_at DESC, request_id LIMIT 10", (principal,))]
    can_view = "case:observe" in policy.resolve_principal(principal)["permissions"]
    version_id = _product_version(version)
    documents = [{key: row[key] for key in ("document_id", "document_version_id", "issue")}
                 for row in evidence.version_rows()] if can_view else []
    return {"tasks": tasks, "pending_count": total, "documents": documents,
            "document_version_id": version_id}


def workflow_overview(store_path):
    """The three-column header data: cases, their requests, their deliveries.

    Must work on a store that does not exist yet: the UI's first paint happens
    before anyone has drafted anything, and a 404 there looked like a broken
    server rather than an empty workbench.
    """
    path = Path(store_path)
    if not path.is_file():
        return {"cases": [], "counts": {t: 0 for t in DRAFT_TABLES + DELIVERY_TABLES},
                "storage": {"store": str(path), "empty": True}}
    with closing(open_store_readonly(store_path)) as conn:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        cases = []
        if "maintenance_case" in present:
            rows = conn.execute(
                "SELECT case_id, thread_id, status, created_at FROM maintenance_case"
                " ORDER BY created_at DESC LIMIT 50").fetchall()
            for row in rows:
                item = dict(row)
                item["requests"] = []
                if "part_request" in present:
                    for req in conn.execute(
                            "SELECT request_id, status FROM part_request WHERE case_id=?"
                            " ORDER BY created_at", (row["case_id"],)).fetchall():
                        req_item = dict(req)
                        req_item["work_order"] = None
                        req_item["receipt"] = None
                        if "work_order" in present:
                            # work_order has NO status column: a work order that
                            # exists is delivered. Reading a column that was not
                            # there is what made /api/overview 500.
                            wo = conn.execute(
                                "SELECT work_order_id, part_number, quantity,"
                                " document_version_id, created_at"
                                " FROM work_order WHERE request_id=?",
                                (req["request_id"],)).fetchone()
                            req_item["work_order"] = dict(wo) if wo else None
                        if "dispatch_receipt" in present:
                            rcp = conn.execute(
                                "SELECT receipt_id, work_order_id, received_at"
                                " FROM dispatch_receipt WHERE request_id=?",
                                (req["request_id"],)).fetchone()
                            req_item["receipt"] = dict(rcp) if rcp else None
                        if "outbox_event" in present:
                            ev = conn.execute(
                                "SELECT event_id, status, attempts FROM outbox_event"
                                " WHERE request_id=?", (req["request_id"],)).fetchone()
                            req_item["event"] = dict(ev) if ev else None
                        item["requests"].append(req_item)
                cases.append(item)
        # Delivered work orders are the audit ENTRY POINTS (bug #3): the user
        # comes back from the business document, not from a case id.
        work_orders = []
        if "work_order" in present:
            for wo in conn.execute(
                    "SELECT work_order_id, request_id, case_id, part_number, quantity,"
                    " document_version_id, created_at FROM work_order"
                    " ORDER BY created_at DESC LIMIT 50").fetchall():
                entry = dict(wo)
                entry["receipt_id"] = None
                if "dispatch_receipt" in present:
                    rc = conn.execute(
                        "SELECT receipt_id FROM dispatch_receipt WHERE work_order_id=?",
                        (wo["work_order_id"],)).fetchone()
                    entry["receipt_id"] = rc[0] if rc else None
                work_orders.append(entry)
        return {
            "cases": cases,
            "work_orders": work_orders,
            "counts": table_counts(conn, DRAFT_TABLES + DELIVERY_TABLES),
            "storage": {"store": str(store_path)},
        }
