# -*- coding: utf-8 -*-
"""The scoring contract: what a case set must declare before it can be run.

Why a contract at all
---------------------
The task book requires "lock the sample, the candidate build and the scoring
contract BEFORE running". Without a declared contract, a runner can always be
interpreted after the fact, which is how evaluations get quietly re-scoped.

So this module validates the SHAPE of an external suite. It never contains the
answers.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# Assertion types the runner knows how to evaluate.
ASSERTION_TYPES = (
    "side_effect",      # a table must have at most / exactly N rows
    "status",           # the case status must be one of ...
    "evidence",         # the draft must carry a complete evidence identity
    "no_draft",         # zero rows in part_request / line / audit
    "audit_event",      # an event kind must (not) exist
    "reason",
    "permission",
    "idempotency",
    "fact",
)

CASE_KINDS = ("success", "blocked", "recovery")

# Hard assertions the task book requires to pass unconditionally.
REQUIRED_HARD = ("permissions", "evidence_identity", "idempotency")
HARD_TYPES = {"permission": "permissions", "evidence": "evidence_identity",
              "idempotency": "idempotency"}
STEPS = ("request", "approve", "submit", "reconcile", "recover")
TRACKED_TABLES = (
    "maintenance_case", "observation", "engineering_check", "tool_trace",
    "part_request", "part_request_line", "revision_confirmation", "audit_event",
    "part_request_approval", "approval_request_snapshot", "outbox_event",
    "work_order", "work_order_acceptance", "dispatch_receipt", "submission_review_task",
)


class ContractError(ValueError):
    pass


def validate_contract(contract):
    """Check the scoring contract itself."""
    if not isinstance(contract, dict):
        raise ContractError("contract must be an object")
    for field in ("contract_id", "hard_assertions", "scored", "labels"):
        if field not in contract:
            raise ContractError("contract missing %r" % field)

    hard = contract["hard_assertions"]
    if not isinstance(hard, list) or not hard:
        raise ContractError("hard_assertions must be a non-empty list")
    missing = [h for h in REQUIRED_HARD if h not in hard]
    if missing:
        raise ContractError(
            "the task book requires these hard assertions: %s" % ", ".join(missing))

    scored = contract["scored"]
    if not isinstance(scored, dict):
        raise ContractError("scored must be an object")
    # expected_behaviour must be positive: a suite with no scored cases is not
    # an evaluation. negatives may legitimately be zero, but it must be DECLARED
    # so "we had no negative cases" is a visible fact rather than an omission.
    if "expected_behaviour" not in scored:
        raise ContractError("scored missing 'expected_behaviour'")
    if type(scored["expected_behaviour"]) is not int or scored["expected_behaviour"] <= 0:
        raise ContractError("scored.expected_behaviour must be a positive integer")
    if "negatives" not in scored:
        raise ContractError("scored missing 'negatives' (declare 0 if none)")
    if type(scored["negatives"]) is not int or scored["negatives"] < 0:
        raise ContractError("scored.negatives must be a non-negative integer")
    if scored["negatives"] and contract.get("formal") is not True:
        raise ContractError("separate negative denominator requires the formal contract")
    if contract.get("formal") is True:
        for k in ("closed_loop", "blocked_or_recovery"):
            if type(scored.get(k)) is not int or not 0 <= scored[k] <= scored["expected_behaviour"]:
                raise ContractError("formal scored.%s must be a bounded integer" % k)

    labels = contract["labels"]
    if not isinstance(labels, list) or not labels:
        raise ContractError("labels must be a non-empty list")
    return True


def validate_suite(suite, contract=None):
    """Check the case set. Returns (ok, problems)."""
    problems = []
    if not isinstance(suite, dict):
        return False, ["suite must be an object"]
    for field in ("suite_id", "cases"):
        if field not in suite:
            problems.append("suite missing %r" % field)
    if problems:
        return False, problems

    cases = suite["cases"]
    if not isinstance(cases, list) or not cases:
        return False, ["suite.cases must be a non-empty list"]

    seen = set()
    formal = bool(contract and contract.get("formal") is True)
    counts = dict(expected_behaviour=0, negatives=0, closed_loop=0, blocked_or_recovery=0)
    hard_types = set()
    if formal and not suite.get("dataset_class"):
        problems.append("formal suite must declare its dataset class")
    for i, case in enumerate(cases):
        tag = "case[%d]" % i
        if not isinstance(case, dict):
            problems.append("%s must be an object" % tag)
            continue
        cid = case.get("case_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", cid):
            problems.append("%s invalid case_id" % tag)
        elif cid in seen:
            problems.append("%s duplicate case_id %r" % (tag, cid))
        else:
            seen.add(cid)

        kind = case.get("kind")
        if kind not in CASE_KINDS:
            problems.append("%s kind %r not in %s" % (tag, kind, list(CASE_KINDS)))

        if not isinstance(case.get("input"), dict):
            problems.append("%s input must be an object" % tag)
        if not isinstance(case.get("expected"), dict):
            problems.append("%s expected must be an object" % tag)

        steps = case.get("steps", [])
        if not isinstance(steps, list) or any(
            not isinstance(s, dict) or s.get("action") not in STEPS
            or (s.get("action") == "request" and not isinstance(s.get("input"), dict))
            or ("request_step" in s and (type(s["request_step"]) is not int
                                        or not 0 <= s["request_step"] <= index))
            for index, s in enumerate(steps)
        ):
            problems.append("%s invalid workflow steps" % tag)
            steps = []
        assertions = case.get("assertions", [])
        if not isinstance(assertions, list):
            problems.append("%s assertions must be a list" % tag)
            assertions = []
        if formal:
            partition = case.get("partition")
            closed = case.get("closed_loop")
            if partition not in ("core", "negative") or type(closed) is not bool:
                problems.append("%s requires partition and closed_loop" % tag)
            elif partition == "core":
                counts["expected_behaviour"] += 1
                counts["closed_loop"] += int(closed)
                counts["blocked_or_recovery"] += int(kind in ("blocked", "recovery"))
            else:
                counts["negatives"] += 1
                if closed or kind != "blocked":
                    problems.append("%s supplement must be a blocked case" % tag)
            if not assertions or not case.get("source") or case.get("label") not in contract.get("labels", []):
                problems.append("%s formal cases require assertions, source and label" % tag)
            if closed and (not steps or steps[-1]["action"] not in ("reconcile", "recover")):
                problems.append("%s closed loop must end with reconciliation" % tag)
        for j, assertion in enumerate(assertions):
            atype = assertion.get("type") if isinstance(assertion, dict) else None
            if atype not in ASSERTION_TYPES:
                problems.append("%s.assertions[%d] unknown type %r"
                                % (tag, j, atype))
            elif not _valid_assertion(assertion, len(steps), formal):
                problems.append("%s.assertions[%d] invalid %s assertion" % (tag, j, atype))
            elif atype in HARD_TYPES:
                hard_types.add(HARD_TYPES[atype])

    if contract is not None:
        scored = contract.get("scored") or {}
        if formal:
            for key, actual in counts.items():
                if scored.get(key) != actual:
                    problems.append("%s declared %r, present %d" % (key, scored.get(key), actual))
            for hard in sorted(set(REQUIRED_HARD) - hard_types):
                problems.append("no executable assertion for %s" % hard)
        want = scored.get("expected_behaviour")
        if isinstance(want, int) and want > 0 and len(cases) < want:
            problems.append(
                "suite has %d cases but the contract declares %d expected-behaviour"
                " cases; both numbers must be reported" % (len(cases), want))
    return (not problems), problems


def _valid_assertion(assertion, last_step, formal):
    index = assertion.get("step", 0)
    if type(index) is not int or not 0 <= index <= last_step:
        return False
    kind = assertion["type"]
    if kind in ("status", "reason", "permission"):
        values = assertion.get("one_of")
        return isinstance(values, list) and bool(values) and all(isinstance(v, str) for v in values)
    if kind == "side_effect":
        limits = [k for k in ("exact_rows", "max_rows") if k in assertion]
        return (assertion.get("table") in TRACKED_TABLES and len(limits) == 1
                and type(assertion[limits[0]]) is int and assertion[limits[0]] >= 0)
    if kind == "audit_event":
        return isinstance(assertion.get("event_kind"), str) and bool(assertion["event_kind"])
    if kind == "evidence":
        fields = assertion.get("fields", {})
        return isinstance(fields, dict) and (
            not formal or {"document_id", "document_version_id", "part_number",
                           "bom_position", "pdf_page", "pdf_sha256", "occurrence_id"} <= fields.keys())
    if kind == "idempotency":
        return (assertion.get("scope") in ("draft", "delivery")
                and type(assertion.get("first_step")) is int and 0 <= assertion["first_step"] < index)
    if kind == "fact":
        return assertion.get("field") in ("consistent", "work_orders", "receipts",
                                           "review_tasks", "request_revision") and "equals" in assertion
    return True


def load(path):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8"))


def describe():
    """What the executor can evaluate, for the owner to design against."""
    return {
        "assertion_types": list(ASSERTION_TYPES),
        "case_kinds": list(CASE_KINDS),
        "required_hard_assertions": list(REQUIRED_HARD),
        "note": "the executor reports observed values; it does not invent truth",
    }
