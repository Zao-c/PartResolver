import fitz
import pytest
from partresolver.compare_sheets import compare, difference, interior, tiles, Problem


def make_document(extension="hpgl", reference="123-1_1_AB", cell=None):
    pdf = fitz.open()
    sheet = pdf.new_page(width=842,height=595)
    sheet.insert_text((20,25), "Drawing file: " + reference + "." + extension)
    if cell is not None:
        col, row = cell % 3, cell // 3
        x, y = 120 + col * 250, 115 + row * 125
        sheet.draw_rect(fitz.Rect(x,y,x+45,y+30), fill=(0,0,0))
    table = pdf.new_page(width=842,height=595)
    table.insert_text((30,40), "Assembly Drawing: 123-1_1_AB")
    return pdf


def render(**kwargs):
    with make_document(**kwargs) as doc:
        return tiles(interior(doc, {"page":2, "drawing":"123-1_1_AB"}))


@pytest.mark.parametrize("index",range(9))
def test_region_location(index):
    base, changed = render(), render(extension="eps",cell=index)
    diff = [difference(a,b) for a,b in zip(base,changed)]
    assert diff[index] > 0 and sum(n>0 for n in diff)==1


def test_header_change_alone_is_not_a_diagram_change():
    assert render(extension="eps")==render(extension="hpgl")


def test_upper_label_visible_for_review_without_header_or_stamp():
    pytest.importorskip("scipy.ndimage")
    from partresolver.compare_sheets import READING, callouts
    row = {"page": 2, "drawing": "123-1_1_AB"}
    with make_document() as doc:
        baseline = tiles(interior(doc, row, READING), reading=True)
        for y, label in [(30, "110"), (63, "020"), (475, "120")]:
            doc[0].insert_text((300, y), label, fontsize=10)
        result = callouts(doc, row, {"20": [{"position": "020"}]})
        assert [mark["label"] for mark in result["marks"]] == ["020"]
        assert result["marks"][0]["positions"] == ["020"]
        assert baseline == tiles(interior(doc, row, READING), reading=True)


@pytest.mark.parametrize("reference",["123-1_1_AC","123-1_2_AB"])
def test_wrong_sheet_is_never_shown(reference):
    with pytest.raises(Problem) as e:
        render(reference=reference)
    assert e.value.code == "unverified_sheet"


@pytest.mark.parametrize("value", ["1", "1,01", "1,2,3,4,5,6", "1,2.0"])
def test_reject_unbounded_and_duplicate_rows(value):
    with pytest.raises(Problem) as e:
        compare("fixture",value)
    assert e.value.status==400
