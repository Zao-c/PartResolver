from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from workbench import adapters, server


@pytest.mark.authorized_data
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


@pytest.mark.authorized_data
def test_empty_overview_stays_readonly(tmp_path):
    store = tmp_path / "unopened.sqlite"
    overview = adapters.product_overview(store, "issue-B", "eng:demo")
    assert overview["pending_count"] == 0 and overview["tasks"] == []
    assert {doc["issue"] for doc in overview["documents"]} == {"2003", "issue-B"}
    assert not store.exists()


def test_drawing_occurrence_read_exposes_internal_error(monkeypatch):
    from workbench import adapter_retrieval

    monkeypatch.setattr(adapter_retrieval, "evidence_version_pdf", lambda version: "unused.pdf")
    monkeypatch.setattr(adapter_retrieval.evidence, "locate_drawing_page",
                        lambda *args, **kwargs: {"assembly_number": "A"})

    def broken(*args, **kwargs):
        raise TypeError("BOM record implementation defect")

    monkeypatch.setattr(adapter_retrieval.bom, "record_by_occurrence", broken)
    with pytest.raises(TypeError, match="BOM record implementation defect"):
        adapters.drawing_page("A", occurrence_id="OCCV:test")


def test_preview_distinguishes_missing_source_from_internal_error(monkeypatch):
    from workbench import adapter_retrieval

    def missing(**kwargs):
        raise FileNotFoundError("private/local/path")

    monkeypatch.setattr(adapter_retrieval.leader_preview_mod, "preview", missing)
    result = adapters.leader_preview("OCCV:test", require_demo_permission=False)
    assert result["status"] == "refused"
    assert result["reason"] == "preview_error: FileNotFoundError"

    def broken(**kwargs):
        raise TypeError("preview implementation defect")

    monkeypatch.setattr(adapter_retrieval.leader_preview_mod, "preview", broken)
    with pytest.raises(TypeError, match="preview implementation defect"):
        adapters.leader_preview("OCCV:test", require_demo_permission=False)


def test_case_position_options_preserve_expected_data_failure_boundary(monkeypatch):
    from workbench import adapter_audit_assets

    def unavailable(*args):
        raise FileNotFoundError("catalogue missing")

    monkeypatch.setattr(adapter_audit_assets.retrieve, "search", unavailable)
    assert adapter_audit_assets._position_options_for_text("service label") == []

    def broken(*args):
        raise TypeError("retrieval implementation defect")

    monkeypatch.setattr(adapter_audit_assets.retrieve, "search", broken)
    with pytest.raises(TypeError, match="retrieval implementation defect"):
        adapter_audit_assets._position_options_for_text("service label")
