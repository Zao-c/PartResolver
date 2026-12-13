"""Controlled questions over the authorised synthetic inventory snapshot."""

import re
import sqlite3
from contextlib import closing

from . import inventory

EXAMPLES = (
    "哪些备件库存低于 5 件？",
    "SYN-WH-A 仓库哪些备件库存低于 5 件？",
    "90430-0335 申请 3 件库存够吗？",
)

_LOW_STOCK = re.compile(
    r"(?:(?P<warehouse>SYN-WH-[A-Z0-9]+)\s*仓库\s*)?"
    r"哪些备件库存\s*(?:低于|少于)\s*(?P<quantity>[0-9]{1,6})\s*件",
    re.IGNORECASE,
)
_PART_STOCK = re.compile(
    r"(?P<part_number>[0-9]{3,7}-[0-9]{4})\s*申请\s*"
    r"(?P<quantity>[0-9]{1,6})\s*件\s*库存够吗",
)

_STOCK_SQL = """
    SELECT part_number, description, warehouse, unit, on_hand,
           CASE WHEN typeof(on_hand) NOT IN ('integer', 'real') OR on_hand < 0
                THEN 'unknown_stock'
                WHEN on_hand < :quantity THEN 'insufficient'
                ELSE 'available' END AS status,
           CASE WHEN typeof(on_hand) IN ('integer', 'real') AND on_hand >= 0
                THEN MAX(:quantity - on_hand, 0) END AS shortage
    FROM inventory_snapshot
    WHERE (:warehouse IS NULL OR warehouse = :warehouse)
      AND (:part_number IS NULL OR part_number = :part_number)
    ORDER BY status = 'unknown_stock', on_hand, part_number, warehouse
"""


def parse(question):
    text = (question or "").strip().rstrip("？?").rstrip()
    query = _LOW_STOCK.fullmatch(text) or _PART_STOCK.fullmatch(text)
    if not query or int(query["quantity"]) <= 0:
        return None

    params = {key: None for key in ("warehouse", "part_number")}
    params.update(query.groupdict())
    params["quantity"] = int(params["quantity"])
    if params["warehouse"]:
        params["warehouse"] = params["warehouse"].upper()

    return params


def answer(question):
    return answer_plan(parse(question))


def answer_plan(params):
    if params is None:
        return {"status": "clarify", "examples": list(EXAMPLES)}
    snapshot = inventory.load()
    columns = ("part_number", "description", "warehouse", "unit", "on_hand")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE inventory_snapshot "
                     "(part_number, description, warehouse, unit, on_hand)")
        conn.executemany("INSERT INTO inventory_snapshot VALUES (?, ?, ?, ?, ?)",
                         (tuple(item.get(key) for key in columns) for item in snapshot["items"]))
        conn.execute("PRAGMA query_only = ON")
        rows = [dict(row) for row in conn.execute(_STOCK_SQL, params)]

    status = "answered"
    if not rows:
        status = "unknown_part" if params["part_number"] else "no_scope_data"
    risks = [row for row in rows if row["status"] == "insufficient"]
    unknown = [row for row in rows if row["status"] == "unknown_stock"]
    return {
        "status": status,
        "scope": params,
        "metric": "现有量低于需求量的明细，每行按料号和仓库判断",
        "snapshot": {"id": snapshot["snapshot_id"], "as_of": snapshot.get("as_of"),
                     "synthetic": True, "source": "fixtures/mock_inventory.json"},
        "checked": len(rows),
        "risk_count": len(risks),
        "unknown_count": len(unknown),
        "rows": rows if params["part_number"] else risks + unknown,
    }
