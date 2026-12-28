"""Verify spatial scoring, paired geometry and a PDF round trip without private data."""
import fitz
import pytest

pytest.importorskip("scipy.ndimage")
from evaluation.bench_synthetic_leaders import assess, score, summary, to_points
from evaluation.synthetic_leaders import CASES, generate
from partresolver.callouts import detect


def test_repeated_label_swapped_endpoints_are_both_wrong():
    a = dict(text="071", center=(20, 20), end=(150, 25))
    b = dict(text="071", center=(20, 60), end=(150, 55))
    rows, extra = score([a, b], [dict(b, end=a["end"]), dict(a, end=b["end"])])
    assert not extra
    assert [row["state"] for row in rows] == ["wrong", "wrong"]


def test_unmatched_and_declined_are_not_correct_or_emitted():
    a = dict(text="071", center=(20, 20), end=(150, 25))
    b = dict(text="074", center=(20, 60), end=(150, 55))
    rows, extra = score([a, b], [dict(a, end=None), dict(b, center=(20, 65))])
    counts = summary([dict(rows=rows, extra=extra)])
    assert counts["miss"] == counts["no_line"] == counts["extra"] == 1
    assert counts["wrong_per_emitted"] is None
    assert counts["correct_per_target"] == 0
    assert assess(a, dict(a, text="074")) == "misread"
    assert assess(a, dict(a, end=(153, 25))) == "correct"
    assert assess(a, dict(a, end=(153.01, 25))) == "wrong"


def test_split_and_continuous_crossings_have_same_targets_but_different_paths():
    data, truth = generate(9025, 1)
    i, j = CASES.index("cross"), CASES.index("split")
    assert truth[i]["targets"] == truth[j]["targets"]
    with fitz.open(stream=data, filetype="pdf") as pdf:
        def segments(page):
            return [item for path in page.get_cdrawings() for item in path["items"] if item[0] == "l"]
        assert len(segments(pdf[j])) == len(segments(pdf[i])) + 2


def test_repeat_round_trip_matches_two_distinct_positions():
    data, truth = generate(9025, 7)
    n = 6 * len(CASES) + CASES.index("repeat")
    targets = truth[n]["targets"]
    assert targets[0]["text"] == targets[1]["text"] and targets[0]["end"] != targets[1]["end"]
    with fitz.open(stream=data, filetype="pdf") as pdf:
        box = fitz.Rect(12, 16, 288, 148)
        marks = [to_points(mark, box) for mark in detect(pdf[n], box)]
        rows, extra = score(targets, marks)
    assert not extra
    assert [r["state"] for r in rows] == ["correct", "correct"]
