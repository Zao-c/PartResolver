"""Verify geometric routing separately from the renderer and the scorer."""
import fitz
import pytest

pytest.importorskip("scipy.ndimage")
from partresolver.callouts import detect
from partresolver.leader_graph import LeaderGraph

BOX = (10, 10, 20, 20)


def test_multibend_reversed_edges_and_roundoff():
    graph = LeaderGraph([((70,15), (24,15)), ((70.2,15), (70,50)), ((130,50),(70,50))])
    assert graph.trace(BOX) == [(24,15),(70,15),(70,50),(130,50)]


def test_unique_straight_through_and_ambiguous_crossing():
    start = (24,15)
    joint = (60,15)
    end = (130,15)
    axis = [(start,joint),(joint,end)]
    assert LeaderGraph(axis+[(joint,(60,50)),(joint,(60,0))]).trace(BOX) == [start,joint,end]
    # A T with one collinear option does not establish a crossing.
    assert not LeaderGraph(axis+[(joint,(60,50))]).trace(BOX)
    assert not LeaderGraph(axis+[(joint,(100,16)),(joint,(40,14))]).trace(BOX)


def test_cycle_and_overlong_path_are_not_returned_as_partial_results():
    nodes = [(24,15), (50,15), (60,30), (50,30), (50,15)]
    assert not LeaderGraph(zip(nodes, nodes[1:])).trace(BOX)
    nodes = [(24 + 20*i, 15) for i in range(18)]
    assert not LeaderGraph(zip(nodes, nodes[1:])).trace(BOX)


def test_tiny_crop_keeps_absolute_coordinates_and_does_not_duplicate_normal_type():
    with fitz.open() as pdf:
        page = pdf.new_page(width=260, height=180)
        page.insert_text((95,85), "702", fontsize=5)
        page.insert_text((95,115), "804", fontsize=10)
        page.draw_line((109,83), (180,83))
        marks = detect(page, fitz.Rect(70,50,230,150))
        assert sorted(m["label"] for m in marks) == ["702","804"]
        tiny = next(m for m in marks if m["label"] == "702")
        assert tiny["line"][-1] == pytest.approx([110/160,33/100])
