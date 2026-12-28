"""Paired vector drawings with ground truth independent of the digit detector."""
from random import Random

import fitz

CASES = ("straight", "cross", "split", "short", "long", "repeat", "combined", "fork")


COMPLEX_CASES = ("multi", "late_fork", "near_parallel", "split_multi")


def draw_pair(pdf, group, case, seed):
    """Same group shares typography, height, gap and endpoints across scenarios."""
    rng = Random(seed + group)
    page = pdf.new_page(width=300, height=200)
    font = ("helv", "cour", "tiro", "hebo")[group % 4]
    size = 5 if group < 6 else rng.choice([8, 9, 10, 11, 12])
    labels = [f"{v:03}" for v in rng.sample(range(1, 1000), 2)]
    if case in ("repeat", "combined"):
        labels[1] = labels[0]
    gap = rng.uniform(2, 8)
    start_x = rng.randint(55, 75)
    end_x = rng.randint(203, 244)
    delta = rng.randint(20, 44)
    targets = []
    page.draw_rect((5, 5, 295, 195), width=.4)
    page.draw_line((5, 160), (295, 160), width=.4)
    page.insert_text((15, 181), "ASSEMBLY    |    DETAIL  100", fontsize=10)
    for sign, label in zip((-1, 1), labels):
        y = 80 + sign * delta
        width = fitz.get_text_length(label, fontname=font, fontsize=size)
        left = start_x - gap - width
        center = (left + width / 2, y)
        start = (start_x, y)
        end = (end_x, 160 - y if case in ("cross", "combined", "split", "split_multi", "near_parallel") else y - sign * 9)
        targets.append(dict(text=label, center=center, end=end))
        page.insert_text((left, y + .35 * size), label, fontname=font, fontsize=size)
        # A ring and hub mark each target component. Only the leader reaches its center.
        for radius in (4, 12):
            page.draw_circle(end, radius, width=.55)
        points = [start]
        if case == "split":
            points.append(((start_x + end_x) / 2, 80))
        if case in ("short", "long", "combined", "fork"):
            elbow = (start_x + (23 if case == "long" else 6), y)
            points.append(elbow)
            if case == "fork":
                page.draw_line(elbow, (start_x + 44, y + sign * 18), width=.5)
        if case in ("multi", "late_fork", "split_multi", "near_parallel"):
            mid = (start_x + end_x) / 2
            offset = 1 if case == "near_parallel" else 12
            first = (start_x + 20, y)
            second = (mid - 22, 80 + sign * offset)
            points.extend([first, second])
            if case == "late_fork":
                page.draw_line(second, (mid, 80 + sign * 41), width=.5)
            if case in ("split_multi", "near_parallel"):
                points.extend([(mid, 80), (mid + 22, 80 - sign * offset)])
            else:
                points.append((mid + 22, 80 + sign * offset))
            points.append((end_x - 19, end[1]))
        points.append(end)
        for a, b in zip(points, points[1:]):
            page.draw_line(a, b, width=.5)
    return dict(group=group, case=case, font=font, size=size, targets=targets)


def generate(seed, groups, cases=CASES):
    with fitz.open() as pdf:
        truth = [draw_pair(pdf, i, case, seed) for i in range(groups) for case in cases]
        return pdf.tobytes(deflate=True), truth
