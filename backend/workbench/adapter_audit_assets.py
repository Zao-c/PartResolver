# -*- coding: utf-8 -*-
"""R09 workbench adapters, LAYER 1: permissions, store handles, audit and asset views.

Why this module exists
----------------------
``workbench/adapters.py`` grew into one 1,900-line file that mixed six business
sub-domains. This module is the BOTTOM layer of the flat split: it owns the pieces
everything else needs and depends on nothing above it.

Contents
--------
  * ``WorkbenchRefused`` -- the only refusal the browser may see, with a code;
  * ``resolve_principal`` / ``require_permission`` -- the allow-list that stops the
    browser from naming its own role;
  * ``open_store`` / ``open_store_readonly`` -- the store handles plus migration;
  * asset lookup and retrofit updates, inventory risk, work-order impact and
    engineering-change comparison (read projections over the business layer);
  * the audit trail: ``read_request``, ``trace_chain``, ``case_state``,
    ``work_order_chain``, ``product_overview``, ``workflow_overview``.

Design rule (unchanged from the original adapter): this file contains NO new
business rules. Every decision still belongs to partresolver.policy / request /
approval / dispatch / runtime.graph.

Shared leaf helpers
-------------------
``_position_options``, ``_position_options_for_text`` and ``_product_version`` live
here rather than in the retrieval layer because the audit views above need them and
the dependency direction must stay strictly one-way:

    adapter_audit_assets  <-  adapter_retrieval  <-  adapter_requests  <-  adapters

Module layout
-------------
This mirrors ``backend/workbench/adapters.py`` in shape (imports, helpers, then the
public wrappers) so a reader who knows one file can find their way in any of them.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from partresolver import approval as approval_mod
from partresolver import asset_context, case, evidence, inventory_risk, policy, retrieve
from partresolver import dispatch as dispatch_mod
from partresolver import engineering_change, request as request_mod, work_order_impact
from partresolver import sources
from runtime import model_routing


class WorkbenchRefused(RuntimeError):
    """A refusal the browser is allowed to see, with a machine-readable code.

    ``status`` lets a transport-level refusal (413 for an oversized body, for
    one) name its HTTP status instead of being folded into the generic 400 that
    every other refusal uses. It is not part of ``detail``, so it can never leak
    into the response body as a stray field.
    """

    def __init__(self, code, message, status=None, **detail):
        super().__init__(message)
        self.code = code
        self.status = status
        self.detail = detail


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
    # PRD-01: the identity of a BOM row is (assembly, position, part_no,
    # occurrence_id) -- NOT the position alone. The manual reuses "A022.1" in
    # several assemblies, so a set keyed on the position merged two distinct
    # physical rows into one option and silently hid the other. The browser could
    # then neither see nor confirm the dropped row.
    seen = set()
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            assembly, position = item[0], item[1]
            part_no = item[2] if len(item) > 2 else None
            occurrence_id = item[3] if len(item) > 3 else None
        elif isinstance(item, dict):
            assembly = item.get("assembly_number")
            position = item.get("bom_position") or item.get("bom_pos")
            part_no = item.get("part_number") or item.get("part_no")
            occurrence_id = item.get("occurrence_id")
        else:
            continue
        position = str(position or "")
        if not position:
            continue
        identity = retrieve.row_identity({
            "assembly_number": assembly, "bom_position": position,
            "part_number": part_no, "occurrence_id": occurrence_id,
        })
        if identity in seen:
            continue
        seen.add(identity)
        out.append({"bom_position": position,
                    "assembly_number": str(assembly or ""),
                    "part_number": str(part_no or ""),
                    "occurrence_id": str(occurrence_id or "")})
    return out[:12]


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


def _product_version(version):
    try:
        return evidence.resolve_version(version)
    except ValueError as exc:
        raise WorkbenchRefused("unknown_version", "请选择已登记的资料版次") from exc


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
