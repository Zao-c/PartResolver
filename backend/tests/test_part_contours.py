import fitz
import pytest

from partresolver.leader_graph import LeaderGraph
from partresolver.part_contours import PartContours


def outline(kind):
    index = PartContours(fitz.Rect(0, 0, 300, 200))
    with fitz.open() as pdf:
        page = pdf.new_page(width=300, height=200)
        if kind == "oval":
            page.draw_oval((30, 60, 80, 120))
        elif kind == "box":
            page.draw_rect((30, 60, 80, 120))
        else:
            page.draw_polyline([(30, 90), (60, 60), (80, 90), (60, 120)], closePath=True)
        assert index.add(page.get_cdrawings()[0])
    return index


@pytest.mark.parametrize("kind", ["oval", "box", "polygon"])
def test_transverse_and_interior_support(kind):
    bodies = outline(kind)
    assert bodies.supports((60, 20), (60, 89))
    assert bodies.supports((20, 90), (30, 90))
    assert not bodies.supports((10, 45), (25, 63))


def test_tangent_and_bounding_box_do_not_imply_contact():
    bodies = outline("oval")
    assert not bodies.supports((12, 60), (55, 60))
    assert not bodies.supports((10, 61), (31, 61))


def test_no_closure_by_assumption_or_page_frame():
    bodies = PartContours(fitz.Rect(0, 0, 300, 200))
    with fitz.open() as pdf:
        p = pdf.new_page(width=300, height=200)
        p.draw_polyline([(60, 70), (80, 90), (60, 110)], closePath=False)
        p.draw_rect((1, 1, 299, 199))
        assert all(not bodies.add(path) for path in p.get_cdrawings())


def test_gap_stop_and_continuity_with_vertical_leader():
    bodies = outline("box")
    head, point, tail, tip = (60, 30), (60, 80), (60, 138), (90, 145)
    label = (55, 16, 65, 26)
    path = [(head, point), ((60, 81), tail), (tail, tip)]
    assert LeaderGraph(path, bodies).trace(label)[-1] == point
    path[1] = (point, tail)
    assert LeaderGraph(path, bodies).trace(label)[-1] == tip


def test_arrow_with_extension_requires_endpoint_evidence():
    point = (60, 60)
    lines = [((60,30),point), (point,(57,53)), (point,(63,53)), (point,(90,94))]
    label = (55, 16, 65, 26)
    assert not LeaderGraph(lines).trace(label)
    assert LeaderGraph(lines, outline("box")).trace(label)[-1] == point
