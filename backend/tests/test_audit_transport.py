"""Public transport tests; no retained industrial documents are required."""
import pytest

from workbench import audit_api
from workbench.adapters import WorkbenchRefused


def test_missing_catalogue_is_explicit_and_redacted(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_api.config, "W3_VERSIONS_DB", tmp_path / "private-catalogue.sqlite")
    with pytest.raises(WorkbenchRefused) as caught:
        audit_api.handle_excel_bom_audit(tmp_path / "business.sqlite", {}, upload_bytes=b"fixture")
    assert caught.value.code == "catalogue_unavailable"
    assert caught.value.status == 503
    assert str(tmp_path) not in str(caught.value)


def test_audit_scope_identifies_effective_catalogue_without_paths(tmp_path):
    assert audit_api._audit_scope(None) == {"catalogue": "w3_versions", "readonly": True}
    assert audit_api._audit_scope(tmp_path / "private.sqlite") == {
        "catalogue": "registered_override", "readonly": True,
    }
