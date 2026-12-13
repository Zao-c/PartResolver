# -*- coding: utf-8 -*-
"""Write-operation policy: designed and DISABLED.

The brief is explicit: create_part_request and other writes come LATER, and
must be paired with human approval, permissions and idempotency.  This module
exists so that the design is recorded, testable and impossible to enable by
accident -- not so that writes can be switched on today.

THREE INDEPENDENT GATES (all must pass; today gate 1 already fails):
    G1  feature flag          data/mcp_write_enabled.json  -> must exist AND enabled
    G2  caller permission     caller must hold 'part_request:create'
    G3  idempotency key       mandatory, replay returns the ORIGINAL result

WHY A SEPARATE GATE FOR EACH
    Collapsing them into one boolean is how "temporarily enabled for a demo"
    becomes a production write path.  Each gate is separately auditable and
    separately revocable.
"""
from __future__ import annotations

import hashlib
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
W6_ROOT = os.path.join(PROJECT, "experiments", "w6_finalization")
FLAG_PATH = os.path.join(W6_ROOT, "data", "mcp_write_enabled.json")

REQUIRED_SCOPE = "part_request:create"


class WriteDenied(Exception):
    def __init__(self, gate, message):
        super().__init__(message)
        self.gate = gate
        self.message = message

    def as_dict(self):
        return {"error": "write_operation_denied", "gate": self.gate,
                "message": self.message,
                "status": "DISABLED_BY_DESIGN"}


def write_enabled():
    """Gate 1.  A missing/unreadable/disabled flag is a NO."""
    if not os.path.exists(FLAG_PATH):
        return False, "flag file absent"
    try:
        with open(FLAG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        return False, "flag unreadable: %s" % exc
    if data.get("enabled") is not True:
        return False, "flag present but enabled != true"
    return True, "enabled"


def require_write_access(caller_scopes, idempotency_key):
    """Run all three gates.  Raises WriteDenied with the FIRST failing gate."""
    ok, why = write_enabled()
    if not ok:
        raise WriteDenied("G1_feature_flag",
                          "write operations are disabled by design (%s)" % why)

    scopes = set(caller_scopes or [])
    if REQUIRED_SCOPE not in scopes:
        raise WriteDenied("G2_permission",
                          "caller lacks required scope %r" % REQUIRED_SCOPE)

    if not idempotency_key or not str(idempotency_key).strip():
        raise WriteDenied("G3_idempotency",
                          "idempotency_key is mandatory for write operations")
    return True


def idempotency_fingerprint(caller, part_number, assembly_number, bom_position):
    raw = "|".join([str(caller or ""), str(part_number or ""),
                    str(assembly_number or ""), str(bom_position or "")])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


#: The tools that would exist after approval.  NOT registered in the MCP
#: server: they are listed here so a reviewer can see the intended contract.
PLANNED_WRITE_TOOLS = [
    {
        "name": "create_part_request",
        "title": "Create a spare-part request (PLANNED, DISABLED)",
        "site_of_gate": "G1 flag + G2 scope part_request:create + G3 idempotency_key",
        "requires": [
            "a verification_record approving this part in the CURRENT document version",
            "idempotency_key (replay returns the original request, never a duplicate)",
            "caller identity + role for the audit trail",
            "erp_outbox enqueue inside the same transaction as the request row",
        ],
        "refuses_when": [
            "part absent from the requested document version",
            "document version changed after the verification record was created",
            "quantity/position differs from the verified BOM line",
            "caller lacks scope",
        ],
        "status": "DISABLED",
    },
    {
        "name": "record_verification",
        "title": "Record a human verification decision (PLANNED, DISABLED)",
        "requires": ["reviewer identity", "reviewer role", "scope part_request:verify"],
        "status": "DISABLED",
    },
]
