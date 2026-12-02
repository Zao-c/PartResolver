import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from workbench import adapters, server  # noqa: E402


def test_product_catalogue_and_configured_bom():
    catalog = adapters.product_catalogue("issue-B", "630451-0200", "eng:demo")
    assert any(row["assembly_number"] == "1349775-0101" for row in catalog["assemblies"])
    result = adapters.product_bom("1349775-0101", "issue-B", "630451-0200", "eng:demo")
    row = next(row for row in result["lines"] if row["part_number"] == "495765-0000")
    assert row["bom_position"] == "100" and row["pdf_page"] == 481
    assert all(row["configuration_id"] == "630451-0200" for row in result["lines"])


def test_product_confirmation_refuses_before_graph(tmp_path, monkeypatch):
    reader = Mock()
    monkeypatch.setattr(adapters, "run_request", reader)
    store = tmp_path / "unopened.sqlite"
    handler = SimpleNamespace(server=SimpleNamespace(state=SimpleNamespace(store_path=store)), _send=Mock())
    server.Handler._api_post(handler, "/api/product/case",
                             {"principal_id": "tech:demo", "confirmed_by": "eng:demo"})
    status, body = handler._send.call_args.args
    assert status == 403 and body["code"] == "not_authorised"
    reader.assert_not_called()
    assert not store.exists()


def test_empty_overview_stays_readonly(tmp_path):
    store = tmp_path / "unopened.sqlite"
    overview = adapters.product_overview(store, "issue-B", "eng:demo")
    assert overview["pending_count"] == 0 and overview["tasks"] == []
    assert {doc["issue"] for doc in overview["documents"]} == {"2003", "issue-B"}
    assert not store.exists()
