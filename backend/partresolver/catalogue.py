"""Hash-pinned private catalogue indexing and exact lookup. No user-supplied paths."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

from . import bom_page, config, sources
from .assembly import introduction_pages, normalize, title_from_words
from .assembly import parent_from_words, sections_for_rows, section_label
from .assembly import DRAWING, drawing_from_words, parent_position_from_words
from .assembly import fragment_matcher
from .document_import import MAX_PAGES, MAX_ROWS, Problem

INDEX = config.ROOT / "data/private/catalogue-index"
SCHEMA = """
CREATE TABLE sheet_meta (version TEXT, sha TEXT, configuration TEXT, pages INTEGER);
CREATE TABLE item (id INTEGER PRIMARY KEY, page INTEGER, pos TEXT, part TEXT,
                   quantity INTEGER, description TEXT, bounds TEXT, assembly TEXT NOT NULL DEFAULT '',
                   parent_group TEXT NOT NULL DEFAULT '', section TEXT NOT NULL DEFAULT '',
                   drawing TEXT NOT NULL DEFAULT '', parent_position TEXT NOT NULL DEFAULT '');
CREATE INDEX by_part ON item(part, page, pos);
"""


def registered():
    registry = sources.ActiveRegistry.get()
    return {
        item["catalogue_version"]: item
        for item in registry["entries"]
        if item.get("catalogue_version") and item.get("kind") == "industrial_manual_pdf"
    }


def source(version):
    entry = registered().get(version)
    if entry is None:
        raise Problem("unknown_version", "该册未登记", 404)
    path = (config.ROOT / entry["path"]).resolve()
    try:
        if not path.is_relative_to(config.ROOT / "data/private"):
            raise sources.SourceNotAuthorized("not private")
        for permission in ("read_local", "index"):
            authorized = sources.require_path(path, permission, "local_catalogue")
            if authorized != entry:
                raise sources.SourceNotAuthorized("registry mismatch")
    except sources.SourceNotAuthorized as exc:
        raise Problem("not_authorized", "该册没有本地索引授权", 403) from exc
    return path, entry


def snapshot(path, entry):
    content = path.read_bytes()
    if sha256(content).hexdigest() != entry["sha256"]:
        raise Problem("source_changed", "文件与登记版本不一致", 409)
    return content


def index_path(entry):
    digest = entry["sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise Problem("bad_registry", "登记摘要不可用", 409)
    return INDEX / (digest + ".sqlite")


def build(version):
    """Offline administrator operation. Only a complete build becomes searchable."""
    import fitz

    path, entry = source(version)
    content = snapshot(path, entry)
    db = index_path(entry)
    db.parent.mkdir(parents=True, exist_ok=True)
    tmp = db.with_suffix("." + uuid4().hex + ".tmp")
    try:
        with closing(sqlite3.connect(tmp)) as conn, fitz.open(stream=content, filetype="pdf") as pdf:
            if pdf.needs_pass or not pdf.page_count:
                raise Problem("invalid_pdf", "无法读取登记图册")
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT INTO sheet_meta VALUES (?,?,?,?)",
                (version, entry["sha256"], entry["configuration"], pdf.page_count),
            )
            total = 0
            excluded = introduction_pages(pdf.get_toc())
            omitted = 0
            for first in range(0, pdf.page_count, MAX_PAGES):
                rows = []
                for idx in range(first, min(first + MAX_PAGES, pdf.page_count)):
                    sheet = pdf[idx]
                    lines = bom_page.extract_sheet(sheet, idx + 1)["lines"]
                    if idx + 1 in excluded:
                        omitted += len(lines)
                        continue
                    if not lines:
                        continue
                    words = sheet.get_text("words")
                    title = title_from_words(words, sheet.rect.height)
                    parent = parent_from_words(words, sheet.rect.height)
                    drawing = drawing_from_words(words, sheet.rect.height)
                    parent_position = parent_position_from_words(words, sheet.rect.height, parent)
                    for row, section in zip(lines, sections_for_rows(sheet, words, lines)):
                        rows.append(
                            (
                                total + omitted + len(rows) + 1,  # preserve existing evidence links
                                idx + 1,
                                row["position"],
                                row["part_number"],
                                row["quantity"],
                                row["description"],
                                json.dumps(row["row_bbox"]),
                                title,
                                parent,
                                section,
                                drawing,
                                parent_position,
                            )
                        )
                        if len(rows) > MAX_ROWS:
                            raise Problem("row_limit", "单批超过行数上限")
                conn.executemany(
                    "INSERT INTO item(id,page,pos,part,quantity,description,bounds,assembly,parent_group,section,"
                    "drawing,parent_position) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows
                )
                total += len(rows)
                conn.commit()
            if not total:
                raise Problem("no_rows", "没有识别到可用的零件行")
            report = {
                "version": version,
                "rows": total,
                "with_drawing": conn.execute("SELECT COUNT(*) FROM item WHERE drawing<>''").fetchone()[0],
                "with_parent_position": conn.execute("SELECT COUNT(*) FROM item WHERE parent_position<>''").fetchone()[0],
                "with_parent": conn.execute("SELECT COUNT(*) FROM item WHERE parent_group<>''").fetchone()[0],
                "with_section": conn.execute("SELECT COUNT(*) FROM item WHERE section<>''").fetchone()[0],
                "intro_rows_omitted": omitted,
                "with_assembly": conn.execute("SELECT COUNT(*) FROM item WHERE assembly<>''").fetchone()[0],
                "pages": pdf.page_count,
                "parts": conn.execute("SELECT COUNT(DISTINCT part) FROM item").fetchone()[0],
            }
        tmp.replace(db)
        return report
    finally:
        tmp.unlink(missing_ok=True)


def open_index(entry):
    db = index_path(entry)
    if not db.is_file():
        raise Problem("index_missing", "需先在本机建立该版本的索引", 409)
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        meta = conn.execute("SELECT * FROM sheet_meta").fetchone()
        required = {"assembly", "parent_group", "section", "drawing", "parent_position"}
        if not required <= {r[1] for r in conn.execute("PRAGMA table_info(item)")}:
            raise Problem("legacy_index", "请重建图册索引以启用装配图号和上级位号", 409)
        if not meta or (meta["version"], meta["sha"], meta["configuration"]) != (
            entry["catalogue_version"],
            entry["sha256"],
            entry["configuration"],
        ):
            raise Problem("index_mismatch", "请重建版本索引", 409)
        return conn
    except Exception:
        conn.close()
        raise


def versions():
    choices = []
    for version in registered():
        try:
            path, entry = source(version)
        except Problem:
            continue
        if path.is_file() and index_path(entry).is_file():
            choices.append({"version": version, "configuration": entry["configuration"]})
    return choices


def lookup(text, version=None, configuration=None, offset=0, *, position="", pdf_page="", assembly="",
           parent_group="", section="", parent_position="", drawing="", section_mode="exact"):
    part = text.strip().upper()
    if not bom_page.PART_NUMBER_RE.fullmatch(part) or len(part) > 48:
        raise Problem("invalid_part", "请使用完整料号")
    if not version:
        options = versions()
        if configuration:
            options = [v for v in options if v["configuration"] == configuration]
        if len(options) != 1 or not configuration:
            return {"status": "clarify", "options": options, "candidates": []}
        version = options[0]["version"]
    path, entry = source(version)
    if configuration and configuration != entry["configuration"]:
        raise Problem("configuration_conflict", "配置与图册不符", 409)
    if not path.is_file() or sources.sha256_file(path) != entry["sha256"]:
        raise Problem("source_changed", "请复核登记图册", 409)
    if not str(offset).isascii() or not str(offset).isdigit() or len(str(offset)) > 7:
        raise Problem("invalid_offset", "分页参数不正确")
    filters = ["part=?"]
    params = [part]
    position = position.strip().upper()
    if position:
        if len(position) > 32 or not position.isascii() or not bom_page.POSITION_RE.fullmatch(position):
            raise Problem("invalid_position", "请输入完整位号，保留前导零")
        filters.append("pos=?")
        params.append(position)
    page = str(pdf_page).strip()
    if page:
        if len(page) > 7 or not page.isascii() or not page.isdigit() or int(page) < 1:
            raise Problem("invalid_page", "请输入从 1 开始的 PDF 页码")
        filters.append("page=?")
        params.append(int(page))
    if len(assembly) > 120 or not assembly.isprintable():
        raise Problem("invalid_assembly", "请输入完整总成名称，最多 120 个字符")
    title = normalize(assembly)
    if title:
        filters.append("assembly=?")
        params.append(title)
    parent = parent_group.strip().upper()
    if parent:
        if not parent.isascii() or len(parent) > 48 or not bom_page.PART_NUMBER_RE.fullmatch(parent):
            raise Problem("invalid_parent", "请输入 Used-In 中的完整上级组号")
        filters.append("parent_group=?")
        params.append(parent)
    upper_pos = parent_position.strip()
    if upper_pos:
        if not (upper_pos.isascii() and upper_pos.isdigit() and 3 <= len(upper_pos) <= 32):
            raise Problem("invalid_parent_position", "请输入 Used-In 的完整上级位号")
        filters.append("parent_position=?")
        params.append(upper_pos)
    ref = drawing.strip().upper()
    if ref:
        if len(ref) > 64 or not ref.isascii() or not DRAWING.fullmatch(ref):
            raise Problem("invalid_drawing", "请输入完整装配图号，含版本后缀")
        filters.append("drawing=?")
        params.append(ref)
    if section_mode not in {"exact", "fragment"}:
        raise Problem("invalid_mode", "请选择完整或部分配置段")
    if len(section) > 300 or not section.isprintable():
        raise Problem("invalid_section", "请输入表内配置段标题，最多 300 字符")
    segment = section_label(section)
    if section.strip() and not segment:
        raise Problem("invalid_section", "请输入可识别的完整配置段标题")
    matcher = None
    if section_mode == "fragment":
        matcher = fragment_matcher(segment)
        if matcher is None:
            raise Problem("invalid_fragment", "请输入完整配置词，至少一个词含四位字母或数字")
        filters.append("section_matches(section)=1")
    elif segment:
        filters.append("section=?")
        params.append(segment)
    where = " AND ".join(filters)
    with closing(open_index(entry)) as conn:
        if matcher:
            conn.create_function("section_matches", 1, matcher, deterministic=True)
        count, positions, pages = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT pos), COUNT(DISTINCT page) FROM item WHERE " + where, params
        ).fetchone()
        clarification = None
        status = "answer" if count else "not_found"
        if count > 1:
            status = "answer_with_options"
            if positions > 1:
                clarification = "请补充图纸位号或完整总成名，或打开原页核对。"
            elif pages > 1:
                clarification = "位号相同，请核对 Used-In 上级位号、装配图号或原页。"
            else:
                clarification = "同页同位号有多行，请核对配置段并打开原页逐行核对。"
        elif not count and len(filters) > 1 and conn.execute(
            "SELECT 1 FROM item WHERE part=? LIMIT 1", (part,)
        ).fetchone():
            status = "constraint_conflict"
            clarification = "本册有此料号，但附加条件未匹配，请核对输入和原图。"
        if matcher and count:
            status = "answer_with_options"
            clarification = "部分配置仅供筛选，请核对完整段名和适用范围。" + (clarification or "")
        rows = conn.execute(
            "SELECT * FROM item WHERE " + where + " ORDER BY page,pos,id LIMIT 25 OFFSET ?", (*params, int(offset))
        )
        candidates = [
            {
                "row_id": r["id"],
                "pdf_page": r["page"],
                "position": r["pos"],
                "assembly": r["assembly"],
                "parent_group": r["parent_group"],
                "parent_position": r["parent_position"],
                "drawing": r["drawing"],
                "section": r["section"],
                "part_number": r["part"],
                "quantity": r["quantity"],
                "description": r["description"],
                "row_bbox": json.loads(r["bounds"]),
                "version": version,
            }
            for r in rows
        ]
    return {
        "status": status,
        "clarification": clarification,
        "configuration": entry["configuration"],
        "version": version,
        "total": count,
        "candidates": candidates,
    }


def evidence(version, row_id):
    import fitz

    path, entry = source(version)
    if not str(row_id).isascii() or not str(row_id).isdigit() or len(str(row_id)) > 10:
        raise Problem("bad_row", "请指定有效行")
    with closing(open_index(entry)) as conn:
        row = conn.execute("SELECT * FROM item WHERE id=?", (int(row_id),)).fetchone()
    if not row:
        raise Problem("missing_row", "没有该条记录", 404)
    with fitz.open(stream=snapshot(path, entry), filetype="pdf") as pdf:
        page = pdf[row["page"] - 1]
        bounds = json.loads(row["bounds"])
        lines = bom_page.extract_sheet(page, row["page"])["lines"]
        if not any(
            r["part_number"] == row["part"] and r["position"] == row["pos"] and r["row_bbox"] == bounds
            for r in lines
        ):
            raise Problem("citation_mismatch", "原页无法核对该行", 409)
        page.draw_rect(fitz.Rect(bounds), color=(1, 0, 0), width=1)
        return page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("versions", nargs="+", choices=sorted(registered()))
    for key in parser.parse_args().versions:
        print(json.dumps(build(key)), flush=True)
