import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from demo.document_fixture import sample_bytes  # noqa: E402
from partresolver import document_import  # noqa: E402


def wait_for_job(service, job):
    worker = service.worker
    if worker:
        worker.join(8)
        assert not worker.is_alive()
    return service.job("eng:demo", job)


def test_import_versions_dedupe_and_readback(tmp_path):
    store = tmp_path / "store.sqlite"
    service = document_import.Imports(store)
    assert service.list("eng:demo", "", 0) == {"items": [], "total": 0}
    assert not store.exists()
    sample = sample_bytes()
    item = service.import_pdf("eng:demo", "fixture.pdf", "Fixture", "A", sample)
    job = item["job_id"]
    assert wait_for_job(service, job)["status"] == "succeeded"
    duplicate = service.import_pdf("eng:demo", "renamed.pdf", "Fixture", "A", sample)
    assert duplicate["duplicate"] and duplicate["job_id"] == job
    with pytest.raises(document_import.Problem, match="已有不同内容"):
        service.import_pdf("eng:demo", "fixture.pdf", "Fixture", "A", sample_bytes("B"))
    new = service.import_pdf("eng:demo", "fixture.pdf", "Fixture", "B", sample_bytes("B"))
    assert wait_for_job(service, new["job_id"])["status"] == "succeeded"
    reopened = document_import.Imports(store)
    detail = reopened.version("eng:demo", item["document_id"], item["version_id"])
    assert len(detail["versions"]) == 2
    rows = detail["result"]["rows"]
    assert [row["quantity"] for row in rows] == [2, 4, 1, None]
    assert all(row["pdf_page"] == 2 and row["row_bbox"] for row in rows)
    assert reopened.pdf("eng:demo", item["document_id"], item["version_id"]) == sample
    assert reopened.list("tech:demo", "", 0)["total"] == 0
    for getter, ids in ((reopened.pdf, (item["document_id"], item["version_id"])), (reopened.job, (job,))):
        with pytest.raises(document_import.Problem) as denied:
            getter("tech:demo", *ids)
        assert denied.value.status == 404
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE document_import_version SET pdf=? WHERE version_id=?",
                     (b"changed bytes", item["version_id"]))
    with pytest.raises(document_import.Problem, match="校验失败"):
        reopened.pdf("eng:demo", item["document_id"], item["version_id"])


def test_failure_retry_and_interrupted_worker(tmp_path):
    service = document_import.Imports(tmp_path / "store.sqlite")
    with pytest.raises(document_import.Problem):
        service.import_pdf("eng:demo", "invalid.pdf", "Broken", "A", b"not a pdf")
    assert not service.store.exists()
    item = service.import_pdf("eng:demo", "no-bom.pdf", "Fixture", "A", sample_bytes(no_table=True))
    job = item["job_id"]
    assert wait_for_job(service, job)["error_code"] == "no_bom_candidates"
    reopened = document_import.Imports(service.store)
    with sqlite3.connect(service.store) as conn:
        conn.execute("UPDATE document_parse_job SET status='running' WHERE job_id=?", (job,))
    reopened.recover()
    assert reopened.job("eng:demo", job)["error_code"] == "interrupted"
    reopened.retry("eng:demo", job)
    retried = wait_for_job(reopened, job)
    assert retried["status"] == "failed"
    assert retried["error_code"] == "no_bom_candidates"
    assert retried["attempts"] == 2


def test_rotated_page_preserves_evidence_coordinates():
    import fitz

    with fitz.open(stream=sample_bytes(), filetype="pdf") as doc:
        doc[1].set_rotation(90)
        content = doc.tobytes()
    result, error = document_import.parse_pdf(content, hashlib.sha256(content).hexdigest())
    assert error is None
    assert result["pages"][1]["rotation"] == 90
    assert result["rows"][0]["position"] == "010"


def test_registered_manual_cannot_be_imported_as_full_pdf(tmp_path, monkeypatch):
    content = sample_bytes()
    monkeypatch.setattr(document_import.sources, "load_registry", lambda: {"entries": [{
        "kind": "industrial_manual_pdf", "sha256": hashlib.sha256(content).hexdigest(),
    }]})
    service = document_import.Imports(tmp_path / "empty.sqlite")
    with pytest.raises(document_import.Problem) as refused:
        service.import_pdf("eng:demo", "renamed.pdf", "Fixture", "A", content)
    assert refused.value.status == 403
    assert not service.store.exists()
