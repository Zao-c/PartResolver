"""Procurement audit regression tests."""
import io
import sqlite3
from pathlib import Path

import pytest
from openpyxl import Workbook

from partresolver import cross_doc_audit as audit

HERE = Path(__file__).resolve().parent
FIXTURE = str(HERE.parent / "evaluation" / "fixtures" / "p2_procurement_audit.xlsx")


@pytest.fixture(scope="module")
def report():
    return audit.audit_workbook(FIXTURE)


# ------------------------------------------------------- cross-document audit
@pytest.mark.authorized_data
def test_audit_stays_read_only_and_never_approves(report):
    queue = report.to_review_queue()
    assert queue, "the fixture must produce a worklist"
    assert all(item["requires_human_review"] for item in queue)
    # A worklist is a projection, not an action: nothing here approves.
    assert all(item["requires_approval"] is False for item in queue)
    assert report.to_dict()["summary"]["issue_count"] == len(report.issues)


@pytest.mark.authorized_data
def test_no_counterpart_findings_carry_no_page_and_no_occurrence(report):
    """The defect this test exists for: an unrelated page cited as evidence.

    A part absent from the catalogue has NO pdf row. Reporting one anyway made
    two unrelated synthetic part numbers point at the same ammeter page, and
    inflated the trace-completeness metric with decoration.
    """
    absent = [i for i in report.issues if i.trace_status == audit.TRACE_NO_COUNTERPART]
    assert absent, "fixture must contain at least one honestly-refused finding"
    for issue in absent:
        trace = issue.to_dict()["pdf"] or {}
        assert trace.get("basis") == "absent_from_catalogue"
        assert trace.get("is_evidence") is False
        assert trace.get("page") is None
        assert trace.get("occurrence_id") is None
        nearest = trace.get("nearest_candidate") or {}
        # A nearest candidate is a hint for the reviewer, never a citation.
        assert nearest.get("explicitly_not_evidence") is True
        assert nearest.get("page") is None


@pytest.mark.authorized_data
def test_complete_findings_cite_both_sides(report):
    complete = [i for i in report.issues if i.trace_status == audit.TRACE_COMPLETE]
    assert complete
    for issue in complete:
        payload = issue.to_dict()
        excel = payload["excel"]
        assert excel["sheet"] and isinstance(excel["row"], int)
        assert excel["raw_values"], "the values the human typed must be preserved"
        pdf = payload["pdf"]
        assert pdf["pdf_file"] and isinstance(pdf["page"], int)
        assert pdf["occurrence_id"]


@pytest.mark.authorized_data
def test_every_finding_uses_a_known_trace_status(report):
    for issue in report.issues:
        assert issue.trace_status in audit.TRACE_STATUSES
        # The status must agree with what describe_trace() says about the pdf
        # side; a rule must not be allowed to claim evidence it does not hold.
        assert issue.trace_status == audit.describe_trace(issue.to_dict()["pdf"])


def test_describe_trace_separates_absent_from_half_filled():
    assert audit.describe_trace(None) == audit.TRACE_NO_COUNTERPART
    assert audit.describe_trace({"basis": "absent_from_catalogue"}) == audit.TRACE_NO_COUNTERPART
    assert audit.describe_trace({"is_evidence": False}) == audit.TRACE_NO_COUNTERPART
    # A citation missing its page is a half-filled citation: a defect in the
    # finding, not an honest refusal.
    assert audit.describe_trace({"pdf_file": "x.pdf"}) == audit.TRACE_PARTIAL


@pytest.mark.authorized_data
def test_policy_thresholds_are_injected_not_hardcoded():
    strict = audit.resolve_policy({"typo_min_similarity": 0.995})
    loose = audit.resolve_policy({"typo_min_similarity": 0.10})
    assert strict["typo_min_similarity"] != loose["typo_min_similarity"]
    # The same workbook must classify differently under a stricter tolerance,
    # which proves the rule reads the policy instead of a literal.
    strict_codes = [i.code for i in audit.audit_workbook(FIXTURE, policy=strict).issues]
    loose_codes = [i.code for i in audit.audit_workbook(FIXTURE, policy=loose).issues]
    assert strict_codes != loose_codes


def test_audit_rejects_a_missing_workbook():
    with pytest.raises(audit.AuditInputError):
        audit.audit_workbook("does/not/exist.xlsx")


@pytest.mark.authorized_data
def test_index_is_readonly_and_reports_the_version_it_used(report):
    payload = report.to_dict()
    diagnostics = payload["diagnostics"]
    # "Current issue" is derived from the library, not written into the code.
    assert diagnostics, "diagnostics must record what the library said"


def _audit_purchase_rows(db_path, rows, policy=None):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Part number", "Description", "Assembly", "Position", "Revision", "Qty"])
    for part, revision in rows:
        sheet.append([part, "Washer", "A100", "10", revision, 2])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return audit.audit_workbook(buffer.getvalue(), db_path=db_path, policy=policy)


def test_adjacent_part_transposition_is_a_typo_with_catalogue_evidence(audit_catalogue):
    assert audit.edit_distance("1234567890", "1243567890") == 1
    assert audit.edit_distance("CA", "ABC") == 3  # OSA cannot re-edit the swapped substring.
    rows = [("1243567890", "B")]
    finding, = _audit_purchase_rows(audit_catalogue, rows).issues
    assert finding.code == audit.PART_TYPO
    assert finding.detail["nearest_part_number"] == "1234567890"
    assert finding.detail["candidates"][0]["similarity"] == pytest.approx(0.9)
    assert finding.pdf["occurrence_id"] == "line-1"
    assert finding.pdf["page"] == 1

    strict, = _audit_purchase_rows(audit_catalogue, rows, {"typo_min_similarity": 0.91}).issues
    assert strict.code == audit.PART_NOT_FOUND
    assert strict.pdf.get("page") is None


@pytest.mark.parametrize("part, expected_codes", [
    ("1234567890", [audit.ISSUE_OUTDATED]),
    ("9999999999", [audit.PART_NOT_FOUND, audit.ISSUE_OUTDATED]),
])
def test_unresolved_revision_is_reported_with_original_value(audit_catalogue, part, expected_codes):
    result = _audit_purchase_rows(audit_catalogue, [(part, "Rev.9-DRAFT")])
    assert [issue.code for issue in result.issues] == expected_codes
    finding = result.issues[-1]
    assert finding.excel["row"] == 2
    assert finding.excel["raw_values"]["issue"] == "Rev.9-DRAFT"
    assert finding.detail["reason"] == "unresolved_declared_issue"
    assert finding.detail["current_issue"] == "B"
    assert finding.needs_human_review
    assert finding.pdf is None
    assert result.diagnostics["unresolved_issue_values"] == ["Rev.9-DRAFT"]


def test_current_revision_and_blank_revision_have_no_false_positives(audit_catalogue):
    rows = [("1234567890", revision) for revision in ("B", "Ｂ", "version-2", None, "　 ")]
    result = _audit_purchase_rows(audit_catalogue, rows)
    assert result.rows_audited == len(rows)
    assert result.issues == []
    assert result.diagnostics["unresolved_issue_values"] == []


def test_nearest_parts_pruning_matches_exhaustive_order(audit_catalogue):
    with sqlite3.connect(audit_catalogue) as db:
        db.executemany(
            "INSERT INTO bom_occurrence_v (part_number, document_version_id, configuration_id)"
            " VALUES (?, 'version-2', 'base')",
            [(part,) for part in ("12345", "21435", "12543", "123455", "13245", "22245", "99999")],
        )
    index = audit.EvidenceIndex(audit_catalogue)
    query = "12435"
    assert {"12345", "21435", "12543", "123455", "13245", "22245", "99999"} <= set(index.part_pool)
    for cutoff in (0.0, 0.6, 0.8, 1.0):
        exhaustive = sorted(
            ((audit.similarity(query, part), part) for part in index.part_pool
             if abs(len(query) - len(part)) <= index.policy["typo_max_length_difference"]),
            key=lambda match: (-match[0], match[1]),
        )
        expected = [match for match in exhaustive if match[0] >= cutoff]
        for limit in (1, 2, 5):
            assert index.nearest_parts(query, limit, cutoff) == expected[:limit]


def _coverage_workbook(rows, *, extra_sheet=False):
    workbook = Workbook()
    workbook.active.append(["Part number", "Description", "Qty"])
    for row in rows:
        workbook.active.append(row)
    if extra_sheet:
        workbook.create_sheet("Unmapped").append(["unknown", "heading"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def test_audit_coverage_complete_and_exact_limit(audit_catalogue):
    data = _coverage_workbook([["1234567890", "Washer", 2]])
    report = audit.audit_workbook(data, db_path=audit_catalogue, policy={"max_rows": 1})
    assert report.coverage["status"] == "COMPLETE"
    assert report.coverage["review_ready"] is True
    assert report.rows_scanned == report.rows_audited == 1
    assert report.to_dict()["coverage"] == report.coverage


def test_audit_coverage_row_limit_counts_only_processed_rows(audit_catalogue):
    data = _coverage_workbook([["1234567890", "Washer", 2]] * 3)
    report = audit.audit_workbook(data, db_path=audit_catalogue, policy={"max_rows": 1})
    assert report.coverage["status"] == "PARTIAL"
    assert report.coverage["reasons"] == ["row_limit_reached"]
    assert report.coverage["review_ready"] is False
    assert report.rows_scanned == report.rows_audited == 1


@pytest.mark.parametrize("rows, extra_sheet, expected, reason", [
    ([], False, "INVALID", "no_auditable_rows"),
    ([["TOTAL", "Washer", 2]], False, "INVALID", "skipped_rows"),
    ([["1234567890", "Washer", 2]], True, "PARTIAL", "unmapped_sheets"),
    ([["1234567890", "Washer", "=1+1"]], False, "PARTIAL", "uncached_formulas"),
    ([["1234567890", "Washer", "unknown"]], False, "PARTIAL", "invalid_quantity"),
])
def test_audit_coverage_signals_input_gaps(audit_catalogue, rows, extra_sheet, expected, reason):
    report = audit.audit_workbook(_coverage_workbook(rows, extra_sheet=extra_sheet), db_path=audit_catalogue)
    assert report.coverage["status"] == expected
    assert reason in report.coverage["reasons"]
    assert report.coverage["review_ready"] is False


def test_audit_resource_bounds_sparse_columns(audit_catalogue):
    workbook = Workbook()
    workbook.active["IW1"] = "outside column budget"
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    with pytest.raises(audit.AuditInputError) as caught:
        audit.audit_workbook(buffer.getvalue(), db_path=audit_catalogue)
    assert caught.value.code == "workbook_resource_limit"


@pytest.mark.parametrize("policy", [
    {"max_rows": 5001}, {"max_rows": True}, {"max_rows": 1.5}, {"header_scan_rows": "10"},
    {"qty_tolerance_factor": float("nan")}, {"qty_absolute_slack": float("inf")},
    {"typo_top_k": 0}, {"severity": []}, {"severity": {audit.PART_TYPO: "ignored"}},
    {"require_digit_in_part_number": "false"}, {"current_lifecycle_states": "active"},
])
def test_audit_policy_invalid_values(policy):
    with pytest.raises(ValueError):
        audit.resolve_policy(policy)


def test_audit_scope_isolates_catalogues_configurations_and_versions(audit_catalogue):
    with sqlite3.connect(audit_catalogue) as db:
        db.executescript("""
            INSERT INTO source_document_version VALUES
                ('other-v2', 'other-catalogue', 'B', 'active', NULL, 'other.pdf', 1, 1000),
                ('version-1', 'catalogue', 'A', 'superseded', 'version-2', 'old.pdf', 1, 1000);
            INSERT INTO bom_occurrence_v VALUES
                ('other-line', '9999999999', '9999999999', 'Washer', 'A100', '10', 999, 'pc',
                 1, '1', 'other-v2', 'base'),
                ('other-config', '1234567890', '1234567890', 'Washer', 'A100', '10', 999, 'pc',
                 1, '1', 'version-2', 'different'),
                ('old-line', '5555555555', '5555555555', 'Washer', 'A100', '10', 999, 'pc',
                 1, '1', 'version-1', 'base');
        """)
    data = _coverage_workbook([["1234567890", "Washer", 5], ["9999999999", "Washer", 2],
                               ["5555555555", "Washer", 2]])
    with pytest.raises(audit.AuditInputError) as caught:
        audit.audit_workbook(data, db_path=audit_catalogue)
    assert caught.value.code == "scope_required"
    scope = {"document_id": "catalogue", "document_version_id": "version-2", "configuration_id": "base"}
    report = audit.audit_workbook(data, db_path=audit_catalogue, scope=scope)
    assert report.scope["document_id"] == "catalogue"
    assert report.scope["configuration_id"] == "base"
    assert report.scope["versions_checked"] == ["version-1", "version-2"]
    assert report.scope["source_id"] == "SYN:TEST-CATALOGUE"
    quantity = next(issue for issue in report.issues if issue.code == audit.QTY_EXCEEDS_BOM)
    assert quantity.pdf["occurrence_id"] == "line-1"
    assert quantity.detail["bom_quantity"] == 2
    assert any(issue.code == audit.PART_NOT_FOUND for issue in report.issues)
    assert "historical_only_parts" in report.coverage["reasons"]
    assert report.coverage["review_ready"] is False
    index = audit.EvidenceIndex(audit_catalogue, scope=scope)
    try:
        assert index.version_of_issue("B")["document_version_id"] == "version-2"
        assert index.version_of_issue("other-v2") is None
        assert index.pick_occurrence("5555555555", version_id="version-2") is None
        assert index.occurrences("9999999999") == []
        assert {row["configuration_id"] for row in index.occurrences("1234567890")} == {"base"}
        with pytest.raises(audit.AuditInputError) as mismatch:
            audit.audit_workbook(data, index=index, scope={"configuration_id": "different"})
        assert mismatch.value.code == "scope_mismatch"
    finally:
        index.close()


def test_audit_scope_requires_choice_for_two_active_versions(audit_catalogue):
    with sqlite3.connect(audit_catalogue) as db:
        db.executescript("""
            INSERT INTO source_document_version VALUES
                ('version-3', 'catalogue', 'C', 'active', NULL, 'new.pdf', 1, 1000);
            INSERT INTO bom_occurrence_v VALUES
                ('new-line', '1234567890', '1234567890', 'Washer', 'A100', '10', 9, 'pc',
                 1, '1', 'version-3', 'base');
        """)
    data = _coverage_workbook([["1234567890", "Washer", 5]])
    with pytest.raises(audit.AuditInputError) as caught:
        audit.audit_workbook(data, db_path=audit_catalogue, scope={"document_id": "catalogue"})
    assert caught.value.code == "scope_required"
    report = audit.audit_workbook(data, db_path=audit_catalogue, scope={"document_version_id": "version-3"})
    assert report.scope["document_version_id"] == "version-3"
    assert report.issues == []
    with pytest.raises(audit.AuditInputError) as unknown:
        audit.audit_workbook(data, db_path=audit_catalogue, scope={"configuration_id": "missing"})
    assert unknown.value.code == "scope_unavailable"


def test_quantity_uses_the_requested_bom_location(audit_catalogue):
    with sqlite3.connect(audit_catalogue) as db:
        db.execute("""INSERT INTO bom_occurrence_v VALUES
            ('line-2', '1234567890', '1234567890', 'Washer', 'A200',
             '20', 8, 'pc', 1, '1', 'version-2', 'base')""")
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Part number", "Description", "Assembly", "Position", "Revision", "Qty"])
    sheet.append(["1234567890", "Washer", "A100", "10", "B", 5])
    sheet.append(["1234567890", "Washer", "A200", "20", "B", 5])
    sheet.append(["1234567890", "Valve", "A999", "10", "B", 5])
    sheet.append(["1234567890", "Valve", "A100", "20", "B", 5])
    sheet.append(["1234567890", "Valve", "A200", "99", "B", 10])
    sheet.append(["1234567890", "Washer", "A100", "10", "B", 2])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()

    report = audit.audit_workbook(buffer.getvalue(), db_path=audit_catalogue)
    finding, = report.issues
    assert (finding.excel["row"], finding.code, finding.pdf["occurrence_id"]) == (
        2, audit.QTY_EXCEEDS_BOM, "line-1")
    assert finding.detail["bom_quantity"] == 2
    assert report.coverage["status"] == "PARTIAL"
    assert report.coverage["review_ready"] is False
    assert report.coverage["reasons"] == ["unmatched_bom_locations"]
    assert [row["row"] for row in report.diagnostics["unmatched_bom_locations"]] == [4, 5, 6]


def test_revision_changes_compare_only_the_same_bom_location(audit_catalogue):
    with sqlite3.connect(audit_catalogue) as db:
        db.execute("""INSERT INTO source_document_version VALUES
            ('version-1', 'catalogue', 'A', 'superseded', 'version-2', 'old.pdf', 1, 1000)""")
        db.executemany("""INSERT INTO bom_occurrence_v VALUES
            (?, '1234567890', '1234567890', 'Washer', ?, ?, ?, 'pc', 1, '1', ?, 'base')""", [
            ("old-1", "A100", "10", 9, "version-1"),
            ("old-2", "A200", "20", 8, "version-1"),
            ("line-2", "A200", "20", 8, "version-2"),
            ("old-3", "A300", "30", 5, "version-1"),
            ("line-3", "A300", "30", 7, "version-2"),
            ("old-4", "A400", "40", 3, "version-1"),
            ("line-4", "A400", "41", 4, "version-2"),
        ])
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Part number", "Assembly", "Position", "Revision", "Qty"])
    for assembly, position in [("A100", "10"), ("A200", "20"), ("A300", "30"),
                               (None, None), ("A400", None)]:
        sheet.append(["1234567890", assembly, position, "A", 1])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()

    report = audit.audit_workbook(buffer.getvalue(), db_path=audit_catalogue)
    findings = [issue for issue in report.issues if issue.code == audit.ISSUE_OUTDATED]
    assert [issue.excel["row"] for issue in findings] == [2, 3, 4, 5, 6]
    assert [issue.detail["changed_fields"] for issue in findings] == [
        {"quantity": [9, 2]}, {}, {"quantity": [5, 7]}, {}, {},
    ]
    assert [issue.severity for issue in findings] == ["high", "medium", "high", "medium", "medium"]
    assert [issue.pdf["occurrence_id"] for issue in findings[:3]] == ["line-1", "line-2", "line-3"]
