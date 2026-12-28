"""Index small closed vector outlines as endpoint evidence, never as part identities."""
from collections import defaultdict
from math import dist, floor


def _outline(path):
    """Accept a single contiguous ring. Never close an open leader by inference."""
    items = path["items"]
    if len(items) == 1 and items[0][0] == "re":
        x, y, u, v = items[0][1]
        return [(x, y), (u, y), (u, v), (x, v)]
    if not 2 <= len(items) <= 128:
        return []
    points = []
    for item in items:
        if item[0] not in ("l", "c"):
            return []
        if points and dist(points[-1], item[1]) > .05:
            return []
        if not points:
            points.append(item[1])
        if item[0] == "c":
            # Subdivide cubic arcs before applying the same test as polygon edges.
            a, b, c, d = item[1:]
            for i in range(1, 8):
                t = i / 8
                s = 1 - t
                points.append(tuple(s**3*a[j] + 3*s*s*t*b[j] + 3*s*t*t*c[j] + t**3*d[j]
                                    for j in (0, 1)))
        points.append(item[-1])
    if dist(points[0], points[-1]) <= .05:
        return points[:-1]
    return points if path.get("closePath") else []


def _inside(edges, x, y):
    return sum((a[1] > y) != (b[1] > y) and
               x < a[0] + (y-a[1])*(b[0]-a[0])/(b[1]-a[1])
               for a, b in edges) % 2


class PartContours:
    """Local body index in PDF points. Only test actual stops and ambiguous tips."""
    def __init__(self, box):
        self.box = box
        self.cells = defaultdict(list)

    def add(self, path):
        x, y, u, v = path["rect"]
        if (min(u-x, v-y) < 4 or (u-x)*(v-y) > self.box.width*self.box.height*.2
                or x < self.box.x0 or u > self.box.x1 or y < self.box.y0 or v > self.box.y1):
            return False
        points = _outline(path)
        if len(points) < 3:
            return False
        edges = list(zip(points, points[1:]+points[:1]))
        area = abs(sum(a[0]*b[1]-b[0]*a[1] for a, b in edges)) / 2
        if area < .2*(u-x)*(v-y):
            return False
        for i in range(floor((x-1)/32), floor((u+1)/32)+1):
            for j in range(floor((y-1)/32), floor((v+1)/32)+1):
                self.cells[i, j].append((path["rect"], edges))
        return True

    def supports(self, prev, tip):
        """Interior or transverse boundary contact. A tangent alone is weak."""
        x, y = tip
        length = dist(prev, tip)
        dx, dy = (x-prev[0])/length, (y-prev[1])/length
        for (a, b, u, v), edges in self.cells.get((floor(x/32), floor(y/32)), ()):
            if a-1 <= x <= u+1 and b-1 <= y <= v+1:
                if _inside(edges, x+dx, y+dy) or _inside(edges, x-dx, y-dy):
                    return True
        return False
