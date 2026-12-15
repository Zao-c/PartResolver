"""Resource budgets for untrusted OOXML procurement workbooks.

The ZIP directory and worksheet coordinates are checked before openpyxl
expands shared strings or constructs sparse rows. These are deterministic
input budgets, not a replacement for process-level memory/time isolation.
"""
from __future__ import annotations

import io
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from openpyxl.utils.cell import column_index_from_string, coordinate_from_string
from openpyxl.utils.exceptions import CellCoordinatesException

MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_EXPANDED_BYTES = 128 * 1024 * 1024
MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_MEMBERS = 512
MAX_SHEETS = 32
MAX_COLUMNS = 256
MAX_PHYSICAL_ROW = 50_000
MAX_CELLS = 500_000
MAX_AUDIT_ROWS = 5_000
MAX_FIELD_CHARS = 4096
MAX_PART_CHARS = 128

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class AuditInputError(ValueError):
    """The workbook cannot be audited within the input contract."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _limit(message):
    raise AuditInputError("workbook_resource_limit", message)


def _check_coordinates(reference):
    try:
        column, row = coordinate_from_string(reference)
        column = column_index_from_string(column)
    except (CellCoordinatesException, ValueError) as exc:
        raise AuditInputError("workbook_format", "工作簿包含无效单元格坐标") from exc
    if column > MAX_COLUMNS or row > MAX_PHYSICAL_ROW:
        _limit("工作表行列范围超出解析预算")


def _inspect_xml(raw, stats):
    # OOXML has no legitimate DTD; reject it before parsing, including UTF-16.
    if b"<!DOCTYPE" in raw.replace(b"\x00", b"").upper():
        raise AuditInputError("workbook_format", "工作簿 XML 必须使用标准 OOXML 格式")
    events = ElementTree.iterparse(io.BytesIO(raw), events=("start", "end"))
    _, root = next(events)
    if root.tag != _NS + "worksheet":
        return
    stats["sheets"] += 1
    if stats["sheets"] > MAX_SHEETS:
        _limit("工作表数量超出解析预算")
    physical_rows = 0
    row_cells = 0
    for event, elem in events:
        if event == "start" and elem.tag == _NS + "row":
            physical_rows += 1
            row_cells = 0
            row = elem.get("r")
            if row is not None and (not row.isascii() or not row.isdigit() or len(row) > 6
                                    or not 1 <= int(row) <= MAX_PHYSICAL_ROW):
                _limit("工作表行号超出解析预算")
            if physical_rows > MAX_PHYSICAL_ROW:
                _limit("工作表行数超出解析预算")
        elif event == "start" and elem.tag == _NS + "c":
            row_cells += 1
            stats["cells"] += 1
            if row_cells > MAX_COLUMNS or stats["cells"] > MAX_CELLS:
                _limit("工作簿单元格数量超出解析预算")
            if elem.get("r") is not None:
                _check_coordinates(elem.get("r"))
        elif event == "end" and elem.tag == _NS + "c":
            if elem.find(_NS + "f") is not None:
                cached = elem.find(_NS + "v")
                if cached is None or cached.text in (None, ""):
                    stats["formulas_without_cache"] += 1
            elem.clear()
        elif event == "end" and elem.tag == _NS + "row":
            elem.clear()


def inspect_workbook(source, max_bytes=MAX_ARCHIVE_BYTES):
    """Return archive budgets and missing-cache count; leave streams rewound."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    elif not hasattr(source, "read"):
        source = Path(source)
        if not source.is_file():
            raise AuditInputError("workbook_not_found", "料表文件不存在")
        if source.suffix.lower() not in (".xlsx", ".xlsm"):
            raise AuditInputError("workbook_format", "仅支持 .xlsx/.xlsm")
    stream = hasattr(source, "read")
    stats = {"sheets": 0, "cells": 0, "formulas_without_cache": 0}
    try:
        if stream:
            source.seek(0, 2)
            size = source.tell()
            source.seek(0)
        else:
            size = source.stat().st_size
        if not 0 < size <= min(max_bytes, MAX_ARCHIVE_BYTES):
            _limit("料表文件大小超出解析预算")
        with ZipFile(source) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS or len({m.filename for m in members}) != len(members):
                _limit("工作簿压缩包条目数量或结构超出解析预算")
            if sum(m.file_size for m in members) > MAX_EXPANDED_BYTES:
                _limit("工作簿解压大小超出解析预算")
            for member in members:
                if member.file_size > MAX_MEMBER_BYTES or member.flag_bits & 1:
                    _limit("工作簿包含超限或加密条目")
                if member.filename.lower().endswith((".xml", ".rels")):
                    _inspect_xml(archive.read(member), stats)
        if not stats["sheets"]:
            raise AuditInputError("workbook_format", "请选择含工作表的标准 OOXML 工作簿")
    except AuditInputError:
        raise
    except (BadZipFile, ElementTree.ParseError, OSError, RuntimeError, ValueError,
            NotImplementedError, StopIteration) as exc:
        raise AuditInputError("workbook_format", "工作簿格式无效或内容损坏") from exc
    finally:
        if stream:
            source.seek(0)
    return stats
