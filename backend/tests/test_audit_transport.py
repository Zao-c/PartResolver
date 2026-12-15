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


def test_browser_cannot_override_server_audit_policy():
    with pytest.raises(WorkbenchRefused) as caught:
        audit_api._policy_from_body({"policy": {"qty_tolerance_factor": 999}})
    assert caught.value.code == "policy_managed"
    assert audit_api._policy_from_body({}) is None


def test_workbook_archive_expansion_budget(tmp_path, monkeypatch):
    from zipfile import ZipFile, ZIP_DEFLATED

    from partresolver import audit_workbook_input as workbook_input

    path = tmp_path / "oversized.xlsx"
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", "x" * 1024)
    monkeypatch.setattr(workbook_input, "MAX_EXPANDED_BYTES", 100)
    with pytest.raises(workbook_input.AuditInputError) as caught:
        workbook_input.inspect_workbook(path)
    assert caught.value.code == "workbook_resource_limit"


def test_multipart_scope_roundtrip():
    boundary = "audit-boundary"
    raw = (
        '--audit-boundary\r\nContent-Disposition: form-data; name="file"; filename="parts.xlsx"\r\n'
        'Content-Type: application/octet-stream\r\n\r\nfixture\r\n'
        '--audit-boundary\r\nContent-Disposition: form-data; name="scope"\r\n\r\n'
        '{"document_id":"catalogue","document_version_id":"version-2","configuration_id":"base"}\r\n'
        '--audit-boundary--\r\n'
    ).encode()
    filename, data, scope = audit_api.parse_multipart_workbook(
        raw, "multipart/form-data; boundary=" + boundary, include_scope=True)
    assert filename == "parts.xlsx"
    assert data == b"fixture"
    assert scope == {"document_id": "catalogue", "document_version_id": "version-2", "configuration_id": "base"}


def test_scope_discovery_unavailable_without_catalogue(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_api.config, "W3_VERSIONS_DB", tmp_path / "missing.sqlite")
    with pytest.raises(WorkbenchRefused) as caught:
        audit_api.handle_audit_scopes(tmp_path / "store.sqlite")
    assert caught.value.code == "catalogue_unavailable"
    assert caught.value.status == 503
