"""Generate review-only numeric callouts from linework, without BOM hints."""
from functools import lru_cache
from math import dist

import fitz
import numpy as np
from scipy import ndimage as ndi

from .leader_graph import LeaderGraph
from .part_contours import PartContours


def _signature(mask):
    y, x = np.where(mask)
    cropped = mask[y.min():y.max()+1, x.min():x.max()+1]
    h, w = cropped.shape
    resized = ndi.zoom(cropped.astype(float), (24/h, 16/w), order=1)
    resized = ndi.gaussian_filter(resized, 1.15)
    return resized / max(np.linalg.norm(resized), .001)


@lru_cache(maxsize=1)
def _digits():
    """Use built-in PDF fonts. No manual digits or drawing-specific features."""
    samples = []
    for name in ("helv", "hebo", "tiro", "cour"):
        for digit in "0123456789":
            with fitz.open() as doc:
                page = doc.new_page(width=60, height=60)
                page.insert_text((6, 47), digit, fontname=name, fontsize=50)
                image = page.get_pixmap(colorspace=fitz.csGRAY)
                samples.append(_signature(np.frombuffer(image.samples, np.uint8).reshape(60, 60) < 160))
    return np.array(samples)


def _identify(mask):
    h, w = mask.shape
    if w / h < .2:
        return ("1", .98) if mask.mean() >= .55 else ("?", 0)
    scores = np.einsum("ijk,jk->i", _digits(), _signature(mask)).reshape(-1, 10).max(axis=0)
    digit = int(scores.argmax())
    # In a stroke font, 3 often has a flat cap like 5, but no upper-left stem.
    if digit == 5 and scores[3] > .82 and not mask[h//5:h//3, :max(1, w//4)].any():
        digit = 3
    return str(digit), float(scores[digit])


def recognize(pix, zoom, *, tiny=None, minimum=4.2):
    """Detect similarly sized adjacent glyphs on one baseline."""
    image = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
    labels, n = ndi.label(image < 155, structure=np.ones((3, 3), dtype=bool))
    if n > 100000:
        return []
    glyphs = []
    for k, pair in enumerate(ndi.find_objects(labels), 1):
        y, x = pair
        h, w = y.stop-y.start, x.stop-x.start
        if (2.6 if tiny is not None else minimum)*zoom <= h <= 11*zoom and .03 <= w/h <= .95:
            glyphs.append((x.start, y.start, x.stop, y.stop, k))
    lines = []
    active = []
    for glyph in sorted(glyphs):
        x,y,right,bottom,_ = glyph
        h = bottom-y
        keep = []
        for line in active:
            if x - line[-1][2] > zoom*8:
                lines.append(line)
            else:
                keep.append(line)
        active = keep
        for line in active:
            a,b,c,d,_ = line[-1]
            if (-.05*h <= x-c < .62*h and abs(y-b) < .14*h and abs(bottom-d) < .14*h):
                line.append(glyph)
                break
        else:
            active.append([glyph])
    results = []
    for line in lines + active:
        if not 2 <= len(line) <= 4:
            continue
        if min(d-b for _,b,_,d,_ in line) < minimum*zoom:
            if tiny is not None and len(tiny) < 64:
                tiny.append(fitz.Rect((line[0][0]+pix.x)/zoom, (min(g[1] for g in line)+pix.y)/zoom,
                                      (line[-1][2]+pix.x)/zoom, (max(g[3] for g in line)+pix.y)/zoom))
            continue
        digits = [_identify(labels[b:d, a:c] == k) for a,b,c,d,k in line]
        confidence = min(score for _, score in digits)
        if confidence < .84:
            continue
        text = "".join(d for d, _ in digits)
        x0, y0, x1, y1 = line[0][0], min(g[1] for g in line), line[-1][2], max(g[3] for g in line)
        results.append((text, ((x0+pix.x)/zoom, (y0+pix.y)/zoom, (x1+pix.x)/zoom, (y1+pix.y)/zoom), confidence))
    return results


def trace(bounds, segments):
    return LeaderGraph(segments).trace(bounds)


def _read_small(sheet, box, tiny):
    """Re-render only small aligned glyph groups. Keep the original PDF coordinates."""
    if not tiny:
        return
    display = sheet.get_displaylist()
    scale = 10
    for area in tiny:
        crop = (area + (-1, -1, 1, 1)) & box
        pix = display.get_pixmap(clip=crop, matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY)
        matches = recognize(pix, scale, minimum=2.6)
        if len(matches) == 1:
            text, bounds, score = matches[0]
            if score >= .88 and max(abs(a-b) for a,b in zip(area, bounds)) <= .8:
                yield text, bounds, score


def detect(sheet, box):
    zoom = min(4, 3200/box.width, 1800/box.height)
    if zoom < 2:
        return []
    pix = sheet.get_pixmap(clip=box, matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY)
    tiny = []
    matches = recognize(pix, zoom, tiny=tiny)
    matches.extend(_read_small(sheet, box, tiny))
    if not matches or len(matches) > 200:
        return []
    segments = set()
    bodies = PartContours(box)
    for path in sheet.get_cdrawings():
        if path["type"] in ("s", "fs") and bodies.add(path):
            continue
        if path["type"] == "s":
            for item in path["items"]:
                if item[0] == "l" and dist(item[1], item[2]) >= 2.5:
                    a,z = item[1:]
                    if fitz.Point(a) in box and fitz.Point(z) in box:
                        segments.add((a,z))
    graph = LeaderGraph(segments, bodies)
    def uv(p):
        return [round((p[0]-box.x0)/box.width,5),round((p[1]-box.y0)/box.height,5)]
    result = []
    for text, bounds, score in matches:
        path = graph.trace(bounds)
        result.append(dict(label=text, box=uv(bounds[:2])+uv(bounds[2:]),
                           line=[uv(p) for p in path], similarity=round(score,3)))
    return result
