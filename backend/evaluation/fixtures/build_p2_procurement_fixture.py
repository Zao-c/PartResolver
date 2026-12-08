# -*- coding: utf-8 -*-
"""Build backend/evaluation/fixtures/p2_procurement_audit.xlsx and its truth file.

Why a generator and not a checked-in spreadsheet alone
-----------------------------------------------------
The fixture only means something if every "normal" row really can be cited and
every planted defect really is a defect. Both facts come from the evidence
database, so they are COMPUTED here and written into the truth file:

  * a normal row copies a real active-issue BOM row (part, description,
    quantity) and is therefore auditable;
  * a typo is a real part number with one character changed, verified to be
    absent from the dictionary;
  * an unknown part is verified absent and verified to be far from every real
    part, so it cannot be confused with a typo;
  * an outdated row declares the issue whose lifecycle_state is not "current";
  * expected PDF pages come from the same catalogue rows, never from a literal.

The workbook therefore rebuilds identically from the frozen database. Run:

    python backend/evaluation/fixtures/build_p2_procurement_fixture.py

Determinism: sampling walks the part pool in sorted order with a fixed stride,
so a rerun on the same database produces the same workbook.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

FIXTURE_DIR = Path(__file__).resolve().parent
APP_DIR = FIXTURE_DIR.parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font  # noqa: E402

from partresolver import cross_doc_audit as cda  # noqa: E402

XLSX_PATH = FIXTURE_DIR / "p2_procurement_audit.xlsx"
TRUTH_PATH = FIXTURE_DIR / "p2_procurement_audit.truth.json"

# Two sheets, two header languages. The audit maps columns by normalised alias,
# so the same module must read both without a per-sheet branch.
SHEETS = (
    {
        "title": "采购申请",
        "headers": ("料号", "名称", "所属装配", "位号", "版次", "申请数量", "申请人", "备注"),
    },
    {
        "title": "Maintenance",
        "headers": ("Part Number", "Description", "Assembly", "Position", "Issue",
                    "Qty", "Requester", "Note"),
    },
)

NORMAL_ROWS_PER_SHEET = 18
STRIDE = 97          # walk the sorted part pool with a fixed stride
REQUESTERS = ("张伟", "李娜", "王强", "Chen Wei", "Priya S.")


def _row(headers, part, description, assembly, position, issue, quantity, requester, note):
    return {
        "料号": part, "名称": description, "所属装配": assembly, "位号": position,
        "版次": issue, "申请数量": quantity, "申请人": requester, "备注": note,
        "Part Number": part, "Description": description, "Assembly": assembly,
        "Position": position, "Issue": issue, "Qty": quantity,
        "Requester": requester, "Note": note,
    }


def _digit_variant(part_key, index):
    """Deterministic ONE-DIGIT substitution on a real part number.

    Only digits are touched: replacing the hyphen would model a formatting
    problem rather than the transcription error a buyer actually makes.
    """
    digits = [position for position, char in enumerate(part_key) if char.isdigit()]
    if not digits:
        raise ValueError("part number has no digit: %r" % part_key)
    position = digits[(4 + index) % len(digits)]
    original = part_key[position]
    replacement = str((int(original) + 3) % 10)
    return part_key[:position] + replacement + part_key[position + 1:]


def _fabricate_unknown_parts(index, count=2):
    """Invent part numbers that are provably absent from the dictionary.

    Shape is taken from the data, not from a literal: the dominant part-number
    length and the '-' separator are measured, then a 99-prefix (not used by
    the catalogue) is walked upward until the number is absent AND far enough
    from every real part to be an unknown rather than a typo.
    """
    lengths = {}
    for part in index.part_pool:
        lengths[len(part)] = lengths.get(len(part), 0) + 1
    width = max(lengths, key=lengths.get)
    separator = "-" if any("-" in part for part in index.part_pool) else ""
    tail = width - len(separator) - 6
    made = []
    serial = 1
    while len(made) < count:
        candidate = "99%05d%s%s" % (serial, separator, str(9000 + serial).zfill(tail - 2))
        serial += 1
        if len(candidate) < 9 or candidate in index.by_part:
            continue
        best = index.nearest_parts(candidate, 1, 0.0)
        if best and best[0][0] >= index.policy["typo_min_similarity"]:
            continue
        made.append(candidate)
    return made


def _build_plan(index):
    """Decide every fixture row up front, with the verification built in."""
    current_id = index.current["document_version_id"]
    active = [row for row in
              sorted((entry for entry in index.by_part.items()),
                     key=lambda item: item[0])]
    # Collect citation-ready occurrences of the current issue only.
    candidates = []
    for part_key, rows in active:
        rows = [row for row in rows if row["document_version_id"] == current_id]
        if not rows:
            continue
        rows.sort(key=lambda row: (row["pdf_page"] or 0, row["bom_pos"] or ""))
        row = rows[0]
        if not row.get("description") or not row.get("quantity"):
            continue
        # A row whose position or printed page is empty cannot carry a complete
        # two-sided citation, so it is not a fair baseline for a NORMAL line.
        if not row.get("bom_pos") or not row.get("printed_page"):
            continue
        candidates.append(row)
    if len(candidates) < NORMAL_ROWS_PER_SHEET * 2 + 40:
        raise SystemExit("not enough citation-ready rows in the current issue: %d"
                         % len(candidates))

    normal, anomalies = [], []
    used = set()

    def take(offset):
        row = candidates[(offset * STRIDE) % len(candidates)]
        if row["part_number"] in used:
            row = candidates[(offset * STRIDE + 1) % len(candidates)]
        used.add(row["part_number"])
        return row

    cursor = 0
    for sheet_index, sheet in enumerate(SHEETS):
        for item in range(NORMAL_ROWS_PER_SHEET):
            row = take(cursor)
            cursor += 1
            normal.append({
                "sheet": sheet["title"],
                "row": _row(sheet["headers"], row["part_number"], row["description"],
                            row["assembly_number"], row["bom_pos"],
                            index.current["issue"], row["quantity"],
                            REQUESTERS[(cursor) % len(REQUESTERS)],
                            "正常请购" if sheet_index == 0 else "routine spare"),
                "kind": "normal",
                "occurrence": row,
                "note": "active issue, catalogue description and BOM quantity copied verbatim",
            })

    # ---- planted defects -------------------------------------------------
    # 1-2) two typo rows: one substitution on a real part, absent from the dict.
    for offset in (len(candidates) - 3, len(candidates) - 11):
        source = candidates[offset % len(candidates)]
        written = None
        for attempt in range(40):
            candidate = _digit_variant(source["part_number"], attempt + offset)
            if candidate in index.by_part:
                continue
            best = index.nearest_parts(candidate, 1, 0.0)
            if (best and best[0][1] == source["part_number"]
                    and best[0][0] >= index.policy["typo_min_similarity"]):
                written = candidate
                break
        if written is None:
            raise SystemExit("could not plant a typo near %r" % source["part_number"])
        anomalies.append({
            "sheet": SHEETS[0]["title"], "kind": cda.PART_TYPO,
            "written": written, "source": source,
            "note": "last digit of %r changed -> %r (absent from dictionary)"
                    % (source["part_number"], written),
        })

    # 3-4) two unknown part numbers, verified far from every real part. The
    # numbers are DERIVED (a 99-prefixed sequential shape the dictionary does
    # not use) and then verified, rather than trusted.
    unknown_numbers = _fabricate_unknown_parts(index, count=2)
    for offset, written in zip((len(candidates) - 29, len(candidates) - 61), unknown_numbers):
        best = index.nearest_parts(written, 1, 0.0)
        if written in index.by_part:
            raise SystemExit("planted unknown part unexpectedly exists: %r" % written)
        if best and best[0][0] >= index.policy["typo_min_similarity"]:
            raise SystemExit("planted unknown part %r is too close to %r" % (written, best[0][1]))
        source = candidates[offset % len(candidates)]
        nearest = index.nearest_parts(written, 1, 0.0)
        anomalies.append({
            "sheet": SHEETS[1]["title"], "kind": cda.PART_NOT_FOUND,
            "written": written, "source": source,
            "candidate": nearest[0][1] if nearest else None,
            "note": "fabricated number; nearest real part %r at similarity %.3f"
                    % (nearest[0][1], nearest[0][0]) if nearest else "fabricated number",
        })

    # 5-6) two outdated-issue rows: declare the superseded issue.
    stale = [entry for entry in index.versions
             if not index.is_current(entry)]
    if not stale:
        raise SystemExit("database has no superseded issue to reference")
    stale_version = stale[0]
    for offset in (len(candidates) - 43, len(candidates) - 77):
        source = candidates[offset % len(candidates)]
        anomalies.append({
            "sheet": SHEETS[1]["title"], "kind": cda.ISSUE_OUTDATED,
            "written": source["part_number"], "source": source,
            "declared_issue": stale_version["issue"],
            "note": "declares issue %r (lifecycle_state=%r) instead of the current issue"
                    % (stale_version["issue"], stale_version["lifecycle_state"]),
        })

    # 7-8) two over-quantity rows: five times the installed quantity.
    for offset in (len(candidates) - 5, len(candidates) - 53):
        source = candidates[offset % len(candidates)]
        anomalies.append({
            "sheet": SHEETS[0]["title"], "kind": cda.QTY_EXCEEDS_BOM,
            "written": source["part_number"], "source": source,
            "quantity": float(source["quantity"]) * 5,
            "note": "requests 5x the BOM quantity %s" % source["quantity"],
        })

    # 9-10) two description rewrites: a different specification of the same part.
    rewrites = (
        "HEXAGON BOLT M16X60 STAINLESS STEEL A4",
        "BALL BEARING 20X47X14 MM SEALED",
    )
    for offset, rewrite in zip((len(candidates) - 17, len(candidates) - 71), rewrites):
        source = candidates[offset % len(candidates)]
        anomalies.append({
            "sheet": SHEETS[0]["title"], "kind": cda.SPEC_MISMATCH,
            "written": source["part_number"], "source": source,
            "description": rewrite,
            "note": "description rewritten to %r while the catalogue says %r"
                    % (rewrite, source["description"]),
        })
    return normal, anomalies


def _sheet_rows(normal, anomalies, sheet_title, headers):
    """Interleave defects into the normal rows at fixed positions."""
    entries = []
    for item in normal:
        if item["sheet"] == sheet_title:
            entries.append(("normal", item))
    for item in anomalies:
        if item["sheet"] == sheet_title:
            entries.append(("defect", item))
    # Defects at every third slot keeps the sheet readable and non-trivial.
    defects = [entry for entry in entries if entry[0] == "defect"]
    normals = [entry for entry in entries if entry[0] == "normal"]
    merged, defect_index = [], 0
    for position, entry in enumerate(normals):
        if defect_index < len(defects) and position % 4 == 2:
            merged.append(defects[defect_index])
            defect_index += 1
        merged.append(entry)
    merged.extend(defects[defect_index:])
    return merged


def build():
    index = cda.EvidenceIndex(None)
    policy = cda.resolve_policy()
    normal, anomalies = _build_plan(index)
    workbook = Workbook()
    workbook.remove(workbook.active)
    truth = {
        "workbook": XLSX_PATH.name,
        "generated_from": {
            "database": str(cda.config.W3_VERSIONS_DB),
            "current_version_id": index.current["document_version_id"],
            "current_issue": index.current["issue"],
            "part_pool_size": len(index.part_pool),
        },
        "policy": {key: policy[key] for key in
                   ("typo_min_similarity", "description_min_similarity",
                    "qty_tolerance_factor", "typo_top_k")},
        "rows": [],
        "counts": {},
    }
    for sheet_index, sheet in enumerate(SHEETS):
        worksheet = workbook.create_sheet(sheet["title"])
        headers = sheet["headers"]
        worksheet.append(list(headers))
        for cell in worksheet[1]:
            cell.font = Font(bold=True)
            cell.alignment = Alignment(horizontal="center")
        merged = _sheet_rows(normal, anomalies, sheet["title"], headers)
        for offset, (kind, item) in enumerate(merged, start=2):
            if kind == "normal":
                source = item["occurrence"]
                values = item["row"]
                entry = {
                    "sheet": sheet["title"], "row": offset, "hint": "%s normal line" % source["part_number"],
                    "expected_code": None,
                    "part_number": source["part_number"],
                    "expect_pdf_page": source["pdf_page"],
                    "expect_occurrence_id": source["occurrence_id"],
                    "expect_assembly_number": source["assembly_number"],
                    "expect_bom_pos": source["bom_pos"],
                    "note": item["note"],
                }
            else:
                source = item["source"]
                if item["kind"] == cda.ISSUE_OUTDATED:
                    issue = item["declared_issue"]
                elif item["kind"] == cda.SPEC_MISMATCH:
                    issue = index.current["issue"]
                else:
                    issue = index.current["issue"]
                quantity = item.get("quantity", source["quantity"])
                description = item.get("description", source["description"])
                values = _row(headers, item["written"], description,
                              source["assembly_number"], source["bom_pos"], issue,
                              quantity, REQUESTERS[offset % len(REQUESTERS)], "复核")
                if item["kind"] == cda.PART_NOT_FOUND:
                    # The part does not exist, so there IS no true page for it.
                    # The citation may only point at the nearest real candidate,
                    # and that is what gets checked -- nothing is invented here.
                    expect_page = None
                    expect_occurrence = None
                    expect_candidate = item.get("candidate")
                else:
                    expect_page = source["pdf_page"]
                    expect_occurrence = source["occurrence_id"]
                    expect_candidate = None
                entry = {
                    "sheet": sheet["title"], "row": offset, "hint": item["kind"],
                    "expected_code": item["kind"],
                    "part_number": item["written"],
                    "true_part_number": source["part_number"],
                    "expect_pdf_page": expect_page,
                    "expect_occurrence_id": expect_occurrence,
                    "expect_candidate_part": expect_candidate,
                    "expect_assembly_number": source["assembly_number"],
                    "expect_bom_pos": source["bom_pos"],
                    "note": item["note"],
                }
            worksheet.append([values.get(name) for name in headers])
            truth["rows"].append(entry)
        worksheet.freeze_panes = "A2"
        for column, header in zip("ABCDEFGH", headers):
            worksheet.column_dimensions[column].width = max(12, len(str(header)) * 2 + 6)
    counts = {}
    for entry in truth["rows"]:
        key = entry["expected_code"] or "NORMAL"
        counts[key] = counts.get(key, 0) + 1
    truth["counts"] = counts
    truth["total_rows"] = len(truth["rows"])
    workbook.save(XLSX_PATH)
    index.close()
    TRUTH_PATH.write_text(json.dumps(truth, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
    return truth


if __name__ == "__main__":
    built = build()
    print("wrote %s" % XLSX_PATH)
    print("wrote %s" % TRUTH_PATH)
    print("rows=%d counts=%s" % (built["total_rows"], built["counts"]))
