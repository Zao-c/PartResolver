# -*- coding: utf-8 -*-
"""TASK-06: one quantity rule, and a lifecycle that can be closed.

Two coupled defects are pinned here.

* PRD-03 -- every server-side entry point asked only "is this a positive
  finite number", so ``0.5 件`` was drafted, approved and shipped into a
  simulated receipt. The frontend refused to type it; the server accepted it.
* PRD-04 -- a request could only be approved or submitted. A draft the
  requester no longer wanted stayed in the pending queue forever, because
  withdrawing or rejecting it answered HTTP 400.

The tests deliberately go through the REAL schema and the REAL adapters. A
hand-written fake would reproduce the assumption under test instead of the
behaviour of the store.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3

import pytest

from partresolver import approval, case, dispatch, policy, request
from workbench import adapters, server


# ------------------------------------------------------------ the unit rule
@pytest.mark.parametrize("quantity,unit,expected", [
    (1, "件", 1),
    (2, "件", 2),
    ("3", "pcs", 3),
    (999999, "件", 999999),
    (0.5, "m", 0.5),
    (12.34, "kg", 12.34),
    (1, "米", 1),
])
def test_legal_quantities_normalise(quantity, unit, expected):
    """A legal amount round-trips, and a counted one comes back as an int."""
    value = request.validate_quantity(quantity, unit)
    assert value == expected
    if unit in request.INDIVISIBLE_UNITS:
        assert isinstance(value, int), "a counted unit must not stay a float"


@pytest.mark.parametrize("quantity,unit", [
    (0, "件"),
    (-1, "件"),
    (0.5, "件"),
    (1.5, "个"),
    (0.999, "套"),
    (1000000, "件"),
    (float("nan"), "件"),
    (float("inf"), "件"),
    (None, "件"),
    (True, "件"),
    ("abc", "件"),
    (0, "m"),
    (-2.5, "kg"),
    (0.001, "m"),
    (float("inf"), "m"),
])
def test_illegal_quantities_are_refused_not_rounded(quantity, unit):
    """Every illegal amount raises; NONE of them is silently repaired.

    The critical case is 0.5 件: int() would truncate it to 0 and round()
    would invent 1. Both are wrong answers to a question nobody asked.
    """
    with pytest.raises(request.DraftRefused) as refused:
        request.validate_quantity(quantity, unit)
    assert refused.value.code in ("invalid_quantity", "invalid_unit")


def test_unknown_unit_is_refused():
    with pytest.raises(request.DraftRefused) as refused:
        request.validate_quantity(1, "箱")
    assert refused.value.code == "invalid_unit"


def test_empty_unit_falls_back_to_the_counted_default():
    """No unit keeps its historical meaning, so "0.5" is still refused."""
    assert request.validate_quantity(2, None) == 2
    with pytest.raises(request.DraftRefused):
        request.validate_quantity(0.5, None)


# --------------------------------------------------------------- the store
def _open(tmp_path, name="lifecycle.sqlite"):
    conn = case.open_store(tmp_path / name)
    dispatch.ensure(conn)
    request.ensure(conn)
    approval.ensure(conn)
    return conn, tmp_path / name


def _seed(conn, request_id, *, status="DRAFT", quantity=1.0, unit="件",
          part_number="495765-0000", supersedes=None, case_id="CASE-06"):
    """Insert one request head plus one line, through the real columns."""
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, supersedes_request_id, synthetic)"
        " VALUES (?,?,?,?,?,?,?,?,1)",
        (request_id, case_id, 1, status, "tech:demo",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", supersedes))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " assembly_number, bom_position, bom_quantity, bom_quantity_source,"
        " request_quantity, request_quantity_source, unit, unit_source,"
        " occurrence_id, evidence_id, document_id, document_version_id, pdf_page,"
        " pdf_sha256, evidence_digest)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("LINE-" + request_id, request_id, 1, part_number, "1349775-0101", "100",
         2.0, "bom_row", quantity, "engineer_confirmed", unit, "bom_row",
         "OCC-1", "EV-1", "DOC-1", "VER-1", 481, "sha-evidence", "digest-evidence"))
    conn.commit()


def _status(conn, request_id):
    return conn.execute("SELECT status FROM part_request WHERE request_id=?",
                        (request_id,)).fetchone()["status"]


def _decision(conn, request_id):
    row = conn.execute(
        "SELECT decision_reason, decided_by, decided_at, supersedes_request_id"
        " FROM part_request WHERE request_id=?", (request_id,)).fetchone()
    return dict(row)


# ------------------------------------------------------- withdrawal/rejection
def test_withdraw_moves_an_undelivered_draft_to_a_terminal_state(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-W")
    out = request.withdraw_request(conn, "REQ-W", "tech:demo", "填错了数量")
    assert out["status"] == request.WITHDRAWN
    assert _status(conn, "REQ-W") == "WITHDRAWN"
    decision = _decision(conn, "REQ-W")
    assert decision["decision_reason"] == "填错了数量"
    assert decision["decided_by"] == "tech:demo"
    assert decision["decided_at"], "a terminal decision must be timestamped"
    # The original rows are PRESERVED, never deleted.
    assert conn.execute("SELECT COUNT(*) FROM part_request_line"
                        " WHERE request_id=?", ("REQ-W",)).fetchone()[0] == 1


def test_reject_requires_a_non_empty_reason(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-R")
    for empty in (None, "", "   "):
        with pytest.raises(request.DraftRefused) as refused:
            request.reject_request(conn, "REQ-R", "eng:demo", empty)
        assert refused.value.code == "reject_reason_required"
    assert _status(conn, "REQ-R") == "DRAFT", "a refused rejection writes nothing"


def test_withdraw_requires_a_non_empty_reason(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-WR")
    with pytest.raises(request.DraftRefused) as refused:
        request.withdraw_request(conn, "REQ-WR", "tech:demo", "")
    assert refused.value.code == "withdraw_reason_required"
    assert _status(conn, "REQ-WR") == "DRAFT"


def test_terminal_request_is_removed_from_the_pending_queue(tmp_path):
    """The to-do list only counts DRAFT/APPROVED, so closure removes it."""
    from evaluation.run_p35_muddlebench_eval import synthetic_bom

    conn, store = _open(tmp_path)
    _seed(conn, "REQ-KEEP")
    _seed(conn, "REQ-GONE")
    request.withdraw_request(conn, "REQ-GONE", "tech:demo", "不再需要")
    with synthetic_bom(tmp_path):
        overview = adapters.product_overview(str(store), None, "tech:demo")
    assert overview["pending_count"] == 1
    assert [t["request_id"] for t in overview["tasks"]] == ["REQ-KEEP"]


def test_a_terminal_request_cannot_be_approved_again(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-REJ")
    request.reject_request(conn, "REQ-REJ", "eng:demo", "证据不足")
    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-REJ", "CASE-06", "eng:demo", "VER-1")
    assert refused.value.code == "request_already_terminal"


def test_a_terminal_request_cannot_be_decided_twice(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-TWICE")
    request.withdraw_request(conn, "REQ-TWICE", "tech:demo", "第一次")
    with pytest.raises(request.DraftRefused) as refused:
        request.reject_request(conn, "REQ-TWICE", "eng:demo", "第二次")
    assert refused.value.code == "request_already_terminal"
    assert _decision(conn, "REQ-TWICE")["decision_reason"] == "第一次"


def test_a_delivered_request_cannot_be_withdrawn(tmp_path):
    """The delivery is the point of no return: a receipt exists."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-D")
    conn.execute("UPDATE part_request SET status='DELIVERED' WHERE request_id=?",
                 ("REQ-D",))
    conn.execute(
        "INSERT INTO dispatch_receipt (receipt_id, event_id, request_id,"
        " work_order_id, received_at, synthetic) VALUES (?,?,?,?,?,1)",
        ("RC-D", "EVT-D", "REQ-D", "WO-D", "2026-01-03T00:00:00+00:00"))
    conn.commit()
    with pytest.raises(request.DraftRefused) as refused:
        request.withdraw_request(conn, "REQ-D", "tech:demo", "想撤回")
    assert refused.value.code in ("withdraw_not_allowed", "request_already_delivered")
    assert _status(conn, "REQ-D") == "DELIVERED"


def test_a_terminal_request_cannot_be_delivered(tmp_path):
    """The dispatch gate only admits APPROVED/DELIVERED, so closure blocks it."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-NODELIVER")
    request.reject_request(conn, "REQ-NODELIVER", "eng:demo", "不需要")
    gate = dispatch.gate(conn, "REQ-NODELIVER")
    assert gate["allowed"] is False
    # And zero receipts exist afterwards.
    assert conn.execute("SELECT COUNT(*) FROM dispatch_receipt"
                        " WHERE request_id=?", ("REQ-NODELIVER",)).fetchone()[0] == 0


# ------------------------------------------------------------- re-submission
def test_supersedes_links_a_resubmission_to_the_closed_request(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-OLD")
    request.withdraw_request(conn, "REQ-OLD", "tech:demo", "数量填错")
    _seed(conn, "REQ-NEW", supersedes="REQ-OLD")
    linked = request.read_back(conn, "REQ-NEW")
    assert linked["request"]["supersedes_request_id"] == "REQ-OLD"
    # And the reason of the original stays readable through the chain.
    old = request.read_back(conn, "REQ-OLD")
    assert old["request"]["decision_reason"] == "数量填错"


def test_supersedes_a_missing_request_is_refused(tmp_path):
    """A dangling link would make the trail claim something untrue."""
    conn, store = _open(tmp_path)
    with pytest.raises(request.DraftRefused) as refused:
        request._assert_supersedes_target(conn, "CASE-06", "REQ-NOPE")
    assert refused.value.code == "supersedes_request_not_found"


def test_supersedes_a_cross_case_request_is_refused(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-OTHER", case_id="CASE-OTHER")
    with pytest.raises(request.DraftRefused) as refused:
        request._assert_supersedes_target(conn, "CASE-06", "REQ-OTHER")
    assert refused.value.code == "supersedes_case_mismatch"


def test_supersedes_without_a_link_is_allowed(tmp_path):
    conn, store = _open(tmp_path)
    request._assert_supersedes_target(conn, "CASE-06", None)


# ------------------------------------------------------------ HTTP contract
def _post(path, body):
    """Drive the real handler entry point the acceptance probe uses."""
    handler = server.Handler.__new__(server.Handler)
    handler.server = type("S", (), {"state": type("T", (), {"lock": __import__("threading").Lock(),
                                                           "store_path": body.pop("__store__")})()})()
    handler._send = lambda status, payload: (status, payload)
    return server.Handler._api_post(handler, path, body)


@pytest.mark.parametrize("quantity", [0.5, 0, -1])
def test_case_entry_refuses_an_illegal_quantity_with_400(tmp_path, quantity):
    """``0.5 件`` / ``0 件`` / ``-1 件`` are refused before the graph runs.

    The refusal must happen at the ENTRY POINT so "zero writes" does not depend
    on which node happens to look first.
    """
    conn, store = _open(tmp_path)
    conn.close()
    with pytest.raises(adapters.WorkbenchRefused) as refused:
        adapters.run_request(str(store), text="359241-0228 位号 A022.1",
                             thread="T06-QTY", principal_id="tech:demo",
                             confirmed_by="eng:demo", quantity=quantity)
    assert refused.value.code == "invalid_quantity"
    # The HTTP mapping for that code is a 400 with the business code in the body.
    status, payload = server.refusal_response(refused.value)
    assert status == 400 and payload["code"] == "invalid_quantity"


@pytest.mark.parametrize("quantity,expected", [(2, 2), (1, 1)])
def test_case_entry_accepts_a_legal_quantity(tmp_path, quantity, expected):
    """A legal amount is normalised, not rejected, by the same gate."""
    value = request.validate_quantity(quantity, "件")
    assert value == expected


def test_api_withdraw_moves_the_request_to_a_terminal_state(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-POST")
    conn.close()
    status, payload = _post("/api/product/request-action", {
        "__store__": str(store), "request_id": "REQ-POST",
        "principal_id": "tech:demo", "action": "withdraw", "reason": "提交错了",
    })
    assert status == 200 and payload["ok"] is True
    assert payload["result"]["request"]["status"] == "WITHDRAWN"
    assert payload["result"]["request"]["decision_reason"] == "提交错了"


def test_api_reject_requires_a_reason_and_refuses_400(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-REJAPI")
    conn.close()
    status, payload = _post("/api/product/request-action", {
        "__store__": str(store), "request_id": "REQ-REJAPI",
        "principal_id": "eng:demo", "action": "reject", "reason": "  ",
    })
    assert status == 400 and payload["code"] == "reject_reason_required"


def test_api_reject_with_a_reason_is_terminal(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-REJOK")
    conn.close()
    status, payload = _post("/api/product/request-action", {
        "__store__": str(store), "request_id": "REQ-REJOK",
        "principal_id": "eng:demo", "action": "reject", "reason": "证据不足",
    })
    assert status == 200 and payload["ok"] is True
    assert payload["result"]["request"]["status"] == "REJECTED"


def test_api_refuses_an_unknown_action(tmp_path):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-BADACT")
    conn.close()
    status, payload = _post("/api/product/request-action", {
        "__store__": str(store), "request_id": "REQ-BADACT",
        "principal_id": "eng:demo", "action": "cancel", "reason": "x",
    })
    assert status == 400 and payload["code"] == "invalid_request_action"



@pytest.mark.parametrize("changed_check, expected_code", [
    ({"verdict": "passed", "occurrence_ids": ["OCC-1"], "evidence_digest": "new-digest"},
     "evidence_digest_mismatch"),
    ({"verdict": "passed", "occurrence_ids": ["OCC-2"], "evidence_digest": "old-digest"},
     "occurrence_not_in_this_revision"),
    (None, None),
])
def test_draft_uses_the_revision_facts_at_write_time(tmp_path, monkeypatch, changed_check, expected_code):
    conn, store = _open(tmp_path)
    with closing(conn):
        cid = case.create_case(conn, owner_principal="tech:demo")
        revision = case.add_observation(conn, cid, "tech:demo", "Replace washer")["revision"]
        case.update_revision(conn, cid, revision, status="REVIEW_PENDING", check={
            "verdict": "passed", "occurrence_ids": ["OCC-1"], "evidence_digest": "old-digest",
        })
        request.record_confirmation(conn, cid, revision, "eng:demo", "OCC-1", 1, "件")

        # Substitute the external frozen BOM lookup, with a concurrent revision update
        # during that read. The business store and the write transaction are real.
        def verify(line):
            if changed_check is not None:
                with closing(case.open_store(store)) as other:
                    case.update_revision(other, cid, revision, check=changed_check)

        monkeypatch.setattr(request, "verify_bom_citation", verify)
        line = {
            "part_number": "SYN-1001", "occurrence_id": "OCC-1", "evidence_id": "EV-1",
            "document_id": "DOC-1", "document_version_id": "VER-1", "pdf_page": 1,
            "pdf_sha256": "sha", "evidence_digest": "old-digest",
            "request_quantity": 1, "unit": "件",
        }
        args = (conn, case.get_case(conn, cid), {"revision": revision}, line, "tech:demo", "eng:demo")
        if expected_code:
            with pytest.raises(request.DraftRefused) as caught:
                request.create_draft(*args, inventory={"on_hand": 2})
            assert caught.value.code == expected_code
            assert request.requests_for_case(conn, cid) == []
            assert conn.execute("SELECT COUNT(*) FROM part_request_line").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM inventory_reservation").fetchone()[0] == 0
        else:
            created = request.create_draft(*args, inventory={"on_hand": 2})
            report = request.read_back(conn, created["request_id"])
            assert report["request"]["status"] == "DRAFT"
            assert report["lines"][0]["evidence_digest"] == "old-digest"
            assert conn.execute("SELECT COUNT(*) FROM inventory_reservation").fetchone()[0] == 1
