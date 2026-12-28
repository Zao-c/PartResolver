"""Compare drawing interiors for already authorized catalogue candidates."""
import base64
from contextlib import closing
from itertools import combinations
import re

import fitz

from . import catalogue
from .assembly import drawing_from_words
from .document_import import Problem

# Restrict comparison to central linework; omit header and bottom title blocks.
CROP = (.04, .12, .96, .74)
# Include peripheral labels above the comparison area. Keep the bottom title block out.
READING = (.04, .08, .96, .74)
CELLS = ("左上", "上中", "右上", "左中", "中央", "右中", "左下", "下中", "右下")


def sheet_box(pdf, row, crop=CROP):
    index = row["page"] - 1
    if index <= 0 or index >= len(pdf) or not row["drawing"]:
        raise Problem("no_sheet", "缺少可核验的对应图面，请核对原册", 409)
    table = pdf[index]
    sheet = pdf[index-1]
    refs = re.findall(r"Drawing file:\s*([^\s.]+)\.(?:hpgl|eps)\b", sheet.get_text(), re.I)
    if (refs != [row["drawing"]] or sheet.rotation or
            drawing_from_words(table.get_text("words"), table.rect.height) != row["drawing"]):
        raise Problem("unverified_sheet", "无法核对装配图与明细页的对应关系", 409)
    w, h = sheet.rect.width, sheet.rect.height
    box = fitz.Rect(*(n*dim for n,dim in zip(crop, (w,h,w,h))))
    return sheet, box


def interior(pdf, row, crop=CROP):
    sheet, box = sheet_box(pdf, row, crop)
    zoom = min(1240/box.width, 720/box.height)
    return sheet.get_pixmap(clip=box, matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY)


def callouts(pdf, row, positions):
    try:
        from .callouts import detect
    except ImportError:
        return {"vision": "unavailable", "marks": []}
    sheet, box = sheet_box(pdf, row, READING)
    marks = detect(sheet, box)
    for mark in marks:
        matching = positions.get(str(int(mark["label"])), [])
        mark["positions"] = sorted({item["position"] for item in matching})
        mark["items"] = matching
    return {"vision": "review", "marks": marks}


def tiles(pix, reading=False):
    # Average small patches first, to reduce sensitivity to pixel-level shifts.
    copy = fitz.Pixmap(pix, 0)
    if reading:
        # Mask the extra margins for comparison but keep the displayed 3x3 coordinates.
        top = int(copy.height*(CROP[1]-READING[1])/(READING[3]-READING[1]))
        copy.set_rect(fitz.IRect(copy.x, copy.y, copy.x+copy.width, copy.y+top), (255,))
    copy.shrink(3)
    raw = copy.samples
    w, h = copy.width, copy.height
    grid = [bytearray() for _ in CELLS]
    for y in range(h):
        for x in range(w):
            grid[(3*y//h)*3 + 3*x//w].append(255 - raw[y*w + x])
    return grid


def difference(a, b):
    if len(a) != len(b) or not a:
        raise ValueError("Grid shape mismatch")
    return sum(abs(x-y) for x, y in zip(a,b)) / len(a)


def compare(version, ids):
    if not re.fullmatch(r"[0-9]{1,10}(?:,[0-9]{1,10}){1,4}", ids):
        raise Problem("bad_rows", "请选择 2 至 5 个候选")
    keys = list(map(int, ids.split(",")))
    if len(set(keys)) != len(keys):
        raise Problem("repeat_row", "请勿重复选择同一行")
    path, entry = catalogue.source(version)
    with closing(catalogue.open_index(entry)) as conn:
        rows = [conn.execute("SELECT * FROM item WHERE id=?", (k,)).fetchone() for k in keys]
        positions = {}
        for page in {r["page"] for r in rows if r}:
            mapping = positions[page] = {}
            for rid, pos, part in conn.execute("SELECT id,pos,part FROM item WHERE page=?", (page,)):
                if pos and pos.isascii() and pos.isdecimal():
                    mapping.setdefault(str(int(pos)), []).append(dict(id=rid,position=pos,part=part))
    if not all(rows):
        raise Problem("missing_row", "选中行不在该版本中", 404)
    if len({r["part"] for r in rows}) != 1:
        raise Problem("unrelated", "只能对比同一料号的候选图纸")
    panels, grids = [], []
    shape = None
    with fitz.open(stream=catalogue.snapshot(path,entry), filetype="pdf") as pdf:
        for row in rows:
            pix = interior(pdf, row, READING)
            if panels and shape != (pix.width, pix.height):
                raise Problem("shape_mismatch", "图幅不一致，请核对原册", 409)
            shape = pix.width, pix.height
            panels.append(dict(row_id=row["id"], png=base64.b64encode(pix.tobytes("png")).decode("ascii"),
                               **callouts(pdf, row, positions[row["page"]])))
            grids.append(tiles(pix, reading=True))
    pairs = []
    for i, j in combinations(range(len(grids)), 2):
        scores = [difference(a,b) for a,b in zip(grids[i], grids[j])]
        strongest = scores.index(max(scores))
        pairs.append(dict(left=i, right=j, region=strongest if max(scores)>0 else None,
                          differences=[round(v, 4) for v in scores]))
    return dict(panels=panels, pairs=pairs, labels=CELLS, status="review_required")
