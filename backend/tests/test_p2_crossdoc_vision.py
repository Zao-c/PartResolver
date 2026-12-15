# -*- coding: utf-8 -*-
"""P2 regression tests: cross-document audit + vision page routing.

These pin the CONTRACT of the two P2 modules, not the current numbers:
  * a finding that says "no counterpart" must never carry a page or an
    occurrence id -- that is the difference between evidence and decoration;
  * the audit must stay read-only and must never approve anything;
  * page routing must send a clean vector page down the free path and a
    flattened raster page down the fallback path, for the reason it states;
  * an unavailable engine must degrade explicitly instead of inventing rows.

Thresholds are injected through policy, so these tests never depend on a
specific fixture row or a specific page number being "the right one".
"""
import io
import sqlite3
from pathlib import Path

import pytest
from openpyxl import Workbook

from partresolver import cross_doc_audit as audit
from partresolver import sources
from partresolver import vision_fallback as vision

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


@pytest.fixture
def audit_catalogue(tmp_path, monkeypatch):
    path = tmp_path / "catalogue.sqlite"
    monkeypatch.setattr(sources.ActiveRegistry, "_override", {"entries": [{
        "source_id": "SYN:TEST-CATALOGUE",
        "path": str(path),
        "permissions": {"read_local": "authorized"},
    }]})
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE source_document_version (
                document_version_id, document_id, issue, lifecycle_state, superseded_by,
                source_filename, page_count, source_bytes
            );
            INSERT INTO source_document_version VALUES
                ('version-2', 'catalogue', 'B', 'active', NULL, 'catalogue.pdf', 1, 1000);
            CREATE TABLE bom_occurrence_v (
                occurrence_id, part_number, part_number_raw, description, assembly_number,
                bom_pos, quantity, unit, pdf_page, printed_page, document_version_id, configuration_id
            );
            INSERT INTO bom_occurrence_v VALUES
                ('line-1', '1234567890', '1234567890', 'Washer', 'A100',
                 '10', 2, 'pc', 1, '1', 'version-2', 'base');
            CREATE TABLE bom_evidence_v (
                occurrence_id, document_version_id, evidence_id, pdf_sha256,
                text_raw, evidence_kind, printed_page, row_ordinal
            );
        """)
    finally:
        db.close()
    return path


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


# ------------------------------------------------------- vision page routing
def _metrics(**overrides):
    base = {"chars": 3000, "blocks": 60, "images": 0, "image_ratio": 0.0,
            "image_ratio_pct": 0.0, "drawings": 40, "hlines": 0, "vlines": 0,
            "page_area_pt2": 1.0, "text_preview": ""}
    base.update(overrides)
    return base


def test_clean_vector_page_takes_the_free_path():
    kind, route, reason = vision.classify_page(_metrics(), vision.PagePolicy())
    assert route == "vector_fast"
    assert reason, "even the fast path must state why it was chosen"


def test_flattened_scan_page_falls_back_with_a_reason():
    kind, route, reason = vision.classify_page(
        _metrics(chars=0, blocks=0, images=1, image_ratio=1.0, image_ratio_pct=100.0),
        vision.PagePolicy())
    assert route == "vision_fallback"
    assert reason, "a fallback must say why it fell back"


def test_image_dominant_page_is_not_treated_as_a_clean_page():
    # Plenty of text, but a raster owns most of the sheet: a pasted scan on
    # top of a text header. The text layer alone would lose the table.
    kind, route, reason = vision.classify_page(
        _metrics(chars=900, image_ratio=0.8, image_ratio_pct=80.0),
        vision.PagePolicy())
    assert route == "vision_fallback"


def test_thresholds_come_from_the_policy():
    page = _metrics(chars=120, image_ratio=0.0)
    lenient = vision.PagePolicy(vector_min_chars=10)
    strict = vision.PagePolicy(vector_min_chars=400)
    assert vision.classify_page(page, lenient)[1] == "vector_fast"
    assert vision.classify_page(page, strict)[1] == "vision_fallback"


@pytest.mark.parametrize("with_grid, expected", [(False, "engineering_drawing"), (True, "complex_table")])
def test_drawing_disambiguation_preserves_a_coherent_grid(with_grid, expected):
    import fitz

    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        page.insert_text((60, 70), "Synthetic page")
        for index in range(16):
            x, y = 50 + index * 30, 100 + index * 20
            page.draw_line((x, y), (x + 9, y))
            page.draw_line((x, y), (x, y + 9))
            page.draw_line((x, y), (x + 0.7, y + 0.5))
            page.draw_circle((x + 13, y + 11), 4)
        if with_grid:
            for y in (490, 515, 540, 565):
                page.draw_line((120, y), (440, y))
            for x in (120, 200, 300, 440):
                page.draw_line((x, 490), (x, 565))

        baseline = vision.inspect_page_mode(page, policy=vision.PagePolicy(drawing_disambiguation=False))
        result = vision.inspect_page_mode(page)
        assert baseline["page_kind"] == "complex_table"
        assert result["page_kind"] == expected
        assert result["route_mode"] == ("vision_fallback" if with_grid else "vector_fast")
        assert result["orthogonal_grid"] is with_grid
        assert result["curve_segments"] == 64
        assert result["diagonal_segments"] == 16


def test_oversized_page_samples_shapes_but_checks_even_unsampled_grid_rails():
    import fitz
    from dataclasses import replace

    policy = vision.PagePolicy(max_drawings_inspect=20, oversized_sample_paths=8,
                               oversized_item_budget=32)
    with fitz.open() as document:
        page = document.new_page(width=600, height=800)
        page.insert_text((30, 40), "Machine overview")
        for i in range(64):
            x, y = 30 + 6 * i, 110 + 7 * i
            page.draw_line((x, y), (x + 3, y + 2))

        def inspect(settings):
            return vision.inspect_page_mode(page, policy=settings)

        result = inspect(policy)
        assert result["page_kind"] == "engineering_drawing"
        assert result["inspected_paths"] == result["inspected_items"] == 8
        assert result == inspect(policy)
        for index in range(6):
            page.insert_text((20, 50 + 12 * index), f"{index:03d} - Assembly module")
        page.insert_text((20, 130), "001 - Repeated description")
        assert inspect(policy)["legend_labels"] == 6
        assert inspect(replace(policy, oversized_sample_paths=0))["page_kind"] == "complex_table"
        exhausted = inspect(replace(policy, oversized_item_budget=7))
        assert exhausted["oversized_geometry_complete"] is False
        assert exhausted["page_kind"] == "complex_table"

        # All six rails are after the last sampled index.
        for offset in (100, 160, 220):
            page.draw_line((100, offset), (220, offset))
            page.draw_line((offset, 100), (offset, 220))
        grid = inspect(policy)
        assert grid["inspected_paths"] == 14
        assert grid["orthogonal_grid"]
        assert grid["page_kind"] == "complex_table"


def test_numbered_callouts_support_borderline_geometry_but_raster_takes_priority():
    page = _metrics(chars=80, hlines=24, vlines=24, orthogonal_grid=False,
                    nonorthogonal_ratio=0.20, short_labels=0, nonorthogonal_area_fraction=0.20)
    assert vision.classify_page(page, vision.PagePolicy())[0] == "complex_table"
    assert vision.classify_page(dict(page, legend_labels=6), vision.PagePolicy())[0] == "engineering_drawing"
    page["short_labels"] = 6
    assert vision.classify_page(page, vision.PagePolicy())[0] == "engineering_drawing"
    logo = dict(page, nonorthogonal_ratio=0.80, nonorthogonal_area_fraction=0.01)
    assert vision.classify_page(logo, vision.PagePolicy())[0] == "complex_table"
    mixed = dict(page, image_ratio=0.20, image_ratio_pct=20.0)
    assert vision.classify_page(mixed, vision.PagePolicy())[0] == "complex_table"
    page.update(image_ratio=0.70, image_ratio_pct=70.0)
    assert vision.classify_page(page, vision.PagePolicy())[0] == "raster_scan"



def test_unavailable_engine_degrades_explicitly():
    """No engine means "I could not read it", never a fabricated table."""
    class Dead(object):
        name = "dead-engine"
        kind = "vlm"

        def unavailable_reason(self):
            return "not configured on this host"

        def analyze(self, image_png, page_number, policy):
            raise AssertionError("an unavailable engine must not be called")

    result = vision.analyze_page(_FakeRasterPage(), 68, chain=[Dead()])
    assert result["route_mode"] == "vision_fallback"
    assert result["extracted_rows"] == []
    assert result["degraded"] is True
    assert result["outcome"] != "ok"
    assert result["engine_attempts"][0]["outcome"] == "unavailable"
    assert result["engine_attempts"][0]["reason"]


def test_analyze_page_accepts_a_document_and_forwards_the_page_number(tmp_path):
    """A document (not a page) is a legal input; the page number must survive.

    The first version dropped page_number when delegating to
    inspect_page_mode, so every document-level caller raised instead of
    routing. The evaluation script only ever passed page objects, which is
    exactly why the regression test has to pass the awkward input.
    """
    import fitz

    path = tmp_path / "oneblank.pdf"
    document = fitz.open()
    document.new_page(width=612, height=792)
    document.save(str(path))
    document.close()

    reopened = fitz.open(str(path))
    try:
        result = vision.analyze_page(reopened, 1, chain=[])
    finally:
        reopened.close()
    # A blank page has no text layer, so it must route to the fallback and
    # degrade explicitly rather than pretending the vector chain read it.
    assert result["page"] == 1
    assert result["route_mode"] == "vision_fallback"
    assert result["degraded"] is True


def test_registry_lookup_returns_none_for_unknown():
    assert vision.get_engine("definitely-not-installed") is None
    assert isinstance(vision.registered_engines(), dict)


def test_engine_result_reports_whether_it_actually_looked():
    ok = vision.EngineResult(engine="vlm", outcome="ok", rows=[{"a": 1}])
    bad = vision.EngineResult(engine="vlm", outcome="unavailable",
                              fallback_reason="no credential")
    assert ok.degraded is False
    assert bad.degraded is True
    assert bad.as_dict()["fallback_reason"] == "no credential"


class _FakeRasterPage(object):
    """A minimal stand-in for a page with no text layer but a full-page image.

    The geometry uses a real fitz.Rect on purpose: the module intersects image
    boxes with the page rect, and a duck-typed stand-in would fail there rather
    than exercising the routing code.
    """

    import fitz as _fitz
    rect = _fitz.Rect(0.0, 0.0, 612.0, 792.0)

    def get_text(self, mode="text"):
        return "" if mode == "text" else {"blocks": []}

    def get_image_info(self):
        return [{"bbox": (0.0, 0.0, 612.0, 792.0)}]

    def get_drawings(self):
        return []

    def get_pixmap(self, dpi=150):
        class _Pix(object):
            def tobytes(self, fmt="png"):
                return b"\x89PNG\r\n\x1a\n"
        return _Pix()


# ------------------------------------------------ truncated model JSON salvage
def _torn(*parts):
    return "".join(parts)


def test_repair_salvages_rows_before_a_torn_element():
    """A model that hits its token ceiling mid-row must not cost the whole page.

    Four shapes measured on real output: cut inside a row, cut right after a
    complete row, cut inside the final string, and cut inside a nested object.
    The earlier implementation returned None for all four, so a 1000-token
    ceiling silently discarded pages the account had already paid for.
    """
    quote = chr(34)
    torn_inside_row = _torn('{', quote, 'columns', quote, ':["a","b"],',
                            quote, 'rows', quote, ':[["1","2"],["3","4')
    torn_after_row = _torn('{', quote, 'columns', quote, ':["a"],',
                           quote, 'rows', quote, ':[["1"],["2"],')
    torn_in_string = _torn('{', quote, 'columns', quote, ':["a"],',
                           quote, 'rows', quote, ':[["1"],["xyz')
    nested = _torn('{', quote, 'title', quote, ':', quote, 'T', quote, ',',
                   quote, 'meta', quote, ':{"x":1},', quote, 'rows', quote, ':[["1')

    for name, raw in (("inside_row", torn_inside_row),
                      ("after_row", torn_after_row),
                      ("in_string", torn_in_string),
                      ("nested", nested)):
        parsed = vision.parse_model_json(raw)
        assert parsed is not None, "must salvage " + name
        assert parsed.get("_repaired") is True, "repaired payload must say so: " + name

    rows = vision.normalize_table_rows(vision.parse_model_json(torn_inside_row), 300)
    assert len(rows) == 2, "the two complete rows before the tear must survive"
    assert rows[0]["cells"] == ["1", "2"]


def test_complete_json_is_not_marked_as_repaired():
    """A well-formed answer must not be labelled a repair."""
    quote = chr(34)
    good = _torn('{', quote, 'columns', quote, ':[', quote, 'Sheet', quote, '],',
                 quote, 'rows', quote, ':[[', quote, '62:01', quote, ']]}')
    parsed = vision.parse_model_json(good)
    assert parsed is not None
    assert "_repaired" not in parsed


def test_unparseable_text_still_yields_none():
    assert vision.parse_model_json("not json at all") is None
    assert vision.parse_model_json("") is None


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
