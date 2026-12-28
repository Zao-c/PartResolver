import fitz
import pytest

pytest.importorskip("scipy.ndimage")
from partresolver.callouts import detect, trace


def test_vector_label_and_elbow_without_embedded_position_hint():
    with fitz.open() as pdf:
        sheet = pdf.new_page(width=140, height=105)
        sheet.insert_text((30,50), "120", fontsize=10)
        sheet.draw_line((50,46), (55,46))
        sheet.draw_line((55,46), (85,65))
        results = detect(sheet, fitz.Rect(10, 15, 130, 95))
        assert len(results) == 1 and results[0]["label"] == "120"
        assert results[0]["line"][-1] == pytest.approx([75/120, 50/80])
        assert 0 < results[0]["box"][0] < results[0]["box"][2] < .5


def test_trace_does_not_guess_through_junctions():
    bounds = (10,10,20,20)
    segment = ((24,15),(31,15))
    a = ((31,15),(50,50))
    b = ((31,15),(40,0))
    assert trace(bounds,[segment, a, b]) == []
    assert trace(bounds,[segment,a]) == [(24,15),(31,15),(50,50)]
    assert trace(bounds,[((24,15),(60,15)), ((6,15),(-20,15))]) == []
    assert trace(bounds,[((90,20),(120,30))]) == []


def test_empty_drawing():
    with fitz.open() as pdf:
        sheet=pdf.new_page(width=100, height=100)
        assert not detect(sheet, sheet.rect)
