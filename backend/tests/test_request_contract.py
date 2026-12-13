# -*- coding: utf-8 -*-
"""Cross-end contract tests for the request detail payload (ARC-05).

Why this file exists: `frontend/src/api.ts` used to type a request line as
`Row & {...}`, i.e. a BOM row plus extras. The backend never returns that shape.
`request.read_back` projects `part_request_line` column-for-column, so a line
carries `bom_quantity` and `request_quantity` and has no `quantity` column at
all. The TypeScript compiler could not catch the drift because the JSON was
asserted, not validated. These tests pin the contract at the only place that can
see the real bytes: the adapter that serialises it.

They are deliberately *shape* tests, not value tests. Each state (draft,
approved, delivered) is built through the real schema, read through the real
`product_request` adapter, and then checked against an explicit field contract.
The negative cases prove the checker can actually fail -- a contract test that
cannot go red is a comment, not a test.
"""
import json
import sqlite3

import pytest

from partresolver import approval, case, dispatch, request
from workbench import adapters


# --------------------------------------------------------------- the contract
# Required keys, and the type each value must have once serialised to JSON.
# "nullable" means the key MUST be present and MAY be null: the adapter sets it
# to None explicitly, so a missing key is a different bug from a null value.
LINE_REQUIRED = {
    "line_id": str,
    "part_number": str,
    "bom_quantity": (int, float, type(None)),
    "request_quantity": (int, float, type(None)),
}
REQUEST_REQUIRED = {
    "request_id": str,
    "status": str,
    "requested_by": str,
    "updated_at": str,
}
# Keys a line must NOT carry. `quantity` is the BomRow field the frontend used
# to inherit; the backend has no such column, so its presence would mean the
# two ends had silently re-converged on the wrong shape.
LINE_FORBIDDEN = ("quantity",)


def _missing(mapping, required):
    return [key for key in required if key not in mapping]


def _wrong_types(mapping, required):
    """Return [(key, actual_type_name)] for every key whose value breaks the type.

    bool is rejected where a number is expected: in Python True is an int, so a
    JSON boolean would otherwise pass as a quantity and hide a real drift.
    """
    bad = []
    for key, expected in required.items():
        if key not in mapping:
            continue
        value = mapping[key]
        if expected is not bool and isinstance(value, bool):
            bad.append((key, "bool"))
        elif not isinstance(value, expected):
            bad.append((key, type(value).__name__))
    return bad


def assert_request_contract(payload):
    """Validate one serialised request-detail payload against the declared shape.

    Raises AssertionError with the exact violation, so a failing run names the
    field instead of just saying the payload was wrong.
    """
    assert set(payload) >= {"request", "lines"}, "payload lacks request/lines"
    assert not _missing(payload["request"], REQUEST_REQUIRED), (
        "request head missing %s" % _missing(payload["request"], REQUEST_REQUIRED))
    assert not _wrong_types(payload["request"], REQUEST_REQUIRED), (
        "request head has wrong types %s" % _wrong_types(payload["request"], REQUEST_REQUIRED))
    assert isinstance(payload["lines"], list), "lines must be a list"
    for line in payload["lines"]:
        assert not _missing(line, LINE_REQUIRED), (
            "line %r missing %s" % (line.get("line_id"), _missing(line, LINE_REQUIRED)))
        assert not _wrong_types(line, LINE_REQUIRED), (
            "line %r has wrong types %s" % (line.get("line_id"), _wrong_types(line, LINE_REQUIRED)))
        for forbidden in LINE_FORBIDDEN:
            assert forbidden not in line, (
                "line %r carries %r, which part_request_line does not have"
                % (line.get("line_id"), forbidden))
    # approval/delivery are always present as keys, possibly null. A missing key
    # and a null value are not interchangeable for the frontend: it distinguishes
    # "not asked" from "asked, none yet".
    for key in ("approval", "delivery"):
        assert key in payload, "payload lacks the %r key entirely" % key
    if payload["approval"] is not None:
        assert set(payload["approval"]) == {
            "approval_id", "decision", "approved_by", "approved_at"}
    if payload["delivery"] is not None:
        assert set(payload["delivery"]) == {
            "work_order_id", "part_number", "quantity", "created_at",
            "receipt_id", "received_at", "synthetic"}
        assert isinstance(payload["delivery"]["synthetic"], bool), (
            "synthetic must serialise as a JSON boolean, not 0/1")
    return payload


# ------------------------------------------------------------ store building
def _open(tmp_path, name="contract.sqlite"):
    """A real case store with the full request/approval/dispatch schema."""
    store = tmp_path / name
    conn = case.open_store(store)
    dispatch.ensure(conn)
    return conn, store


def _seed_line(conn, request_id, *, status, bom_quantity, request_quantity,
               unit="个", asset_id=None):
    """Insert one request head plus one line, the way the writer does.

    Values go through real columns, so a schema drift (a renamed column) breaks
    this fixture instead of hiding behind a hand-written dict.
    """
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, synthetic) VALUES (?,?,?,?,?,?,?,1)",
        (request_id, "CASE-CONTRACT", 1, status, "eng:demo",
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " assembly_number, bom_position, bom_quantity, bom_quantity_source,"
        " request_quantity, request_quantity_source, unit, unit_source,"
        " occurrence_id, evidence_id, document_id, document_version_id, pdf_page,"
        " pdf_sha256, evidence_digest, asset_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("LINE-" + request_id, request_id, 1, "495765-0000", "1349775-0101", "100",
         bom_quantity, "bom_row", request_quantity, "engineer_confirmed",
         unit, "bom_row", "OCC-1", "EV-1", "DOC-1", "VER-1", 481,
         "sha-evidence", "digest-evidence", asset_id))
    conn.commit()


def _approve(conn, request_id):
    conn.execute(
        "INSERT INTO part_request_approval (approval_id, request_id, case_id,"
        " decision, approved_by, document_version_id, evidence_digest,"
        " approved_at, synthetic) VALUES (?,?,?,?,?,?,?,?,1)",
        ("APR-" + request_id, request_id, "CASE-CONTRACT", "APPROVED", "eng:demo",
         "VER-1", "digest-evidence", "2026-01-02T00:00:00+00:00"))
    conn.execute("UPDATE part_request SET status='APPROVED' WHERE request_id=?",
                 (request_id,))
    conn.commit()


def _deliver(conn, request_id):
    conn.execute(
        "INSERT INTO work_order (work_order_id, request_id, case_id, part_number,"
        " quantity, document_version_id, created_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        ("WO-" + request_id, request_id, "CASE-CONTRACT", "495765-0000", 1.0,
         "VER-1", "2026-01-03T00:00:00+00:00"))
    conn.execute(
        "INSERT INTO dispatch_receipt (receipt_id, event_id, request_id,"
        " work_order_id, received_at, synthetic) VALUES (?,?,?,?,?,1)",
        ("RC-" + request_id, "EVT-" + request_id, request_id, "WO-" + request_id,
         "2026-01-03T00:00:01+00:00"))
    conn.execute("UPDATE part_request SET status='DELIVERED' WHERE request_id=?",
                 (request_id,))
    conn.commit()


def _read(store, request_id, principal="eng:demo"):
    return adapters.product_request(str(store), request_id, principal)


# ------------------------------------------------------------- three states
def test_draft_state_contract(tmp_path):
    """A draft has no approval and no delivery, and says so with JSON null."""
    conn, store = _open(tmp_path)
    _seed_line(conn, "REQ-DRAFT", status="DRAFT", bom_quantity=2.0,
               request_quantity=1.0, asset_id=None)
    conn.close()

    payload = assert_request_contract(_read(store, "REQ-DRAFT"))
    assert payload["request"]["status"] == "DRAFT"
    # Explicit null, not an absent key: the frontend branches on `detail.approval
    # ? ... : "待审批"` and must not have to guess.
    assert payload["approval"] is None
    assert payload["delivery"] is None
    # asset_id is nullable by contract, and null here because the draft is not
    # bound to an equipment asset.
    assert payload["lines"][0]["asset_id"] is None


def test_approved_state_contract(tmp_path):
    """An approved request carries a complete approval block and no delivery."""
    conn, store = _open(tmp_path)
    _seed_line(conn, "REQ-APPROVED", status="DRAFT", bom_quantity=2.0,
               request_quantity=3.0, asset_id="ASSET-1")
    _approve(conn, "REQ-APPROVED")
    conn.close()

    payload = assert_request_contract(_read(store, "REQ-APPROVED"))
    assert payload["request"]["status"] == "APPROVED"
    assert payload["approval"]["decision"] == "APPROVED"
    assert payload["approval"]["approved_by"] == "eng:demo"
    assert payload["delivery"] is None
    # asset_id survives as a real string when the line is asset-bound.
    assert payload["lines"][0]["asset_id"] == "ASSET-1"


def test_delivered_state_contract(tmp_path):
    """A delivered request carries both blocks, and synthetic is a real bool."""
    conn, store = _open(tmp_path)
    _seed_line(conn, "REQ-DELIVERED", status="DRAFT", bom_quantity=2.0,
               request_quantity=5.0, asset_id="ASSET-2")
    _approve(conn, "REQ-DELIVERED")
    _deliver(conn, "REQ-DELIVERED")
    conn.close()

    payload = assert_request_contract(_read(store, "REQ-DELIVERED"))
    assert payload["request"]["status"] == "DELIVERED"
    assert payload["approval"]["decision"] == "APPROVED"
    assert payload["delivery"]["work_order_id"] == "WO-REQ-DELIVERED"
    assert payload["delivery"]["receipt_id"] == "RC-REQ-DELIVERED"
    assert payload["delivery"]["synthetic"] is True


# ------------------------------------------- the two quantities stay distinct
@pytest.mark.parametrize("bom_quantity,request_quantity", [
    (2.0, 5.0),
    (5.0, 2.0),
    (1.0, 1.0),
    (0.5, 12.0),
])
def test_quantities_are_independent(tmp_path, bom_quantity, request_quantity):
    """bom_quantity and request_quantity must each round-trip unchanged.

    The old frontend type had a single `quantity`, so any code reading it got
    whichever field the backend happened to send under a different name. This
    pins that the two survive separately, including when they differ and when
    one is smaller than the other.
    """
    conn, store = _open(tmp_path, "q.sqlite")
    _seed_line(conn, "REQ-Q", status="DRAFT", bom_quantity=bom_quantity,
               request_quantity=request_quantity)
    conn.close()

    line = assert_request_contract(_read(store, "REQ-Q"))["lines"][0]
    assert line["bom_quantity"] == bom_quantity
    assert line["request_quantity"] == request_quantity
    assert "quantity" not in line
    if bom_quantity != request_quantity:
        assert line["bom_quantity"] != line["request_quantity"], (
            "the two quantities collapsed into one value")


def test_null_quantities_stay_null(tmp_path):
    """A missing BOM quantity stays null instead of being coerced to 0."""
    conn, store = _open(tmp_path)
    _seed_line(conn, "REQ-NULL", status="DRAFT", bom_quantity=None,
               request_quantity=4.0)
    conn.close()

    line = assert_request_contract(_read(store, "REQ-NULL"))["lines"][0]
    assert line["bom_quantity"] is None
    assert line["request_quantity"] == 4.0


# ------------------------------------------------------------------ negatives
def _draft_payload(tmp_path, name="neg.sqlite", request_id="REQ-NEG"):
    conn, store = _open(tmp_path, name)
    _seed_line(conn, request_id, status="DRAFT", bom_quantity=2.0,
               request_quantity=1.0)
    conn.close()
    return _read(store, request_id)


@pytest.mark.parametrize("field", ["line_id", "part_number", "bom_quantity",
                                   "request_quantity"])
def test_removing_a_required_line_field_fails(tmp_path, field):
    """Deleting any required line field must make the checker fail.

    Without this, a checker that silently skips unknown/missing keys would pass
    every positive test above and catch nothing.
    """
    payload = _draft_payload(tmp_path)
    del payload["lines"][0][field]
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert field in str(excinfo.value)


@pytest.mark.parametrize("field", ["request_id", "status", "requested_by",
                                   "updated_at"])
def test_removing_a_required_head_field_fails(tmp_path, field):
    payload = _draft_payload(tmp_path)
    del payload["request"][field]
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert field in str(excinfo.value)


def test_a_quantity_key_is_rejected(tmp_path):
    """Re-introducing the BomRow `quantity` field must fail the contract.

    This is the ARC-05 regression guard: the frontend used to inherit
    BomRow.quantity, and this asserts that shape is not the wire format.
    """
    payload = _draft_payload(tmp_path)
    payload["lines"][0]["quantity"] = payload["lines"][0]["bom_quantity"]
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert "quantity" in str(excinfo.value)


def test_missing_approval_key_is_not_the_same_as_null(tmp_path):
    """An absent approval key must fail even though a null one is legal."""
    payload = _draft_payload(tmp_path)
    assert payload["approval"] is None
    del payload["approval"]
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert "approval" in str(excinfo.value)


def test_wrong_quantity_type_fails(tmp_path):
    payload = _draft_payload(tmp_path)
    payload["lines"][0]["request_quantity"] = "one"
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert "request_quantity" in str(excinfo.value)


def test_boolean_quantity_is_not_a_number(tmp_path):
    """True is an int in Python; it must still fail a numeric quantity check."""
    payload = _draft_payload(tmp_path)
    payload["lines"][0]["bom_quantity"] = True
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert "bom_quantity" in str(excinfo.value)


def test_delivery_synthetic_must_be_a_boolean(tmp_path):
    """The adapter coerces synthetic to bool; an int 0/1 would break the UI check."""
    conn, store = _open(tmp_path, "synth.sqlite")
    _seed_line(conn, "REQ-S", status="DRAFT", bom_quantity=2.0, request_quantity=1.0)
    _approve(conn, "REQ-S")
    _deliver(conn, "REQ-S")
    conn.close()

    payload = _read(store, "REQ-S")
    assert_request_contract(payload)
    payload["delivery"]["synthetic"] = 1
    with pytest.raises(AssertionError) as excinfo:
        assert_request_contract(payload)
    assert "synthetic" in str(excinfo.value)

