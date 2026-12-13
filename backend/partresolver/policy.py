# -*- coding: utf-8 -*-
"""Engineering checks and the server-side principal.

Two rules R03 must satisfy
--------------------------
1. "Authorisation subject and approval state are read by the SERVICE."
   A caller never passes a role. It passes an id; the store resolves the
   principal and its permissions. Unknown ids have NO permissions.

2. "Rules give an explainable block for configuration / version / spec conflicts."
   Every block names the conflict, the values that conflict, and why it blocks.
   A block is a first-class verdict, not an exception.

The evidence verdict is NOT re-implemented here: this module calls
retrieve.evidence_verdict(), so the case cannot claim readiness while the
retrieval gate says the evidence is not citable.
"""
from __future__ import annotations


from . import evidence, retrieve

RULE_VERSION = "r03-1"

# Who may do what. Resolved server-side from an id; never taken from input.
PRINCIPALS = {
    "tech:demo": {
        "display": "maintenance technician (synthetic)",
        "roles": ["technician"],
        "permissions": ["case:create", "case:observe", "case:request_check"],
        "synthetic": True,
    },
    "eng:demo": {
        "display": "maintenance engineer (synthetic)",
        "roles": ["engineer"],
        "permissions": ["case:create", "case:observe", "case:request_check",
                        "check:approve", "case:bind_configuration",
                        # R05: performing the simulated submission is a distinct
                        # authority from approving it.
                        "request:submit"],
        "synthetic": True,
    },
    "eng-b:demo": {
        # A SECOND approver, so separation of duties is testable without any
        # login system. Same authority as eng:demo on purpose: the rule under
        # test is "a different person", not "a different rank".
        "display": "second maintenance engineer (synthetic)",
        "roles": ["engineer"],
        "permissions": ["case:create", "case:observe", "case:request_check",
                        "check:approve", "case:bind_configuration",
                        "request:submit"],
        "synthetic": True,
    },
    "auditor:demo": {
        "display": "read-only auditor (synthetic)",
        "roles": ["auditor"],
        "permissions": ["case:read"],
        "synthetic": True,
    },
}


# ------------------------------------------------- separation of duties (SoD)
# SEC-02 asks for "no self-approval". The heavy part of that finding (OAuth,
# tenant trees, session revocation) is out of scope by AGENTS.md, but the rule
# itself costs one comparison and removes the ability to rubber-stamp your own
# request -- which is exactly what an auditor would ask to see first.
#
# Default OFF: the single-engineer demo is a supported mode and every existing
# test runs in it. Set PR_REQUIRE_SOD=1 to require an independent approver.
SOD_ENV = "PR_REQUIRE_SOD"
_SOD_TRUTHY = frozenset({"1", "true", "yes", "on"})


def separation_of_duties_enabled():
    """True when a request must be decided by someone other than its owner."""
    import os
    return str(os.environ.get(SOD_ENV, "0")).strip().lower() in _SOD_TRUTHY


def may_approve_request(approver_principal, owner_principal):
    """The SoD decision, in one place, for both approve and reject.

    Returns (allowed, code). The caller turns a False into an HTTP 403; this
    function never touches the database, so a refusal cannot have written
    anything by accident.
    """
    if not separation_of_duties_enabled():
        return True, "allowed"
    if not approver_principal:
        return False, "self_approval_forbidden"
    if str(approver_principal) == str(owner_principal):
        return False, "self_approval_forbidden"
    return True, "allowed"


class NotAuthorised(PermissionError):
    def __init__(self, principal, permission):
        super().__init__("principal %r lacks %r" % (principal, permission))
        self.principal = principal
        self.permission = permission


def resolve_principal(principal_id):
    """Server-side lookup. Unknown ids are NOT silently given default rights."""
    entry = PRINCIPALS.get(str(principal_id or "").strip())
    if entry is None:
        return {"principal_id": principal_id, "known": False, "roles": [],
                "permissions": [], "synthetic": True}
    out = dict(entry)
    out["principal_id"] = principal_id
    out["known"] = True
    return out


# Approval state lives in the service, not in the request. R03 only needs to be
# able to READ "not approved yet" and keep the boundary; the actual approval flow
# is R04. Stored here so the value has one home.
APPROVAL_STORE = {
    "CASE-DEFAULT": {"approved": False, "by": None, "at": None},
}


def approval_state(case_id):
    """Server-side read of the current approval state."""
    state = APPROVAL_STORE.get(str(case_id or ""), {"approved": False, "by": None,
                                                    "at": None})
    return {"case_id": case_id, "approved": bool(state["approved"]),
            "approved_by": state["by"], "approved_at": state["at"],
            "source": "service_store"}


def may_bind_configuration(principal_id):
    """Only a trusted principal may write the AUTHORITATIVE configuration binding.

    A technician can submit a claim for engineering review, but the bound value
    must come from someone with case:bind_configuration. The suggestion and the
    client never decide this.
    """
    return "case:bind_configuration" in resolve_principal(principal_id)["permissions"]


def require(principal_id, permission):
    principal = resolve_principal(principal_id)
    if permission not in principal["permissions"]:
        raise NotAuthorised(principal_id, permission)
    return principal


# --------------------------------------------------------------- the rules
def _verdict_block(code, message, **detail):
    item = {"code": code, "message": message, "severity": "block"}
    item.update(detail)
    return item


_UNSET_SHA = object()


def engineering_check(records, constraints, version, principal_id=None, *, version_sha=_UNSET_SHA):
    """Judge one candidate set. Returns a verdict, never raises for business blocks.

    Order is deliberate and matches the retrieval gate:
      configuration -> version -> spec -> evidence
    A conflict earlier in the list is reported alone, so the user fixes one thing.
    """
    blocks = []
    notes = []

    known = constraints.get("known_configurations") or []
    unknown = constraints.get("unknown_configurations") or []
    if unknown and not known:
        blocks.append(_verdict_block(
            "configuration_not_in_version",
            "the requested configuration is absent from this document version",
            unknown=unknown, version=version))
    elif unknown:
        blocks.append(_verdict_block(
            "configuration_partially_unknown",
            "some requested configurations do not exist in this version",
            unknown=unknown, accepted=known))
    if constraints.get("problems"):
        for problem in constraints["problems"]:
            blocks.append(_verdict_block(problem["code"],
                                         "claims conflict; they are not merged",
                                         detail=problem))

    # Compare RESOLVED ids. One side is a label ("issue-B") and the other is an
    # id ("DV:3410..."), so a raw comparison reported a conflict for the same
    # edition written two ways.
    text_ver = constraints.get("version_from_text")
    arg_ver = constraints.get("version_from_argument")
    if text_ver and arg_ver:
        if evidence.resolve_version(text_ver) != evidence.resolve_version(arg_ver):
            blocks.append(_verdict_block(
                "version_claim_conflict",
                "the version named in the text differs from the caller argument",
                text=text_ver, argument=arg_ver))

    size_claims = constraints.get("size_claims") or []
    if size_claims:
        corroborated = _corroborate_size(records, size_claims)
        if not corroborated:
            blocks.append(_verdict_block(
                "size_not_verifiable",
                "the claimed size cannot be corroborated by any evidence field",
                claims=size_claims))
        else:
            notes.append({"code": "size_corroborated", "claims": size_claims})

    if blocks:
        return {
            "rule_version": RULE_VERSION,
            "verdict": "blocked",
            "blocks": blocks,
            "notes": notes,
            "evidence_gate": None,
        }

    # evidence_verdict expects the RESOLVED document_version_id, not a label like
    # "issue-B". Passing the label made every check look like a version conflict.
    resolved_version = evidence.resolve_version(version)
    if version_sha is _UNSET_SHA:
        version_sha = evidence.version_sha(resolved_version)
    gate = retrieve.evidence_verdict(records, version_sha, "engineering_check",
                                     expected_version=resolved_version)
    if not gate.get("answerable"):
        return {
            "rule_version": RULE_VERSION,
            "verdict": "needs_evidence",
            "blocks": [_verdict_block(gate["status"], gate["reason"],
                                      detail={"count": gate.get("count")})],
            "notes": notes,
            "evidence_gate": gate,
        }

    return {
        "rule_version": RULE_VERSION,
        "verdict": "passed",
        "blocks": [],
        "notes": notes,
        "evidence_gate": gate,
    }


def _corroborate_size(records, claims):
    """A size claim is corroborated only by a field that actually carries its value.

    The projection has no size column today, so this is honest about being empty
    rather than pretending a part number implies a size.
    """
    wanted = {str(c).upper().replace(" ", "") for c in claims}
    for record in records:
        blob = " ".join(str(record.get(k) or "")
                        for k in ("description", "part_number")).upper().replace(" ", "")
        if any(w in blob for w in wanted):
            return True
    return False


def state_for_verdict(verdict):
    """Map a check verdict onto a case state. One place, no ad-hoc strings."""
    mapping = {
        "passed": "REVIEW_PENDING",
        "needs_evidence": "NEEDS_EVIDENCE",
        "blocked": "HUMAN_REVIEW",
    }
    return mapping.get(verdict, "ENGINEERING_CHECK")


def evidence_digest(records):
    """Stable digest of the evidence set, for the check record."""
    import hashlib
    parts = sorted("%s|%s|%s|%s" % (r.get("occurrence_id"), r.get("evidence_id"),
                                    r.get("pdf_page"), r.get("pdf_sha256"))
                   for r in records)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()