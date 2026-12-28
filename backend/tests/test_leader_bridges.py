"""Endpoints and abstention on rotated shafts, arrows and broken vector strokes."""
import pytest

from partresolver.leader_graph import LeaderGraph

BOX = (10, 10, 20, 20)


@pytest.mark.parametrize("gap", [.6, 1.1])
def test_vertical_gap_uses_direction_and_rejects_rival(gap):
    source, bend = (15, 24), (15, 65)
    second, tip = (25, 89), (26, 130)
    shaft = [(source, bend), ((15, 65+gap), second), (second, tip)]
    # Closer unrelated line, parallel but offset from the shaft.
    shaft.append(((15.5, 65), (15.5, 110)))
    assert LeaderGraph(shaft).trace(BOX)[-1] == tip
    assert not LeaderGraph(shaft + [((15, 65.8), (5, 83))]).trace(BOX)


def test_isolated_nearby_stroke_and_wide_gap_abstain():
    shaft = [((24, 15), (60, 15))]
    assert not LeaderGraph(shaft + [((61, 15), (103, 15))]).trace(BOX)
    assert not LeaderGraph(shaft + [((61.6, 15), (112, 15)), ((112, 15), (160, 30))]).trace(BOX)


def test_oblique_arrow_and_false_fork():
    tip = (60, 60)
    shaft = [((24, 24), tip), (tip, (57, 53))]
    assert LeaderGraph(shaft + [(tip, (53, 57))]).trace(BOX)[-1] == tip
    assert not LeaderGraph(shaft + [(tip, (46, 54))]).trace(BOX)
    assert not LeaderGraph(shaft + [(tip, (58, 53))]).trace(BOX)
