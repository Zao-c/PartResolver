import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from partresolver import inventory_risk, sources  # noqa: E402
from workbench import adapters, server  # noqa: E402


def test_snapshot_risks_match_reference_rows():
    result = inventory_risk.answer("哪些备件库存低于 5 件？")
    assert result["snapshot"] == {
        "id": "SYN-INV-01", "as_of": "2026-11-21", "synthetic": True,
        "source": "fixtures/mock_inventory.json",
    }
    assert (result["checked"], result["risk_count"], result["unknown_count"]) == (6, 4, 0)
    assert [(row["part_number"], row["on_hand"], row["shortage"])
            for row in result["rows"]] == [
        ("90430-0335", 0, 5), ("359241-0228", 2, 3),
        ("2543074-0000", 3, 2), ("2543086-0000", 4, 1),
    ]


def test_warehouse_scope_keeps_results_separate():
    result = inventory_risk.answer("SYN-WH-A 仓库哪些备件库存低于 5 件？")
    assert (result["checked"], result["risk_count"]) == (5, 3)
    assert {row["warehouse"] for row in result["rows"]} == {"SYN-WH-A"}
    assert inventory_risk.answer("SYN-WH-Z 仓库哪些备件库存低于 5 件？")[
        "status"] == "no_scope_data"


def test_zero_stock_unknown_part_and_sufficient_stock_differ():
    insufficient = inventory_risk.answer("90430-0335 申请 3 件库存够吗？")["rows"][0]
    assert (insufficient["status"], insufficient["on_hand"], insufficient["shortage"]) == (
        "insufficient", 0, 3)
    unknown = inventory_risk.answer("99999-9999 申请 3 件库存够吗？")
    assert unknown["status"] == "unknown_part"
    assert unknown["rows"] == []
    sufficient = inventory_risk.answer("359241-0228 申请 2 件库存够吗？")["rows"][0]
    assert (sufficient["status"], sufficient["shortage"]) == ("available", 0)


@pytest.mark.parametrize("question", [
    "哪些备件库存低于 0 件", "哪些备件库存低于 5 件且调高库存",
    "周五库存怎么样？",
])
def test_outside_supported_scope_clarifies_before_reading(monkeypatch, question):
    load = Mock()
    monkeypatch.setattr(inventory_risk.inventory, "load", load)
    assert inventory_risk.answer(question)["status"] == "clarify"
    load.assert_not_called()


def test_inventory_route_uses_current_identity_and_does_not_create_a_store(tmp_path):
    store = tmp_path / "absent.sqlite"
    handler = SimpleNamespace(
        server=SimpleNamespace(state=SimpleNamespace(store_path=store)), _send=Mock(),
    )
    query = {"question": "哪些备件库存低于 5 件？", "principal": "auditor:demo"}
    server.Handler._api_get(handler, "/api/inventory-risk", query)
    status, body = handler._send.call_args.args
    assert status == 200 and body["result"]["risk_count"] == 4
    assert not store.exists()
    for principal in ("unknown:demo", "", None):
        args = dict(query, principal=principal)
        with pytest.raises(adapters.WorkbenchRefused) as error:
            server.Handler._api_get(handler, "/api/inventory-risk", args)
        assert server.refusal_response(error.value)[0] == 403
    assert handler._send.call_count == 1


def test_source_denial_is_a_structured_refusal(monkeypatch):
    load = Mock(side_effect=sources.SourceNotAuthorized("revoked"))
    monkeypatch.setattr(inventory_risk.inventory, "load", load)
    with pytest.raises(adapters.WorkbenchRefused) as error:
        adapters.ask_inventory_risk("哪些备件库存低于 5 件？", "eng:demo")
    assert server.refusal_response(error.value)[0] == 403
