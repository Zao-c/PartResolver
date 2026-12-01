import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from partresolver import bom, engineering_change, evidence, sources, work_order_impact  # noqa: E402
from workbench import adapters, server  # noqa: E402


PART = "495765-0000"


def add_order(conn, suffix, *, part=PART, version=evidence.VISSUEB,
              status="DELIVERED", with_receipt=True, citation=None):
    request_id, case_id, order_id, event_id = (
        prefix + suffix for prefix in ("REQ:", "CASE:", "WO:", "EVT:"))
    timestamp = "2026-12-02T00:00:00+00:00"
    conn.execute(
        "INSERT INTO work_order VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
        (order_id, request_id, case_id, part, 1, version, timestamp))
    conn.execute(
        "INSERT INTO outbox_event "
        "(event_id, request_id, case_id, payload_digest, status, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_id, request_id, case_id, "digest", status, timestamp, timestamp))
    if with_receipt:
        conn.execute(
            "INSERT INTO dispatch_receipt VALUES (?, ?, ?, ?, ?, 1)",
            ("RCP:" + suffix, event_id, request_id, order_id, timestamp))
    citation = citation or {"assembly_number": "630451-0200", "bom_position": "100",
                            "pdf_page": 481, "evidence_id": "EVIDENCE:test"}
    conn.execute(
        "INSERT INTO part_request_line"
        " (line_id, request_id, line_no, part_number, assembly_number, bom_position,"
        " document_version_id, pdf_page, evidence_id, occurrence_id, pdf_sha256)"
        " VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("LINE:" + suffix, request_id, part, citation["assembly_number"],
         citation["bom_position"], version, citation["pdf_page"], citation["evidence_id"],
         citation.get("occurrence_id"), citation.get("pdf_sha256")))


def test_exact_part_and_delivered_version_with_traceable_evidence(tmp_path):
    store = tmp_path / "workbench.sqlite"
    with closing(adapters.open_store(store)) as conn:
        add_order(conn, "match")
        add_order(conn, "old", version=evidence.V2003)
        add_order(conn, "other", part="495765-0001")
        add_order(conn, "pending", status="PENDING")
        add_order(conn, "orphan", with_receipt=False)
        conn.commit()
    before = store.read_bytes()

    result = work_order_impact.find(store, PART, "issue-B")
    assert (result["status"], result["match_count"], result["synthetic"]) == ("matched", 1, True)
    row, = result["rows"]
    assert (row["work_order_id"], row["request_id"], row["receipt_id"], row["quantity"]) == (
        "WO:match", "REQ:match", "RCP:match", 1)
    assert (row["bom_position"], row["pdf_page"], row["evidence_id"]) == (
        "100", 481, "EVIDENCE:test")
    assert work_order_impact.find(store, PART, "2003")["rows"][0]["work_order_id"] == "WO:old"
    assert work_order_impact.find(store, "495765-0002", "issue-B")["status"] == "no_match"
    assert store.read_bytes() == before


def test_missing_store_is_distinct_and_stays_missing(tmp_path):
    store = tmp_path / "absent.sqlite"
    assert work_order_impact.find(store, PART, "issue-B")["status"] == "unavailable"
    assert not store.exists()
    for part, version in ((PART, ""), (PART, "issue-Z"), ("495765", "issue-B")):
        assert work_order_impact.find(store, part, version)["status"] == "clarify"


def test_result_reports_full_count_and_limits_display(tmp_path):
    store = tmp_path / "workbench.sqlite"
    with closing(adapters.open_store(store)) as conn:
        for i in range(work_order_impact.LIMIT + 1):
            add_order(conn, str(i).zfill(3))
        conn.commit()
    result = work_order_impact.find(store, PART, "issue-B")
    assert result["match_count"] == work_order_impact.LIMIT + 1
    assert len(result["rows"]) == work_order_impact.LIMIT
    assert result["rows"][0]["work_order_id"] == "WO:000"


def test_endpoint_checks_identity_before_accessing_store(tmp_path, monkeypatch):
    reader = Mock(return_value={"status": "matched"})
    monkeypatch.setattr(work_order_impact, "find", reader)
    store = tmp_path / "absent.sqlite"
    handler = SimpleNamespace(
        server=SimpleNamespace(state=SimpleNamespace(store_path=store)), _send=Mock())
    query = {"part_number": PART, "version": "issue-B"}
    for principal in ("tech:demo", "unknown:demo", "", None):
        with pytest.raises(adapters.WorkbenchRefused) as exc:
            server.Handler._api_get(
                handler, "/api/work-order-impact", dict(query, principal=principal))
        assert server.refusal_response(exc.value)[0] == 403
    reader.assert_not_called()

    for principal in ("eng:demo", "auditor:demo"):
        server.Handler._api_get(
            handler, "/api/work-order-impact", dict(query, principal=principal))
        assert handler._send.call_args.args == (200, {"ok": True, "result": {"status": "matched"}})
    assert reader.call_count == 2


def test_compare_registered_catalogues_and_only_match_orders_bound_to_the_old_row(tmp_path):
    store = tmp_path / "workbench.sqlite"
    assembly, part = "2524111-0100", "1514907-0000"
    old = next(row for row in bom.records_by_assembly(assembly, evidence.V2003)
               if row["bom_position"] == "010")
    with closing(adapters.open_store(store)) as conn:
        add_order(conn, "old", part=part, version=evidence.V2003, citation=old)
        add_order(conn, "wrong-slot", part=part, version=evidence.V2003,
                  citation=dict(old, bom_position="020"))
        add_order(conn, "wrong-pdf", part=part, version=evidence.V2003,
                  citation=dict(old, pdf_sha256="wrong"))
        add_order(conn, "wrong-page", part=part, version=evidence.V2003,
                  citation=dict(old, pdf_page=304))
        add_order(conn, "new", part=part, citation=old)
        add_order(conn, "no-receipt", part=part, version=evidence.V2003,
                  citation=old, with_receipt=False)
        conn.commit()
    before = store.read_bytes()
    result = engineering_change.compare(store, assembly, "010")
    assert result["status"] == "changed"
    assert result["changes"] == {"quantity": [1, 3]}
    assert result["before"]["pdf_page"] == result["after"]["pdf_page"] == 303
    assert result["before"]["evidence_id"] != result["after"]["evidence_id"]
    assert result["orders"]["match_count"] == 1
    assert result["orders"]["rows"][0]["work_order_id"] == "WO:old"
    assert result["orders"]["rows"][0]["quantity"] == 1
    assert work_order_impact.find(store, part, "2003", citation={})["status"] == "no_match"
    assert store.read_bytes() == before


def test_unchanged_unmatched_and_absent_store_are_distinct(tmp_path):
    store = tmp_path / "absent.sqlite"
    assembly = "2524111-0100"
    assert engineering_change.compare(store, assembly, "020")["status"] == "unchanged"
    missing = engineering_change.compare(store, assembly, "Z999")
    assert (missing["status"], missing["reason"], missing["orders"]) == (
        "review_required", "slot_not_unique", None)
    changed = engineering_change.compare(store, assembly, "010")
    assert changed["status"] == "changed"
    assert changed["orders"]["status"] == "unavailable"
    assert not store.exists()


@pytest.mark.parametrize("issue", ["duplicate", "unbound", "wrong_configuration"])
def test_ambiguous_or_unbound_evidence_stops_before_order_access(monkeypatch, issue):
    old = next(row for row in bom.records_by_assembly("2524111-0100", evidence.V2003)
               if row["bom_position"] == "010")
    new = dict(old, quantity=3)
    newer_records = [new]
    if issue == "duplicate":
        newer_records.append(dict(new))
    elif issue == "unbound":
        new["version_binding"] = {"bound": False}
    else:
        new["configuration_id"] = "OTHER"
    monkeypatch.setattr(engineering_change.bom, "records_by_assembly",
                        lambda assembly, version: [old] if version == evidence.V2003 else newer_records)
    reader = Mock()
    monkeypatch.setattr(engineering_change.work_order_impact, "find", reader)
    result = engineering_change.compare("unused", "2524111-0100", "010")
    assert result["status"] == "review_required"
    reader.assert_not_called()


def test_change_route_refuses_before_reading_and_maps_source_denial(monkeypatch, tmp_path):
    compare = Mock(side_effect=sources.SourceNotAuthorized("source revoked"))
    monkeypatch.setattr(engineering_change, "compare", compare)
    handler = SimpleNamespace(server=SimpleNamespace(
        state=SimpleNamespace(store_path=tmp_path / "absent.sqlite")), _send=Mock())
    query = {"assembly": "2524111-0100", "position": "010"}
    for principal in ("tech:demo", "", None):
        with pytest.raises(adapters.WorkbenchRefused) as exc:
            server.Handler._api_get(handler, "/api/engineering-change", dict(query, principal=principal))
        assert server.refusal_response(exc.value)[0] == 403
    compare.assert_not_called()
    with pytest.raises(adapters.WorkbenchRefused, match="BOM 版次来源未授权读取"):
        server.Handler._api_get(handler, "/api/engineering-change", dict(query, principal="auditor:demo"))
    compare.assert_called_once()
