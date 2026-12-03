"""Read-only audit views for the product browser and its case export."""
from contextlib import closing
from pathlib import Path

from partresolver import request
from . import adapters

PAGE_SIZE = 20
CASE_FIELDS = ("case_id", "status", "case_revision", "updated_at")
EVENT_FIELDS = ("event_id", "request_id", "revision", "actor_principal", "event_kind", "created_at")
LINE_FIELDS = ("line_id", "part_number", "assembly_number", "bom_position", "pdf_page", "document_version_id",
               "evidence_id", "request_quantity", "unit")


def _fields(record, keys):
    return {key: record.get(key) for key in keys}


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def catalogue(store_path, principal, reference=None, page=None):
    adapters.require_permission(principal, "case:read")
    try:
        page = int(page or "1")
    except ValueError:
        page = 0
    reference = (reference or "").strip()
    if not 1 <= page <= 100000 or len(reference) > 80:
        raise adapters.WorkbenchRefused("invalid_audit_filter", "请输入有效的业务编号和页码")
    result = {"items": [], "total": 0, "page": page, "page_size": PAGE_SIZE}
    if not Path(store_path).is_file():
        return result
    with closing(adapters.open_store_readonly(store_path)) as conn:
        conn.execute("BEGIN")
        tables = _tables(conn)
        if "maintenance_case" not in tables:
            return result
        conditions, params = [], []
        if reference:
            conditions.append("case_id=?")
            params.append(reference)
            if "part_request" in tables:
                conditions.append("case_id IN (SELECT case_id FROM part_request WHERE request_id=?)")
                params.append(reference)
            if "work_order" in tables:
                conditions.append("case_id IN (SELECT case_id FROM work_order WHERE work_order_id=?)")
                params.append(reference)
        where = " WHERE " + " OR ".join(conditions) if conditions else ""
        result["total"] = conn.execute("SELECT COUNT(*) FROM maintenance_case" + where, params).fetchone()[0]
        result["items"] = [dict(row) for row in conn.execute(
            "SELECT case_id,status,case_revision,updated_at FROM maintenance_case" + where
            + " ORDER BY updated_at DESC,case_id LIMIT ? OFFSET ?", [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE])]
    return result


def detail(store_path, principal, case_id):
    adapters.require_permission(principal, "case:read")
    if not Path(store_path).is_file():
        return {"found": False}
    with closing(adapters.open_store_readonly(store_path)) as conn:
        conn.execute("BEGIN")
        tables = _tables(conn)
        if "maintenance_case" not in tables:
            return {"found": False}
        trace = request.trace_chain(conn, case_id)
        if not trace["found"]:
            return {"found": False}
        orders = {}
        if {"work_order", "dispatch_receipt"} <= tables:
            orders = {row["request_id"]: dict(row) for row in conn.execute(
                "SELECT w.request_id, w.work_order_id, r.receipt_id, r.received_at, w.synthetic"
                " FROM work_order w JOIN dispatch_receipt r"
                " ON r.request_id=w.request_id AND r.work_order_id=w.work_order_id"
                " WHERE w.case_id=?", (case_id,))}
        return {
            "found": True,
            "case": _fields(trace["case"], CASE_FIELDS),
            "observations": [
                dict(_fields(item, ("revision", "status", "reported_by", "check", "reasons")),
                     tool_calls=[_fields(call, ("tool", "ok")) for call in item["tool_calls"]])
                for item in trace["observations"]
            ],
            "events": [dict(row) for row in conn.execute(
                "SELECT " + ",".join(EVENT_FIELDS) + " FROM audit_event WHERE case_id=?"
                " ORDER BY created_at,rowid", (case_id,))] if "audit_event" in tables else [],
            "requests": [
                dict(_fields(item["request"], ("request_id", "status")),
                     lines=[_fields(line, LINE_FIELDS) for line in item["lines"]],
                     delivery=orders.get(item["request"]["request_id"]))
                for item in trace["requests"]
            ],
        }
