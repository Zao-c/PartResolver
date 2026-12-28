"""Extract a catalogue's group description without reading page/part identifiers."""
import re

DRAWING = re.compile(r"[A-Z]?\d+-\d+_\d+_[A-Z0-9]+")


def fragment_matcher(query):
    """Preserve model codes. In particular 0200S must never match 0200SQ."""
    if not re.fullmatch(r"[A-Z0-9]+(?:[ /-][A-Z0-9]+)*", query):
        return None
    if max(map(len, re.findall("[A-Z0-9]+", query))) < 4:
        return None
    expression = re.compile(r"(?<![A-Z0-9])" + re.escape(query) + r"(?![A-Z0-9])")
    return lambda title: int(bool(expression.search(title)))


def drawing_from_words(words, height):
    anchors = [w for w in words if w[4] == "Drawing:" and w[1] < .2 * height]
    if len(anchors) != 1:
        return ""
    anchor = anchors[0]
    refs = {w[4] for w in words if w[0] > anchor[2] and abs(w[1] - anchor[1]) < 3
            and DRAWING.fullmatch(w[4])}
    return refs.pop() if len(refs) == 1 else ""


def parent_position_from_words(words, height, parent):
    if not parent:
        return ""
    positions = {words[i+2][4] for i, word in enumerate(words[:-2])
                 if word[4] == parent and word[1] > .8 * height
                 and words[i+1][4] == "Pos." and abs(words[i+2][1] - word[1]) < 3
                 and re.fullmatch(r"\d{3,}", words[i+2][4])}
    return positions.pop() if len(positions) == 1 else ""


def parent_from_words(words, height):
    """Read only a unique reference in the Used-In footer cell."""
    anchors = [w for w in words if w[4] == "Used-In" and w[1] > .8 * height]
    if len(anchors) != 1:
        return ""
    left, top = anchors[0][:2]
    right = [w[0] for w in words if w[4] == "Group" and w[0] > left and abs(w[1]-top) < 3]
    if not right:
        return ""
    refs = {w[4] for w in words if left-2 <= w[0] < min(right)-2 and top+8 <= w[1] < .975*height
            and re.fullmatch(r"[A-Z]?\d+-\d{4}", w[4])}
    return refs.pop() if len(refs) == 1 else ""


def section_label(text):
    title = normalize(text)
    title = re.sub(r"\s*\(SEE DRAWING ON PAGE[^)]*\)", "", title)
    title = re.sub(r"\s*\(CONT'D\)", "", title).strip()
    if title == "-" or "PAGE" in title or len(title) > 300:
        return ""
    return title


def sections_for_rows(sheet, words, lines):
    """Read typographic headings in column order, resetting at every new page."""
    starts = sorted((w[0], w[1]) for w in words if w[4] == "Pos" and w[1] < sheet.rect.height*.2)
    headings = []
    for block in sheet.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            x, y = line["bbox"][:2]
            if not any(abs(x-left) < 3 and top+5 < y < .86*sheet.rect.height for left, top in starts):
                continue
            if not (line["spans"][0]["flags"] & 16):
                continue
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                headings.append((x, y, text))
    events = headings + [(*row["row_bbox"][:2], i) for i, row in enumerate(lines)]
    result = [""] * len(lines)
    title = ""
    last = None
    if not starts:
        return result
    def order(event):
        return min(starts, key=lambda a: abs(a[0]-event[0]))[0], event[1]
    for x, y, token in sorted(events, key=order):
        if isinstance(token, int):
            result[token] = section_label(title)
            last = None
        else:
            wrap = last and abs(x-last[0]) < 3 and y-last[1] < 14
            title = title + " " + token if wrap else token
            last = (x, y)
    return result


def normalize(text):
    return " ".join(text.upper().split())


def introduction_pages(outline):
    """Only omit a bounded top-level introduction, never infer it from page numbers."""
    sections = [(normalize(title), page) for level, title, page in outline if level == 1]
    for (title, first), (_, end) in zip(sections, sections[1:]):
        if title in {"INTRODUCTION", "I INTRODUCTION", "INTRODUCTION PAGES"} and 0 < first < end:
            return range(first, end)
    return range(0)


def title_from_words(words, height):
    # Accept only a labelled footer cell. A page can contain multiple miniatures.
    anchors = []
    for index, word in enumerate(words[:-1]):
        x, y, _, _, text = word[:5]
        following = words[index + 1]
        if text != "Group" or following[4] != "Description" or y < height * 0.8:
            continue
        ends = [w[0] for w in words if w[4] == "Used-In" and w[0] > x and abs(w[1] - y) < 3]
        if ends:
            anchors.append((x, y, min(ends)))
    if len(anchors) != 1:
        return ""
    left, top, right = anchors[0]
    cell = [w for w in words if left - 2 <= w[0] < right - 2 and top + 8 <= w[1] < height * 0.975]
    return normalize(" ".join(w[4] for w in sorted(cell, key=lambda w: (round(w[1]), w[0]))))
