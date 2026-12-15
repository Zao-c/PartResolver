"""Public audit with generated original PDFs and no retained corpus."""
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing

import fitz
import pytest

from partresolver import config, sources, synthetic_catalogue
from workbench import audit_api
from workbench.adapters import WorkbenchRefused


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    root = synthetic_catalogue.build(tmp_path / "bundle")
    monkeypatch.setattr(config, "SYNTHETIC_AUDIT_DIR", root)
    monkeypatch.setattr(config, "SYNTHETIC_AUDIT_DB", root / "catalogue.sqlite")
    monkeypatch.setenv("PR_AUDIT_CATALOGUE", "synthetic")
    entries = []
    for item in sources.load_registry()["entries"]:
        if item["source_id"].startswith("SYN:INDUSTRIAL:"):
            entries.append({**item, "path": str(root / item["path"].split("/")[-1])})
    monkeypatch.setattr(sources.ActiveRegistry, "_override", {"entries": entries})
    return root


def test_generated_bundle_real_audit_matches_injected_truth(bundle):
    truth = json.loads((bundle / "truth.json").read_text())
    store = bundle / "unused-business.sqlite"
    scopes = audit_api.handle_audit_scopes(store)["result"]
    assert scopes["synthetic"] is True
    assert len(scopes["scopes"]) == 3
    total = 0
    findings = 0
    for sample in truth["samples"]:
        scope = {key: sample[key] for key in ("document_id", "document_version_id", "configuration_id")}
        report = audit_api.handle_excel_bom_audit(store, {"demo": True, "scope": scope})["result"]
        expected = Counter((x["sheet"], x["row"], x["code"]) for x in sample["findings"])
        actual = Counter((x["excel"]["sheet"], x["excel"]["row"], x["code"]) for x in report["issues"])
        assert actual == expected
        assert report["coverage"]["status"] == "COMPLETE"
        assert report["scope"]["synthetic"] is True
        assert report["scope"]["source_id"] == synthetic_catalogue.SOURCE_ID
        assert report["summary"]["total_rows"] == sample["rows"]
        total += sample["rows"]
        findings += sum(actual.values())
        assert report["summary"]["issue_count"] == sum(expected.values())
        pdf_pages = {}
        for issue in report["issues"]:
            cited = issue["pdf"]
            if issue["code"] == "PART_NOT_FOUND":
                assert issue["trace_status"] == "no_counterpart"
                assert not (cited or {}).get("pdf_page")
                continue
            assert issue["trace_status"] == "complete"
            assert cited["document_id"] == scope["document_id"]
            assert cited["document_version_id"] == scope["document_version_id"]
            assert cited["configuration_id"] == scope["configuration_id"]
            version = cited["document_version_id"]
            if version not in pdf_pages:
                content = audit_api.handle_demo_pdf(store, version)
                with fitz.open(stream=content, filetype="pdf") as pdf:
                    pdf_pages[version] = (hashlib.sha256(content).hexdigest(),
                                          [page.get_text() for page in pdf])
            digest, pages = pdf_pages[version]
            assert cited["pdf_sha256"] == digest
            assert 1 <= cited["pdf_page"] <= len(pages)
            assert cited["text_excerpt"] and cited["text_excerpt"] in pages[cited["pdf_page"] - 1]
            with closing(sqlite3.connect(bundle / "catalogue.sqlite")) as conn:
                row = conn.execute(
                    "SELECT e.evidence_id, o.pdf_page, e.pdf_sha256 FROM bom_evidence_v e"
                    " JOIN bom_occurrence_v o USING (occurrence_id, document_version_id)"
                    " WHERE e.occurrence_id=? AND e.document_version_id=?",
                    (cited["occurrence_id"], version)).fetchone()
            assert row == (cited["evidence_id"], cited["pdf_page"], digest)
        uploaded = audit_api.handle_excel_bom_audit(
            store, {"scope": scope, "filename": sample["workbook"]}, upload_bytes=(bundle / sample["workbook"]).read_bytes())["result"]
        assert uploaded["issues"] == report["issues"]
        assert uploaded["workbook"]["name"] == sample["workbook"]
    assert (total, findings) == (1000, 100)
    assert not store.exists()
    with closing(sqlite3.connect(bundle / "catalogue.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bom_occurrence_v").fetchone()[0] == 1000
        assert conn.execute("SELECT SUM(page_count) FROM source_document_version").fetchone()[0] == 30
    assert len(json.loads((bundle / "inventory.json").read_text())["items"]) == 500
    assert len(json.loads((bundle / "work_orders.json").read_text())["items"]) == 50


def test_generated_bundle_refuses_override_and_modified_pdf(bundle):
    with pytest.raises(WorkbenchRefused) as caught:
        audit_api.handle_excel_bom_audit(bundle / "store.sqlite", {"db_path": "other.sqlite"}, b"x")
    assert caught.value.code == "catalogue_managed"
    path = bundle / "SYN-PUMP-B.pdf"
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(WorkbenchRefused) as caught:
        audit_api.handle_demo_pdf(bundle / "store.sqlite", "SYN-PUMP-B")
    assert caught.value.code == "source_changed"
    with pytest.raises(FileExistsError):
        synthetic_catalogue.build(bundle)
