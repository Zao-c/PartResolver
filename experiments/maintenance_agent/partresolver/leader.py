# -*- coding: utf-8 -*-
"""Vector leader tracing for one already-bound BOM occurrence.

Scope (PR-DRAWING-LEADER-02)
----------------------------
Given an occurrence that the BOM/evidence layer has ALREADY bound (assembly,
drawing page, BOM page, position, part number), trace the leader line that
starts at a reviewed position box and ends at a filled arrow head. The result
is a CANDIDATE overlay, never a truth claim.

Why this is a port, not a copy
-------------------------------
The algorithm is the prototype in ``experiments/pr_pdf_leader/leader.py``,
whose behaviour was measured in PR-DRAWING-LEADER-01 (pilot nearest 1/3,
topology 3/3). Only what the product entry point needs is carried over: the
segment/arrow extraction, the spatial grid, and the cost-guided trace. The
prototype stays untouched as the evidence artefact.

Deliberate non-goals
--------------------
* No label discovery and no OCR: the position box is supplied by the reviewed
  annotation, not guessed from pixels.
* No geometry search: an occurrence with no reviewed box returns a page-level
  fallback, never an invented line.
* No writes. The caller passes one verified byte snapshot and this module only
  reads from it.

Why the snapshot is passed in
------------------------------
PR-BOM-PAGE-01 L2 closed the split-read defect: hash one file, parse another.
This module therefore never opens a path. It receives the exact bytes that
were already checked against the recorded version SHA.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from math import acos, degrees, dist, floor


@dataclass(frozen=True)
class Segment:
    a: tuple
    b: tuple
    path: int
    line_index: int = -1


@dataclass(frozen=True)
class Arrow:
    tip: tuple
    base: tuple
    path: int


def _angle(origin, a, b):
    if a == origin or b == origin:
        return 180.0
    dot = sum((x - o) * (y - o) for x, y, o in zip(a, b, origin))
    return degrees(acos(max(-1, min(1, dot / (dist(origin, a) * dist(origin, b))))))


def extract(page):
    """Segments, filled-arrow heads and position bubbles on one page."""
    segments, arrows, bubbles = [], [], []
    for drawing in page.get_drawings():
        items = drawing["items"]
        lines = [tuple(map(tuple, item[1:])) for item in items if item[0] == "l"]
        path = drawing["seqno"]
        if drawing["type"] in ("s", "fs") and not drawing.get("closePath"):
            if lines and dist(lines[0][0], lines[-1][1]) > 0.05:
                segments.extend(Segment(a, b, path, index)
                                for index, (a, b) in enumerate(lines) if dist(a, b) > 0.05)
        if drawing["fill"] and max(drawing["fill"]) < 0.3 and len(lines) == 3:
            points = [a for a, _ in lines]
            if len(set(points)) == 3 and all(dist(b, lines[(i + 1) % 3][0]) < 0.1
                                             for i, (_, b) in enumerate(lines)):
                ranked = sorted((_angle(tip, points[i - 1], points[(i + 1) % 3]), i)
                                for i, tip in enumerate(points))
                opening, i = ranked[0]
                tip, a, b = points[i], points[i - 1], points[(i + 1) % 3]
                if (opening <= 45 and ranked[1][0] - opening >= 10 and 1 <= dist(a, b) <= 5
                        and 3 <= dist(tip, a) <= 15 and 3 <= dist(tip, b) <= 15):
                    arrows.append(Arrow(tip, tuple((x + y) / 2 for x, y in zip(a, b)), path))
        r = drawing["rect"]
        if len(lines) >= 15 and 12 <= r.width <= 35 and 0.90 <= r.height / r.width <= 1.10:
            center = ((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
            radius = (r.width + r.height) / 4
            if (dist(lines[0][0], lines[-1][1]) < 0.4
                    and all(abs(dist(a, center) - radius) < 1 for a, _ in lines)):
                bubbles.append(tuple(r))
    return segments, arrows, sorted(bubbles)


def box_distance(p, box):
    x, y = p
    x0, y0, x1, y1 = box
    return dist(p, (min(x1, max(x0, x)), min(y1, max(y0, y))))


class Tracer:
    """Cost-guided search over native segments, ending at a filled arrow head."""

    def __init__(self, segments, arrows, max_gap=1.0):
        self.segments = segments
        self.arrows = arrows
        self.max_gap = max_gap
        self.grid = defaultdict(list)
        for index, edge in enumerate(segments):
            self.grid[self.cell(edge.a)].append((index, edge.a, edge.b))
            self.grid[self.cell(edge.b)].append((index, edge.b, edge.a))
        self.arrow_grid = defaultdict(list)
        for arrow in arrows:
            self.arrow_grid[self.cell(arrow.tip)].append(arrow)

    @staticmethod
    def cell(point):
        return tuple(floor(x / 10) for x in point)

    def vicinity(self, grid, box):
        x0, y0 = self.cell(box[:2])
        x1, y1 = self.cell(box[2:])
        return (entry for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)
                for entry in grid.get((x, y), ()))

    def seeds(self, box, style, *, inset=False):
        x0, y0, x1, y1 = box
        center = ((x0 + x1) / 2, (y0 + y1) / 2)
        limit = 8 if style == "bare" else 2
        for i, a, b in self.vicinity(self.grid, (x0 - limit, y0 - limit, x1 + limit, y1 + limit)):
            gap = box_distance(a, box)
            if gap > limit or dist(a, b) < 0.5 or box_distance(b, box) <= gap + 0.2:
                continue
            if style == "bubble":
                radius = (x1 - x0 + y1 - y0) / 4
                if abs(dist(a, center) - radius) > 2 or _angle(a, center, b) < 115:
                    continue
            elif inset:
                # A wide bare label can overlap the start of its own long leader.
                # Start on the actual label row and require it to leave by that side.
                if not y0 <= a[1] <= y1:
                    continue
                left = .8 < a[0] - x0 <= 3 and a[0] - b[0] >= x1 - x0
                right = .8 < x1 - a[0] <= 3 and b[0] - a[0] >= x1 - x0
                if not (left or right):
                    continue
            elif not y0 - 1 <= a[1] <= y1 + 1 or abs(a[0] - center[0]) < (x1 - x0) / 2 - 0.8:
                continue
            yield i, a, b, round(gap, 4)

    def nearest(self, box, style):
        """Baseline: the single closest aligned segment. Kept for comparison."""
        seeds = list(self.seeds(box, style))
        if not seeds:
            return None
        _, a, b, _ = min(seeds, key=lambda seed: (seed[3], -dist(seed[1], seed[2]), seed[1:3]))
        return [a, b]

    def native_corner(self, i, j, gap):
        before, after = self.segments[i], self.segments[j]
        adjacent = (before.line_index == after.line_index == -1
                    or abs(before.line_index - after.line_index) == 1)
        return before.path == after.path and adjacent and gap <= .002

    def trace(self, box, style):
        if style == "table":
            return {"status": "label_only", "reason": "table_cell", "candidates": []}
        result = self._trace_seeds(self.seeds(box, style))
        x0, y0, x1, y1 = box
        if style == "bare" and x1 - x0 >= 2.5 * (y1 - y0) and result["status"] == "label_only":
            return self._trace_seeds(self.seeds(box, style, inset=True))
        return result

    def _trace_seeds(self, seeds):
        queue = [(gap, (a, b), (i,), 0, 0) for i, a, b, gap in seeds]
        heapify(queue)
        candidates = {}
        visited = 0
        best = float("inf")
        while queue and queue[0][0] <= best + 2.001 and visited < 2500:
            cost, points, ids, bends, bridges = heappop(queue)
            visited += 1
            a, b = points[-2:]
            x, y = b
            pad = self.max_gap
            neighbors = list(self.vicinity(self.grid, (x - pad, y - pad, x + pad, y + pad)))
            continues = any(j not in ids and self.native_corner(ids[-1], j, dist(b, c))
                            and _angle(b, a, d) >= 80 for j, c, d in neighbors)
            reached_arrow = False
            local_arrows = () if continues else self.vicinity(self.arrow_grid, (x - .8, y - .8, x + .8, y + .8))
            for arrow in local_arrows:
                gap = dist(b, arrow.tip)
                if gap <= .8 and dist(a, arrow.base) < dist(a, arrow.tip) and _angle(
                        arrow.tip, a, arrow.base) <= 32:
                    key = (arrow.path, arrow.tip)
                    score = round(cost + 2 * gap, 4)
                    best = min(best, score)
                    reached_arrow = True
                    candidate = {"score": score, "path": (*points[:-1], arrow.tip),
                                 "paths": [self.segments[i].path for i in ids],
                                 "arrow_path": arrow.path, "bridges": bridges}
                    if key not in candidates or (score, candidate["path"]) < (
                            candidates[key]["score"], candidates[key]["path"]):
                        candidates[key] = candidate
            if reached_arrow or len(ids) >= 9:
                continue
            for j, c, d in neighbors:
                if j in ids:
                    continue
                gap = dist(b, c)
                if gap > pad:
                    continue
                turn = 180 - _angle(b, a, d)
                before, after = self.segments[ids[-1]], self.segments[j]
                same_path = before.path == after.path
                if turn > (100 if self.native_corner(ids[-1], j, gap) else 20):
                    continue
                if gap > .08 and _angle(b, a, c) < 160:
                    continue
                next_bends = bends + (turn > 22)
                if next_bends <= 2:
                    coords = (*points, d) if gap <= .08 else (*points, c, d)
                    next_cost = cost + turn / 45 + 4 * gap + (0 if same_path else .5)
                    heappush(queue, (next_cost, coords, (*ids, j), next_bends, bridges + (gap > .08)))
        ordered = sorted(candidates.values(), key=lambda c: (c["score"], c["path"]))
        if queue and queue[0][0] <= best + 2.001:
            status, reason = "ambiguous", "search_budget"
        elif not ordered:
            status, reason = "label_only", "no_aligned_arrow"
        elif len(ordered) > 1 and ordered[1]["score"] - ordered[0]["score"] <= 2:
            status, reason = "ambiguous", "competing_arrows"
        else:
            status, reason = "matched", "aligned_filled_arrow"
        return {"status": status, "reason": reason, "candidates": ordered[:3]}
