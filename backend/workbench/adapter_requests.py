# -*- coding: utf-8 -*-
"""Draft, approve and deliver maintenance requests through the workbench."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from partresolver import clarification_state, evidence, policy, retrieve
from partresolver import approval as approval_mod
from partresolver import asset_context, bom, case
from partresolver import dispatch as dispatch_mod
from partresolver import request as request_mod
from runtime import graph as rgraph

from .adapter_audit_assets import (  # noqa: F401  (WorkbenchRefused is re-exported)
    WorkbenchRefused,
    _require_case_reader,
    open_store,
    open_store_readonly,
    require_permission,
)
from .adapter_retrieval import _search_deterministic


def _resolve_run_version(*, version, document_version_id, inherited_version=None):
    """Resolve the requested edition once, before checking a citation."""
    candidate = version or inherited_version
    try:
        version_id = evidence.resolve_version(candidate)
        stated = evidence.resolve_version(document_version_id) if document_version_id else version_id
    except ValueError as exc:
        raise WorkbenchRefused("unknown_document_version", str(exc), version=candidate) from exc
    if str(stated) != str(version_id):
        raise WorkbenchRefused(
            "citation_version_conflict",
            "提交的证据版次与本次办理的版次不一致，拒绝出单",
            run_version=version_id, citation_version=stated, occurrence_id=None)
    return candidate or version_id, version_id


def _assert_citation_belongs(store_path, case_id, revision, *, version,
                            occurrence_id, evidence_id, document_version_id,
                            position=None, run_version=None):
    """Resolve all supplied citation fields to one row in the requested edition."""
    if not (occurrence_id or evidence_id or document_version_id):
        return None
    claimed = evidence.resolve_version(run_version if run_version is not None else version)
    if occurrence_id:
        record = bom.record_by_occurrence(occurrence_id, claimed)
    elif evidence_id:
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

    # The request service checks revision membership inside the draft transaction.
    return record


def run_request(store_path, *, text, thread, principal_id, confirmed_by=None,
                configuration=None, version=None, position=None, quantity=None,
                operation_id=None, budget=8, occurrence_id=None,
                evidence_id=None, document_version_id=None, asset_id=None,
                routed_intent=None, supersedes_request_id=None):
    """One maintenance case -> (maybe) an evidence-backed draft.

    This is the SAME graph invoke() the accepted CLI uses (cli.cmd_request).
    Nothing about authorisation, position provenance or draft creation is
    re-implemented here.
    """
    require_permission(principal_id, "case:observe")
    # Refuse invalid quantities before recording a case revision.
    if quantity is not None:
        try:
            quantity = request_mod.validate_quantity(quantity, None)
        except request_mod.DraftRefused as exc:
            raise WorkbenchRefused(exc.code, str(exc), **exc.detail) from exc
    if confirmed_by is not None:
        require_permission(confirmed_by, "check:approve")
        # Confirmation requires a selected evidence row or an application intent.
        if not (occurrence_id or evidence_id or clarification_state.application_requested(text)):
            raise WorkbenchRefused(
                "confirmation_requires_bound_evidence",
                "工程确认必须先绑定所选 BOM 行与证据身份，拒绝出单",
                position=position, thread=thread)

    # Prediction and execution share the inherited case context.
    context = case.thread_context(store_path, thread) or {}
    inherited = False
    if not text:
        text = context.get("text", "")
        inherited = bool(text)

    clarification_version_supplied = bool(version or document_version_id)
    if not (clarification_version_supplied or confirmed_by or occurrence_id or evidence_id or inherited):
        version = retrieve.version_from_text(text)
    version, run_version_id = _resolve_run_version(
        version=version, document_version_id=document_version_id,
        inherited_version=context.get("version"))

    configuration = configuration or context.get("configuration")
    stored_asset = context.get("asset_id")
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

    if citation is not None:
        resolved_row = citation
        position = resolved_row["bom_position"]
        # Check the selected row before the graph records a confirmation.
        verdict, value = _predict_confirmed_occurrence(
            text, version, configuration, position, principal_id, inherited,
            asset_id=asset_id, store_path=store_path,
            assembly=resolved_row.get("assembly_number"))
        if verdict != "ok":
            if value == "asset_option_mismatch":
                raise WorkbenchRefused(
                    "asset_option_mismatch",
                    "提交的料号与资产当前有效装机选件不一致，拒绝出单",
                    position=position,
                    submitted_occurrence=resolved_row["occurrence_id"])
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
        "occurrence_id": citation["occurrence_id"] if citation else occurrence_id,
        "expected_citation": {key: citation[key] for key in
                              ("occurrence_id", "evidence_id", "document_version_id")} if citation else None,
        "supersedes_request_id": supersedes_request_id,
    }
    out = rgraph.build_graph(None, str(store_path)).invoke(payload)

    for reason in out.get("reasons") or []:
        if reason.get("code") in ("server_citation_diverged", "server_version_diverged"):
            raise WorkbenchRefused(reason["code"], "实际申请证据与提交的证据不一致",
                                   **reason.get("detail", {}))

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


def _predict_confirmed_occurrence(text, version, configuration, position, principal_id,
                                  inherited=False, asset_id=None, store_path=None,
                                  assembly=None):
    """Predict the candidate without model calls or case writes."""
    query_text, positions = retrieve.confirmation_query(text, position, inherited)
    if len(positions) > 1:
        return "unpredictable", "multiple_positions_requested"
    try:
        result = _search_deterministic(query_text, configuration, version,
                                       asset_id=asset_id, store_path=store_path,
                                       assembly=assembly, position=position)
    except WorkbenchRefused:
        return "unpredictable", "retrieval_refused"
    candidates = result.get("candidates") or []
    if not candidates:
        if result.get("verdict_reason") == "asset_option_mismatch":
            return "unpredictable", "asset_option_mismatch"
        return "unpredictable", "no_candidates"
    if position is not None:
        match = retrieve.candidates_at_position(candidates, position)
        if assembly and len(match) > 1:
            by_asm = [c for c in match
                      if str(c.get("assembly_number") or "").strip().upper() == str(assembly).strip().upper()]
            if by_asm:
                match = by_asm
        if len(match) != 1:
            return "unpredictable", "position_not_unique(%d)" % len(match)
        return "ok", match[0].get("occurrence_id")
    if len(candidates) != 1:
        return "unpredictable", "several_candidates"
    return "ok", candidates[0].get("occurrence_id")


REQUEST_ACTIONS = {
    "approve": "check:approve",
    "submit": "request:submit",
    "withdraw": "request:submit",
    "reject": "check:approve",
}


def _require_action_authority(principal, action):
    """Withdrawal is the requester's own act; rejection is the engineer's.

    Requiring request:submit for a withdrawal would lock out the very principal
    who owns the draft (a technician never holds the submission authority), so
    the requester's own visibility scope is enough -- ownership itself is then
    enforced by the own=True read below.
    """
    if action == "withdraw":
        try:
            require_permission(principal, "request:submit")
            return
        except WorkbenchRefused:
            require_permission(principal, "case:observe")
            return
    require_permission(principal, REQUEST_ACTIONS[action])


def product_request_action(store_path, request_id, principal, action,
                           operation_id=None, reason=None):
    if action not in REQUEST_ACTIONS:
        raise WorkbenchRefused("invalid_request_action", "请选择有效的申请操作",
                               action=action)
    _require_action_authority(principal, action)
    # Both approval and rejection are reviewer decisions (SEC-02 / PRD-04): under
    # PR_REQUIRE_SOD=1, a second engineer must be able to read and decide the
    # applicant's draft, while approval.approve() / request.reject_request() still
    # enforce self_approval_forbidden against the applicant.
    is_decision = action in ("approve", "reject")
    data = product_request(store_path, request_id, principal,
                           own=(not is_decision),
                           reviewer=is_decision)
    version = data["lines"][0]["document_version_id"] if data["lines"] else None
    if action == "approve":
        if not data["delivery"]:
            approve(store_path, request_id, principal, version)
    elif action in ("withdraw", "reject"):
        # A terminal move is refused BEFORE it is attempted if the request has
        # already shipped: the delivery is the point of no return.
        _close_product_request(store_path, request_id, principal, action, reason)
    elif not data["delivery"]:
        result = submit(store_path, request_id, principal, version, operation_id)
        if not result["submitted"]:
            reason_code = (result.get("gate") or result.get("result") or {}).get("code") or result.get("code")
            messages = {"not_approved": "需求申请须先审批", "version_changed_since_approval": "资料版次已变化，请重新核对",
                        "payload_mismatch": "需求证据或数量已变化，请重新核对"}
            raise WorkbenchRefused(reason_code or "delivery_pending",
                                   messages.get(reason_code, "提报尚未完成，请刷新查询回执后重试"))
    # The readback uses the SAME scope as the action, otherwise a decision can be
    # written and then reported as "not authorised" when the response is built.
    return product_request(store_path, request_id, principal,
                           own=(not is_decision),
                           reviewer=is_decision)


def _close_product_request(store_path, request_id, principal, action, reason):
    """Dispatch a terminal transition to the request service, mapping refusals."""
    with closing(open_store(store_path)) as conn:
        try:
            if action == "withdraw":
                return request_mod.withdraw_request(conn, request_id, principal, reason)
            return request_mod.reject_request(conn, request_id, principal, reason)
        except request_mod.DraftRefused as exc:
            messages = {
                "withdraw_reason_required": "撤回申请必须填写原因",
                "reject_reason_required": "驳回申请必须填写原因",
                "request_already_terminal": "该申请已结束，不能重复处理",
                "request_already_delivered": "已投递的申请不能撤回或驳回",
                "withdraw_not_allowed": "仅未投递的草稿或待审批申请可撤回",
                "reject_not_allowed": "仅未投递的草稿或待审批申请可驳回",
            }
            raise WorkbenchRefused(exc.code,
                                   messages.get(exc.code, str(exc)),
                                   **exc.detail) from exc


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
    # The terminal states are FILTERABLE (so the UI can show "what was closed
    # and why") but they are not part of the pending pipeline above.
    allowed_statuses = (None, "DRAFT", "APPROVED", "DELIVERED", "BLOCKED",
                        request_mod.WITHDRAWN, request_mod.REJECTED)
    if not 1 <= page <= 100000 or status not in allowed_statuses:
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


def product_request(store_path, request_id, principal, *, own=False, reviewer=False):
    # A reviewer (an engineer deciding on someone else's request) is not the
    # requester, so "own" cannot describe them. They hold check:approve, which
    # is the authority the decision itself needs.
    audit_reader = _product_request_scope(principal) and not own
    if reviewer and "check:approve" in policy.resolve_principal(principal)["permissions"]:
        audit_reader = True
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
