# -*- coding: utf-8 -*-
"""TASK-11: separation of duties -- the applicant may not decide their own request.

SEC-02 asks for "no self-approval". The heavy half of that finding (OAuth,
tenant trees, session revocation) is frozen by AGENTS.md, but the rule itself
is one comparison and it is the thing an auditor asks to see first: a request
that was approved by the same person who raised it is not a review.

Three properties are pinned here that a UI-only fix could never provide:

* the refusal happens in the DOMAIN layer, so calling the service directly is
  refused exactly like clicking a button would be;
* the refusal happens BEFORE the write transaction opens, so a self-approval
  provably leaves the request byte-identical;
* the refusal happens BEFORE the evidence gate, so a self-approving caller
  cannot even learn whether the evidence would have passed.

``PR_REQUIRE_SOD`` defaults to ``"0"``: the single-engineer demo is a
supported mode, and the whole existing suite runs in it.
"""
from __future__ import annotations

import hashlib

import pytest

from partresolver import approval, case, dispatch, policy, request


# --------------------------------------------------------------- fixtures
@pytest.fixture
def sod_on(monkeypatch):
    """Turn the strict two-person policy on for one test."""
    monkeypatch.setenv(policy.SOD_ENV, "1")
    return policy.SOD_ENV


@pytest.fixture
def sod_off(monkeypatch):
    """The default single-engineer mode, stated explicitly."""
    monkeypatch.delenv(policy.SOD_ENV, raising=False)
    return policy.SOD_ENV


def _open(tmp_path, name="sod.sqlite"):
    conn = case.open_store(tmp_path / name)
    dispatch.ensure(conn)
    request.ensure(conn)
    approval.ensure(conn)
    return conn, tmp_path / name


def _seed(conn, request_id, *, owner="tech:demo", status="DRAFT",
          case_id="CASE-SOD", version="VER-1"):
    """Insert one request head plus one line through the real columns.

    The evidence chain is deliberately minimal: these tests assert the ORDER
    of the guards, so what matters is that the request exists and carries an
    owner. A full verified chain is exercised by the lifecycle suite.
    """
    conn.execute(
        "INSERT INTO part_request (request_id, case_id, case_revision, status,"
        " requested_by, created_at, updated_at, synthetic)"
        " VALUES (?,?,?,?,?,?,?,1)",
        (request_id, case_id, 1, status, owner,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    conn.execute(
        "INSERT INTO part_request_line (line_id, request_id, line_no, part_number,"
        " request_quantity, unit, document_version_id, evidence_digest)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("LINE-" + request_id, request_id, 1, "495765-0000", 1.0, "件",
         version, "digest-evidence"))
    conn.commit()


def _status(conn, request_id):
    return conn.execute("SELECT status FROM part_request WHERE request_id=?",
                        (request_id,)).fetchone()["status"]


def _fingerprint(conn, request_id):
    """A digest of everything an approval could possibly have changed."""
    head = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                        (request_id,)).fetchone()
    lines = conn.execute("SELECT * FROM part_request_line WHERE request_id=?"
                         " ORDER BY line_no", (request_id,)).fetchall()
    blob = repr([dict(head)] + [dict(r) for r in lines]).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _approval_count(conn):
    return conn.execute("SELECT count(*) FROM part_request_approval").fetchone()[0]


# --------------------------------------------------- the policy in isolation
def test_the_policy_defaults_to_the_single_engineer_demo(sod_off):
    """Absent the switch, nothing changes: the demo stays one-click."""
    assert policy.separation_of_duties_enabled() is False
    assert policy.may_approve_request("eng:demo", "eng:demo") == (True, "allowed")


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " On "])
def test_the_switch_accepts_the_usual_truthy_spellings(monkeypatch, value):
    monkeypatch.setenv(policy.SOD_ENV, value)
    assert policy.separation_of_duties_enabled() is True


@pytest.mark.parametrize("value", ["0", "", "false", "no", "off", "anything"])
def test_the_switch_is_off_for_anything_else(monkeypatch, value):
    """A typo must fall back to the permissive demo, never half-enable."""
    monkeypatch.setenv(policy.SOD_ENV, value)
    assert policy.separation_of_duties_enabled() is False


def test_a_different_person_is_allowed_under_the_strict_policy(sod_on):
    assert policy.may_approve_request("eng-b:demo", "tech:demo") == (True, "allowed")
    assert policy.may_approve_request("eng-b:demo", "eng:demo") == (True, "allowed")


def test_the_same_person_is_refused_under_the_strict_policy(sod_on):
    allowed, code = policy.may_approve_request("eng:demo", "eng:demo")
    assert allowed is False
    assert code == "self_approval_forbidden"


def test_an_empty_approver_is_refused_rather_than_defaulted(sod_on):
    """No principal must never be read as "somebody else"."""
    for blank in (None, ""):
        allowed, code = policy.may_approve_request(blank, "tech:demo")
        assert allowed is False
        assert code == "self_approval_forbidden"


# ------------------------------------- AC1: self-approval is refused, no writes
def test_self_approval_is_refused_before_anything_is_written(tmp_path, sod_on):
    """AC1: the applicant approving their own request is refused, zero writes."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-SELF", owner="eng:demo")
    before = _fingerprint(conn, "REQ-SELF")
    approvals_before = _approval_count(conn)

    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-SELF", "CASE-SOD", "eng:demo", "VER-1")

    assert refused.value.code == "self_approval_forbidden"
    assert _fingerprint(conn, "REQ-SELF") == before
    assert _approval_count(conn) == approvals_before
    assert _status(conn, "REQ-SELF") == "DRAFT"


def test_self_approval_is_refused_even_when_the_evidence_is_incomplete(
        tmp_path, sod_on):
    """The SoD guard runs FIRST, so a self-approver learns nothing about evidence.

    A caller who could probe the evidence gate before being told "you may not
    approve" would still learn whether the request would have passed.
    """
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-PROBE", owner="eng:demo", version="")

    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-PROBE", "CASE-SOD", "eng:demo", "VER-1")

    assert refused.value.code == "self_approval_forbidden"


def test_self_rejection_is_refused_too(tmp_path, sod_on):
    """Rejecting your own request is the same bypass wearing another name."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-SELF-REJ", owner="eng:demo")
    before = _fingerprint(conn, "REQ-SELF-REJ")

    with pytest.raises(request.DraftRefused) as refused:
        request.reject_request(conn, "REQ-SELF-REJ", "eng:demo", "自己驳回")

    assert refused.value.code == "self_approval_forbidden"
    assert _fingerprint(conn, "REQ-SELF-REJ") == before
    assert _status(conn, "REQ-SELF-REJ") == "DRAFT"


def test_withdrawal_is_still_allowed_because_it_is_the_applicant_acting(
        tmp_path, sod_on):
    """Withdrawing is the applicant closing their OWN request -- that is its purpose.

    Applying SoD to withdrawal would trap a draft with no way out, so the rule
    is deliberately scoped to DECISIONS (approve / reject).
    """
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-WD", owner="eng:demo")
    request.withdraw_request(conn, "REQ-WD", "eng:demo", "数量填错")
    assert _status(conn, "REQ-WD") == "WITHDRAWN"


# ------------------------- AC2: an independent approver gets past the SoD gate
def test_an_independent_approver_is_not_stopped_by_sod(tmp_path, sod_on):
    """AC2: a different engineer reaches the evidence gate instead of the SoD one.

    The refusal that comes back is about evidence, which proves the identity
    check passed and only the (deliberately minimal) fixture data is missing.
    """
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-OK", owner="tech:demo")

    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-OK", "CASE-SOD", "eng-b:demo", "VER-1")

    assert refused.value.code != "self_approval_forbidden", (
        "an independent approver must never be refused by the SoD rule")


def test_an_independent_approver_can_reject_with_a_reason(tmp_path, sod_on):
    """AC2: rejection by a different engineer succeeds and is fully attributed."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-REJ", owner="tech:demo")

    request.reject_request(conn, "REQ-REJ", "eng-b:demo", "证据不足")

    row = conn.execute(
        "SELECT status, decision_reason, decided_by FROM part_request"
        " WHERE request_id=?", ("REQ-REJ",)).fetchone()
    assert row["status"] == "REJECTED"
    assert row["decision_reason"] == "证据不足"
    assert row["decided_by"] == "eng-b:demo"


def test_both_identities_are_recoverable_from_the_record(tmp_path, sod_on):
    """AC2: applicant and approver are distinct and both persisted."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-AUDIT", owner="tech:demo")
    request.reject_request(conn, "REQ-AUDIT", "eng-b:demo", "版本对不上")

    applicant = conn.execute(
        "SELECT requested_by FROM part_request WHERE request_id=?",
        ("REQ-AUDIT",)).fetchone()["requested_by"]
    decided_by = conn.execute(
        "SELECT decided_by FROM part_request WHERE request_id=?",
        ("REQ-AUDIT",)).fetchone()["decided_by"]
    assert applicant == "tech:demo"
    assert decided_by == "eng-b:demo"
    assert applicant != decided_by


# --------------------------------------- AC3: technicians still cannot decide
def test_a_technician_cannot_approve_even_someone_elses_request(tmp_path, sod_on):
    """AC3: SoD does not widen authority -- tech:demo still has no check:approve."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-TECH", owner="eng:demo")

    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-TECH", "CASE-SOD", "tech:demo", "VER-1")

    assert refused.value.code == "approval_not_authorised"
    assert _status(conn, "REQ-TECH") == "DRAFT"


def test_an_auditor_cannot_decide_anything(tmp_path, sod_on):
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-AUD", owner="tech:demo")

    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-AUD", "CASE-SOD", "auditor:demo", "VER-1")

    assert refused.value.code == "approval_not_authorised"


def test_the_second_engineer_is_a_real_approver_but_the_technician_is_not():
    """The roster is the authority boundary, not the display name."""
    assert "eng-b:demo" in approval.APPROVERS
    assert "eng:demo" in approval.APPROVERS
    assert "tech:demo" not in approval.APPROVERS
    assert "auditor:demo" not in approval.APPROVERS


# -------------------------------- AC4: the default mode is untouched
def test_the_default_mode_still_lets_an_engineer_decide_their_own_draft(
        tmp_path, sod_off):
    """AC4: with PR_REQUIRE_SOD unset, SoD never refuses anything.

    This is the compatibility guarantee: the whole existing suite runs here,
    so the assertion is about the SoD gate specifically -- whatever comes back
    must not be a self-approval refusal.
    """
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-DEMO", owner="eng:demo")

    try:
        approval.approve(conn, "REQ-DEMO", "CASE-SOD", "eng:demo", "VER-1")
    except approval.ApprovalRefused as refused:
        assert refused.code != "self_approval_forbidden"


def test_turning_the_switch_on_mid_flight_takes_effect_immediately(
        tmp_path, monkeypatch):
    """The policy is read per call, not cached at import time."""
    conn, store = _open(tmp_path)
    _seed(conn, "REQ-FLIP", owner="eng:demo")

    monkeypatch.setenv(policy.SOD_ENV, "0")
    try:
        approval.approve(conn, "REQ-FLIP", "CASE-SOD", "eng:demo", "VER-1")
    except approval.ApprovalRefused as refused:
        assert refused.code != "self_approval_forbidden"

    monkeypatch.setenv(policy.SOD_ENV, "1")
    with pytest.raises(approval.ApprovalRefused) as refused:
        approval.approve(conn, "REQ-FLIP", "CASE-SOD", "eng:demo", "VER-1")
    assert refused.value.code == "self_approval_forbidden"
