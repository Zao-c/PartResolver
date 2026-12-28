"""Score unmodified production digit/line detection by instance, not BOM membership."""
import argparse
from collections import Counter
import json
from math import dist
from pathlib import Path
from time import perf_counter

import fitz

from evaluation.synthetic_leaders import CASES, COMPLEX_CASES, generate
from partresolver.callouts import detect
from partresolver.compare_sheets import READING

LOCATION_PT = 4
END_PT = 3
STATES = ("miss", "misread", "no_line", "wrong", "correct")


def to_points(mark, area):
    def point(x, y):
        return (area.x0 + x * area.width, area.y0 + y * area.height)
    x, y, r, b = mark["box"]
    return dict(text=mark["label"], center=point((x+r)/2, (y+b)/2),
                end=point(*mark["line"][-1]) if mark["line"] else None)


def assess(expected, actual):
    if actual is None:
        return "miss"
    if expected["text"] != actual["text"]:
        return "misread"
    if actual["end"] is None:
        return "no_line"
    return "wrong" if dist(expected["end"], actual["end"]) > END_PT else "correct"


def score(targets, predictions):
    # Ground-truth centers in this benchmark are at least 40 pt apart.
    # Their 4 pt disks are disjoint, so nearest within each disk is unambiguous.
    remaining = list(predictions)
    rows = []
    for target in targets:
        closest = min(remaining, key=lambda p: dist(target["center"], p["center"]), default=None)
        if closest and dist(target["center"], closest["center"]) <= LOCATION_PT:
            remaining.remove(closest)
        else:
            closest = None
        rows.append(dict(expected=target, actual=closest, state=assess(target, closest)))
    return rows, remaining


def summary(pages):
    counts = Counter(r["state"] for page in pages for r in page["rows"])
    emitted = counts["wrong"] + counts["correct"]
    n = sum(counts.values())
    return dict(n=n, **{k: counts[k] for k in STATES},
                extra=sum(len(p["extra"]) for p in pages), emitted=emitted,
                wrong_per_emitted=counts["wrong"]/emitted if emitted else None,
                correct_per_target=counts["correct"]/n if n else None)


def benchmark(output, seed=9025, groups=24, cases=CASES):
    output.mkdir(parents=True, exist_ok=True)
    data, truth = generate(seed, groups, cases)
    (output / "sheets.pdf").write_bytes(data)
    (output / "truth.json").write_text(json.dumps(truth, indent=2), encoding="utf8")
    pages = []
    start = perf_counter()
    with fitz.open(stream=data, filetype="pdf") as pdf:
        for page, spec in zip(pdf, truth):
            w, h = page.rect.width, page.rect.height
            box = fitz.Rect(*(f*d for f, d in zip(READING, (w, h, w, h))))
            predictions = [to_points(m, box) for m in detect(page, box)]
            rows, extra = score(spec["targets"], predictions)
            pages.append(dict(page=page.number + 1, case=spec["case"], group=spec["group"],
                              size=spec["size"], font=spec["font"], rows=rows, extra=extra))
    result = dict(seed=seed, groups=groups, location_pt=LOCATION_PT, end_pt=END_PT,
                  seconds=round(perf_counter()-start, 3), total=summary(pages),
                  scenarios={k: summary([p for p in pages if p["case"] == k]) for k in cases},
                  small=summary([p for p in pages if p["size"] == 5]),
                  standard=summary([p for p in pages if p["size"] != 5]))
    print(json.dumps(result, indent=2))
    (output / "metrics.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    with (output / "instances.jsonl").open("w", encoding="utf8") as stream:
        for page in pages:
            stream.write(json.dumps(page) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(".tmp/round9"))
    parser.add_argument("--seed", type=int, default=9025)
    parser.add_argument("--complex", action="store_true")
    args = parser.parse_args()
    benchmark(args.output, args.seed, cases=COMPLEX_CASES if args.complex else CASES)
