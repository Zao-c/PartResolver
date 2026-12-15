"""PDF routing and model response regression tests."""
import pytest

from partresolver import vision_fallback as vision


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
