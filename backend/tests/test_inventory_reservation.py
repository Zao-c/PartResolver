# -*- coding: utf-8 -*-
"""TASK-12: the reservation ledger that makes oversell impossible.

PRD-05 is about real ERP integration, which is frozen. What is NOT frozen is
the part that actually caused the defect: ``inventory.check()`` compares a
request against a SNAPSHOT, so two requests that arrive before either is
delivered both see the same two pieces and both are told yes.

These tests pin the transaction behaviour, not a smarter comparison. Two
threads are released simultaneously through a Barrier so they genuinely race;
the ledger must then show exactly one reservation and a total that never
exceeds the snapshot.
"""
from __future__ import annotations

import threading

import pytest

from partresolver import case, dispatch, inventory, request, reservation


def _open(tmp_path, name="stock.sqlite"):
    conn = case.open_store(tmp_path / name)
    dispatch.ensure(conn)
    request.ensure(conn)
    reservation.ensure(conn)
    return conn, tmp_path / name


def _race(store, jobs):
    """Run `jobs` (request_id -> quantity) on separate connections, at once.

    A Barrier rather than a sleep: the point is that the two transactions are
    in flight together, not that one happens to start later.
    """
    barrier = threading.Barrier(len(jobs))
    outcomes = {}
    errors = {}

    def worker(request_id, quantity):
        conn = case.open_store(store)
        try:
            barrier.wait(timeout=15)
            row = reservation.reserve_stock(
                conn, request_id=request_id, part_no="495765-0000",
                quantity=quantity, snapshot_available=2.0)
            outcomes[request_id] = ("reserved", row["quantity"])
        except reservation.InsufficientAvailableStock as exc:
            outcomes[request_id] = ("refused", exc.code)
        except Exception as exc:                       # noqa: BLE001 - reported
            errors[request_id] = repr(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(rid, qty))
               for rid, qty in jobs.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return outcomes, errors


# --------------------------------------------- AC1: concurrent oversell refused
def test_two_simultaneous_requests_cannot_both_take_the_last_two(tmp_path):
    """AC1: available 2, two requests of 2, exactly one wins.

    Before the ledger, both read ``on_hand >= 2`` from the same snapshot and
    both were drafted, promising four pieces out of two.
    """
    conn, store = _open(tmp_path)
    conn.close()

    outcomes, errors = _race(store, {"REQ-A": 2.0, "REQ-B": 2.0})

    assert errors == {}, "no unexpected failure: %s" % errors
    winners = [k for k, v in outcomes.items() if v[0] == "reserved"]
    losers = [k for k, v in outcomes.items() if v[0] == "refused"]
    assert len(winners) == 1, outcomes
    assert len(losers) == 1, outcomes
    assert outcomes[losers[0]][1] == "insufficient_available_stock"

    check = case.open_store(store)
    assert reservation.reserved_total(check, "495765-0000") == 2.0
    check.close()


def test_the_committed_total_never_exceeds_the_snapshot(tmp_path):
    """The invariant, stated directly rather than through the winner count."""
    conn, store = _open(tmp_path)
    conn.close()

    outcomes, errors = _race(store, {"REQ-1": 2.0, "REQ-2": 2.0, "REQ-3": 1.0})
    assert not errors
    assert len(outcomes) == 3
    assert any(outcome[0] == "reserved" for outcome in outcomes.values())

    check = case.open_store(store)
    total = reservation.reserved_total(check, "495765-0000")
    assert total <= 2.0, "reserved %s of 2 available" % total
    check.close()


# ------------------------------------------------------ AC2: idempotent retry
def test_replaying_the_same_request_does_not_reserve_twice(tmp_path):
    """AC2: three submissions of one request hold one reservation."""
    conn, store = _open(tmp_path)
    for _ in range(3):
        row = reservation.reserve_stock(
            conn, request_id="REQ-IDEM", part_no="495765-0000",
            quantity=2.0, snapshot_available=2.0)
        assert row["quantity"] == 2.0

    assert reservation.reserved_total(conn, "495765-0000") == 2.0
    assert conn.execute("SELECT count(*) FROM inventory_reservation").fetchone()[0] == 1


def test_a_retry_returns_the_original_reservation_id(tmp_path):
    """A retry is the SAME reservation, not a new one with the same amount."""
    conn, store = _open(tmp_path)
    first = reservation.reserve_stock(
        conn, request_id="REQ-SAME", part_no="495765-0000",
        quantity=1.0, snapshot_available=5.0)
    second = reservation.reserve_stock(
        conn, request_id="REQ-SAME", part_no="495765-0000",
        quantity=1.0, snapshot_available=5.0)
    assert first["reservation_id"] == second["reservation_id"]


# ------------------------------------------- AC3: release and reconciliation
def test_releasing_gives_the_quota_back_to_the_next_request(tmp_path):
    """AC3: withdraw frees the stock, and the next request can take it."""
    conn, store = _open(tmp_path)
    reservation.reserve_stock(conn, request_id="REQ-OLD",
                              part_no="495765-0000", quantity=2.0,
                              snapshot_available=2.0)
    assert reservation.reserved_total(conn, "495765-0000") == 2.0

    reservation.release_reservation(conn, "REQ-OLD")
    assert reservation.reserved_total(conn, "495765-0000") == 0.0

    # The freed quota is immediately usable by a different request.
    row = reservation.reserve_stock(conn, request_id="REQ-NEW",
                                    part_no="495765-0000", quantity=2.0,
                                    snapshot_available=2.0)
    assert row["status"] == "RESERVED"
    assert reservation.reserved_total(conn, "495765-0000") == 2.0


def test_releasing_is_idempotent_and_keeps_the_audit_row(tmp_path):
    """A released row is evidence, not garbage: it stays, and re-releasing is safe."""
    conn, store = _open(tmp_path)
    reservation.reserve_stock(conn, request_id="REQ-REL",
                              part_no="495765-0000", quantity=1.0,
                              snapshot_available=5.0)
    first = reservation.release_reservation(conn, "REQ-REL")
    second = reservation.release_reservation(conn, "REQ-REL")
    assert first["status"] == "RELEASED"
    assert second["status"] == "RELEASED"
    assert conn.execute("SELECT count(*) FROM inventory_reservation").fetchone()[0] == 1


def test_releasing_a_request_that_never_reserved_is_a_no_op(tmp_path):
    conn, store = _open(tmp_path)
    assert reservation.release_reservation(conn, "REQ-NEVER") is None


def test_the_reconciliation_summary_adds_up(tmp_path):
    """AC3: the operator-facing numbers are exact, not approximately right."""
    conn, store = _open(tmp_path)
    reservation.reserve_stock(conn, request_id="REQ-1", part_no="495765-0000",
                              quantity=1.5, snapshot_available=10.0)
    reservation.reserve_stock(conn, request_id="REQ-2", part_no="495765-0000",
                              quantity=2.5, snapshot_available=10.0)
    reservation.reserve_stock(conn, request_id="REQ-3", part_no="495765-0000",
                              quantity=4.0, snapshot_available=10.0)
    reservation.release_reservation(conn, "REQ-2")

    summary = reservation.reconcile_summary(conn, "495765-0000", 10.0)
    assert summary["snapshot_available"] == 10.0
    assert summary["reserved"] == 5.5
    assert summary["effective_available"] == 4.5
    assert summary["active_request_ids"] == ["REQ-1", "REQ-3"]


# ------------------------------------------ the release is wired to the lifecycle
def test_a_withdrawn_request_releases_its_reservation(tmp_path):
    """The hook lives in the shared terminal transition, so it cannot be skipped."""
    conn, store = _open(tmp_path)
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        ("REQ-WD", "CASE-12", 1, "DRAFT", "tech:demo", "t", "t"))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " request_quantity, unit) VALUES (?,?,?,?,?,?)",
        ("L-WD", "REQ-WD", 1, "495765-0000", 2.0, "件"))
    conn.commit()
    reservation.reserve_stock(conn, request_id="REQ-WD",
                              part_no="495765-0000", quantity=2.0,
                              snapshot_available=2.0)

    request.withdraw_request(conn, "REQ-WD", "tech:demo", "数量填错")

    assert reservation.reserved_total(conn, "495765-0000") == 0.0
    assert reservation.reservation_for(conn, "REQ-WD")["status"] == "RELEASED"


def test_a_rejected_request_releases_its_reservation(tmp_path):
    conn, store = _open(tmp_path)
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        ("REQ-RJ", "CASE-12", 1, "DRAFT", "tech:demo", "t", "t"))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " request_quantity, unit) VALUES (?,?,?,?,?,?)",
        ("L-RJ", "REQ-RJ", 1, "495765-0000", 2.0, "件"))
    conn.commit()
    reservation.reserve_stock(conn, request_id="REQ-RJ",
                              part_no="495765-0000", quantity=2.0,
                              snapshot_available=2.0)

    request.reject_request(conn, "REQ-RJ", "eng:demo", "证据不足")

    assert reservation.reserved_total(conn, "495765-0000") == 0.0


# ------------------------------------------------- net availability on top of the
def test_effective_available_subtracts_live_reservations(tmp_path):
    """inventory.effective_available() is the read side of the same ledger."""
    conn, store = _open(tmp_path)
    reservation.reserve_stock(conn, request_id="REQ-EFF",
                              part_no="495765-0000", quantity=1.0,
                              snapshot_available=99.0)

    verdict = inventory.effective_available(conn, "495765-0000")
    if verdict.get("status") == "unknown_part":
        pytest.skip("the synthetic snapshot does not list this part")
    assert verdict["reserved"] == 1.0
    assert verdict["effective_available"] == pytest.approx(
        float(verdict["on_hand"]) - 1.0)


# ------------------------------------------------------------- guard rails
@pytest.mark.parametrize("bad", [0, -1, None, "abc"])
def test_a_meaningless_reservation_quantity_is_rejected(tmp_path, bad):
    conn, store = _open(tmp_path)
    with pytest.raises(ValueError):
        reservation.reserve_stock(conn, request_id="REQ-BAD",
                                  part_no="495765-0000", quantity=bad,
                                  snapshot_available=10.0)


def test_a_reservation_must_name_its_request_and_part(tmp_path):
    conn, store = _open(tmp_path)
    with pytest.raises(ValueError):
        reservation.reserve_stock(conn, request_id="", part_no="P",
                                  quantity=1.0, snapshot_available=1.0)
    with pytest.raises(ValueError):
        reservation.reserve_stock(conn, request_id="R", part_no="",
                                  quantity=1.0, snapshot_available=1.0)


def test_oversell_refusal_inside_draft_transaction_leaves_no_orphan_draft(tmp_path):
    """Regression: reserve_stock(commit=False) inside _WriteTransaction must NOT
    implicitly commit the outer draft insert before raising InsufficientAvailableStock.
    """
    conn, _ = _open(tmp_path)
    request.ensure(conn)
    reservation.ensure(conn)
    from partresolver import audit
    audit.ensure(conn)

    # First reservation consumes all 2 available pieces.
    reservation.reserve_stock(conn, request_id="REQ-FIRST",
                              part_no="495765-0000", quantity=2.0,
                              snapshot_available=2.0)

    case_row = {"case_id": "CASE-ATOMIC"}
    rev_row = {"revision": 1}
    line = {"part_number": "495765-0000", "unit": "件",
            "document_version_id": "issue-B"}

    with pytest.raises(reservation.InsufficientAvailableStock):
        with request._WriteTransaction(conn):
            request._write_draft(
                conn, case_row, rev_row, line,
                actor_principal="eng:demo", confirmed_by="eng:demo",
                operation_id="op-oversell-2",
                inventory={"on_hand": 2},
                request_id="REQ-ORPHAN", digest="d" * 16, quantity=2)

    count = conn.execute(
        "SELECT COUNT(*) FROM part_request WHERE request_id='REQ-ORPHAN'"
    ).fetchone()[0]
    assert count == 0, "oversell refusal leaked an orphan draft row!"
