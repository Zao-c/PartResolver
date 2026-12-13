# -*- coding: utf-8 -*-
"""Mock inventory: a snapshot with an explicit synthetic marker.

R04 must answer "can this part be requested" without pretending to read a real
warehouse. Every value returned here is simulated and says so.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config, sources


class InventoryNotAuthorised(PermissionError):
    pass


def load(path=None) -> dict:
    p = Path(path) if path else config.FIXTURES / "mock_inventory.json"
    sources.require_path(p, "read_local", "mock_inventory")
    data = json.loads(p.read_text(encoding="utf-8"))
    # Never trust the file to remember it is synthetic.
    data["_synthetic"] = True
    return data


def snapshot_id(path=None) -> str:
    return load(path)["snapshot_id"]


def check(part_number, quantity, path=None) -> dict:
    """Return an explicit availability verdict for ONE part and quantity.

    A missing part is "unknown", not "zero": an absence in a synthetic snapshot
    says nothing about the real warehouse.
    """
    data = load(path)
    part = str(part_number or "").strip().upper()
    try:
        want = float(quantity)
    except (TypeError, ValueError):
        return {"part_number": part, "status": "invalid_quantity",
                "quantity": quantity, "synthetic": True}

    row = next((i for i in data["items"]
                if str(i["part_number"]).upper() == part), None)
    if row is None:
        return {"part_number": part, "status": "unknown_part",
                "requested": want, "snapshot_id": data["snapshot_id"],
                "synthetic": True,
                "note": "this part is not in the simulated snapshot; that says "
                        "nothing about real stock"}

    on_hand = row.get("on_hand")
    enough = isinstance(on_hand, (int, float)) and on_hand >= want
    return {
        "part_number": part,
        "description": row.get("description"),
        "status": "available" if enough else "insufficient",
        "requested": want,
        "on_hand": on_hand,
        "unit": row.get("unit"),
        "warehouse": row.get("warehouse"),
        "snapshot_id": data["snapshot_id"],
        "synthetic": True,
    }


def effective_available(conn, part_number, path=None) -> dict:
    """The snapshot MINUS what live reservations already promised.

    check() answers "is there stock on paper"; this answers "is there stock
    left". The two differ exactly when a second request arrives before the
    first is delivered, which is the case that used to oversell.

    Read-only and additive: the existing snapshot interface is untouched.
    """
    from . import reservation

    verdict = check(part_number, 0, path)
    if verdict.get("status") != "available":
        # unknown_part / invalid_quantity: no snapshot number to net against.
        return {**verdict, "reserved": None, "effective_available": None}
    on_hand = verdict.get("on_hand")
    reserved = reservation.reserved_total(conn, part_number)
    return {
        **verdict,
        "on_hand": on_hand,
        "reserved": reserved,
        "effective_available": (float(on_hand) - reserved
                                if isinstance(on_hand, (int, float)) else None),
    }


def summary(path=None) -> dict:
    data = load(path)
    return {"snapshot_id": data["snapshot_id"], "as_of": data.get("as_of"),
            "items": len(data["items"]), "synthetic": True}
