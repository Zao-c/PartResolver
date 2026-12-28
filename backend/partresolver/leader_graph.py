"""Trace vector leaders via endpoints, without inventing junctions at visual overlaps."""
from collections import defaultdict
from math import cos, dist, floor, radians

SNAP = .45
ALIGN = cos(radians(8))
MAX_EDGES = 16
BRIDGE = 1.2  # PDF points. Beyond this, a plausible gap is grounds for abstention.
GUARD = 2.


def _arrow_tip(prev, at, tails):
    """A pair of short, approximately symmetric wings pointing back along the shaft."""
    if len(tails) != 2:
        return False
    shaft = dist(at, prev)
    dx, dy = ((prev[i] - at[i])/shaft for i in (0, 1))
    slopes, lengths = [], []
    for wing in tails:
        x, y = wing[0] - at[0], wing[1] - at[1]
        back = x*dx + y*dy
        length = dist(wing, at)
        if back <= 0 or length > min(12., .65*shaft):
            return False
        slope = (x*dy - y*dx)/back
        if not .15 <= abs(slope) <= .9:
            return False
        slopes.append(slope)
        lengths.append(length)
    return (abs(sum(slopes)) <= .15 and min(lengths) >= .75*max(lengths))


def _aligned(a, b, c):
    incoming = (b[0] - a[0], b[1] - a[1])
    outgoing = (c[0] - b[0], c[1] - b[1])
    return sum(x*y for x, y in zip(incoming, outgoing)) >= ALIGN * dist(a, b) * dist(b, c)


def _through_crossing(previous, at, options):
    # Require two independent straight-through axes. A T or fork is ambiguous.
    if len(options) != 3:
        return None
    forward = [p for p in options if _aligned(previous, at, p)]
    if len(forward) == 1:
        a, b = options - set(forward)
        if _aligned(a, at, b):
            return forward[0]
    return None


class LeaderGraph:
    def __init__(self, segments, contours=None):
        self.contours = contours
        self.edges = defaultdict(set)
        self.cells = defaultdict(list)
        for a, b in sorted(segments):
            if dist(a, b) < 2.5:
                continue
            for p, q in ((a, b), (b, a)):
                if p not in self.edges:
                    self.cells[floor(p[0]), floor(p[1])].append(p)
                self.edges[p].add(q)

    def _near(self, x, y, right, bottom):
        for i in range(floor(x), floor(right)+1):
            for j in range(floor(y), floor(bottom)+1):
                yield from self.cells.get((i, j), ())

    def _bridges(self, prev, at):
        """The gap itself must follow the incoming axis. Never hop sideways."""
        x, y = at
        for p in self._near(x-GUARD, y-GUARD, x+GUARD, y+GUARD):
            if not SNAP < dist(at, p) <= GUARD or not _aligned(prev, at, p):
                continue
            for q in self.edges[p]:
                turn = sum((p[i]-at[i])*(q[i]-p[i]) for i in (0, 1))
                if turn >= .5*dist(at,p)*dist(p,q):
                    yield p, q

    def _supported(self, prev, tip):
        return self.contours is not None and self.contours.supports(prev, tip)

    def _confirmed_arrow(self, start, end):
        wings = self.edges[end] - {start}
        return _arrow_tip(start, end, wings) and self._supported(start, end)

    def _follow(self, start, end, height):
        path = [start, end]
        while len(path) <= MAX_EDGES + 1:
            prev, at = path[-2:]
            x, y = at
            tails = {q for p in self._near(x-SNAP, y-SNAP, x+SNAP, y+SNAP)
                     if dist(p, at) <= SNAP for q in self.edges[p] if dist(q, prev) > SNAP}
            if _arrow_tip(prev, at, tails):
                return path if dist(start, at) >= 1.5 * height else []
            if len(tails) == 3:
                # A dimension line may share a point with an arrow tip. Only
                # overrule the fork when both wings and the body agree.
                shafts = [p for p in tails if _arrow_tip(prev, at, tails - {p})]
                if len(shafts) == 1:
                    if self._supported(prev, at):
                        return path if dist(start, at) >= 1.5 * height else []
                    if self._confirmed_arrow(at, shafts[0]):
                        tails = set(shafts)
            if not tails:
                candidates = list(self._bridges(prev, at))
                # Never terminate a continuous line just because it crosses a
                # body. At a break, prefer the local part unless the continuation
                # has stronger arrow-plus-body evidence.
                if candidates and self._supported(prev, at) and not any(
                        self._confirmed_arrow(p, q) for p, q in candidates):
                    return path if dist(start, at) >= 1.5 * height else []
                if not candidates:
                    return path if dist(start, at) >= 1.5 * height else []
                if len(candidates) != 1:
                    return []
                join, nxt = candidates[0]
                # Isolated strokes can be unrelated dimension lines. Require
                # evidence of a continuation, e.g. a further bend or arrow.
                if dist(join, at) > BRIDGE or len(self.edges[nxt]) < 2:
                    return []
                # Retain the actual start of the new stroke. Otherwise the next
                # hop sees the incoming edge as a branch across the gap.
                if any(dist(join, p) <= SNAP for p in path):
                    return []
                path.append(join)
            else:
                nxt = next(iter(tails)) if len(tails) == 1 else _through_crossing(prev, at, tails)
            if nxt is None or any(dist(nxt, p) <= SNAP for p in path):
                return []
            path.append(nxt)
        return []

    def trace(self, bounds):
        x, y, right, bottom = bounds
        height = bottom - y
        radius = max(1.45 * height, 8.)
        cx, cy = (x + right) / 2, (y + bottom) / 2
        choices = []
        for a in self._near(x-radius, y-radius, right+radius, bottom+radius):
            gap = max(x-a[0], a[0]-right, y-a[1], a[1]-bottom)
            if not .05 * height <= gap <= radius:
                continue
            for z in self.edges[a]:
                if (z[0]-a[0])*(a[0]-cx) + (z[1]-a[1])*(a[1]-cy) > 0:
                    choices.append((gap, a, z))
        choices.sort()
        if not choices or (len(choices) > 1 and choices[1][0]-choices[0][0] < .1 * height):
            return []
        _, a, z = choices[0]
        return self._follow(a, z, height)
