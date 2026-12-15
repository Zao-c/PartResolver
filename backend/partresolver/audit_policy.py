"""Issue codes and configurable procurement audit thresholds."""
from __future__ import annotations

from . import audit_workbook_input as workbook_input


# --------------------------------------------------------------- issue codes
PART_NOT_FOUND = "PART_NOT_FOUND"
PART_TYPO = "PART_TYPO"
ISSUE_OUTDATED = "ISSUE_OUTDATED"
QTY_EXCEEDS_BOM = "QTY_EXCEEDS_BOM"
SPEC_MISMATCH = "SPEC_MISMATCH"

ISSUE_CODES = (PART_NOT_FOUND, PART_TYPO, ISSUE_OUTDATED, QTY_EXCEEDS_BOM, SPEC_MISMATCH)

# ------------------------------------------------------------------- policy
DEFAULT_POLICY = {
    # PART_TYPO: minimum length-normalized OSA similarity and search limits.
    "typo_min_similarity": 0.86,
    "typo_top_k": 5,
    "typo_max_length_difference": 2,
    # A typo citation may only point at a candidate that sits in the SAME
    # assembly the workbook line names. Pointing at a similar part in an
    # unrelated assembly is how a reviewer gets misled, so cross-assembly
    # citation is refused and the finding becomes an honest "no counterpart".
    "typo_requires_same_assembly": True,
    # SPEC_MISMATCH: token Dice similarity between the written description and
    # the catalogue description.
    "description_min_similarity": 0.55,
    # SPEC_MISMATCH: two descriptions that share dimensions and most words can
    # still name mutually exclusive part categories ("O型圈" vs "垫片"). When
    # both sides resolve to exactly ONE category and the categories differ, the
    # line is a mismatch regardless of similarity. Set False to fall back to
    # the pure similarity+measurement rule.
    "category_conflict_is_mismatch": True,
    # QTY_EXCEEDS_BOM: requested > bom_quantity * factor + slack.
    "qty_tolerance_factor": 1.0,
    "qty_absolute_slack": 0.0,
    # Which lifecycle_state counts as the authoritative issue. Read from data;
    # this tuple only says which label means "in force".
    "current_lifecycle_states": ("active",),
    # ISSUE_OUTDATED: a part that physically changed between issues (quantity or
    # description) is riskier than a plain issue rollover, so it escalates.
    "issue_outdated_escalates_on_change": True,
    "issue_outdated_escalated_severity": "high",
    # Workbook reading.
    "header_scan_rows": 12,
    "max_rows": 5000,
    "max_upload_bytes": 20 * 1024 * 1024,
    # A part number must contain a digit; otherwise the row is a header or a
    # footer ("合计", "TOTAL") and is skipped rather than reported missing.
    "require_digit_in_part_number": True,
    # Dirty data: part_number_raw carries an A/B prefix on 348 real rows. The
    # prefix set is DERIVED from the data, never listed here.
    "strip_raw_prefixes": True,
    # Trace text kept for the reviewer.
    "trace_text_chars": 240,
    "severity": {
        PART_NOT_FOUND: "high",
        PART_TYPO: "high",
        ISSUE_OUTDATED: "medium",
        QTY_EXCEEDS_BOM: "medium",
        SPEC_MISMATCH: "medium",
    },
}


def resolve_policy(policy=None):
    """Resolve an offline policy with strict types and finite bounded values."""
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("audit policy must be a mapping")
    merged = dict(DEFAULT_POLICY)
    merged["severity"] = dict(DEFAULT_POLICY["severity"])
    severities = {"low", "medium", "high", "critical"}
    for key, value in (policy or {}).items():
        if key not in merged:
            raise ValueError("unknown audit policy key: %r" % (key,))
        if key == "severity":
            if not isinstance(value, dict):
                raise ValueError("severity must be a mapping")
            if set(value) - set(ISSUE_CODES):
                raise ValueError("unknown severity code")
            if any(not isinstance(v, str) or v not in severities for v in value.values()):
                raise ValueError("severity values must be low, medium, high or critical")
            merged["severity"].update(value)
        else:
            merged[key] = value
    for key in ("typo_requires_same_assembly", "category_conflict_is_mismatch",
                "issue_outdated_escalates_on_change", "require_digit_in_part_number", "strip_raw_prefixes"):
        if type(merged[key]) is not bool:
            raise ValueError("%s must be a bool" % key)
    for key in ("typo_min_similarity", "description_min_similarity"):
        value = merged[key]
        if type(value) not in (int, float) or not 0 < value <= 1:
            raise ValueError("%s must be in (0, 1]" % key)
    for key, lower, upper in (
        ("typo_top_k", 1, 100), ("typo_max_length_difference", 0, 16),
        ("header_scan_rows", 1, 100), ("max_rows", 1, workbook_input.MAX_AUDIT_ROWS),
        ("max_upload_bytes", 1, workbook_input.MAX_ARCHIVE_BYTES),
        ("trace_text_chars", 0, workbook_input.MAX_FIELD_CHARS),
    ):
        value = merged[key]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError("%s must be an integer in [%d, %d]" % (key, lower, upper))
    for key, lower, upper in (("qty_tolerance_factor", 1, 1_000_000),
                              ("qty_absolute_slack", 0, 1_000_000_000)):
        value = merged[key]
        if type(value) not in (int, float) or not lower <= value <= upper:
            raise ValueError("%s must be a finite number in [%s, %s]" % (key, lower, upper))
    states = merged["current_lifecycle_states"]
    if not isinstance(states, (list, tuple)) or not states or any(
            not isinstance(state, str) or not state.strip() for state in states):
        raise ValueError("current_lifecycle_states must be a nonempty sequence of labels")
    merged["current_lifecycle_states"] = tuple(states)
    escalation = merged["issue_outdated_escalated_severity"]
    if not isinstance(escalation, str) or escalation not in severities:
        raise ValueError("issue_outdated_escalated_severity must be a valid severity")
    return merged
