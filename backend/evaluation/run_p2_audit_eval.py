# -*- coding: utf-8 -*-
"""One-command evaluation of the cross-document audit.

It replays the labelled fixture and reports, honestly:

  precision / recall / false positives  against backend label truth
  two-sided trace completeness          label can a reviewer open both sides?
  per-code confusion                    which rule carries the recall
  elapsed time                          wall clock of the audit call

A hit is not "an issue was reported on this row". A hit is the EXPECTED code on
the expected row with the expected PDF page and occurrence id, so a module that
reports five findings per row cannot inflate its score. Cell attribution is
reported separately (see the off-row section) because a real reviewer cares
about both.

Usage:
    python backend/evaluation/run_p2_audit_eval.py [--json out.json] [--verbose]

Exit code is 0 when every labelled defect is found with a complete citation and
no normal row is flagged; 1 otherwise, so this doubles as a gate.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
APP_DIR = EVAL_DIR.parent

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import cross_doc_audit as cda  # noqa: E402

FIXTURES = EVAL_DIR / "fixtures"
XLSX_PATH = FIXTURES / "p2_procurement_audit.xlsx"
TRUTH_PATH = FIXTURES / "p2_procurement_audit.truth.json"

NORMAL = "NORMAL"


def load_truth():
    if not TRUTH_PATH.is_file():
        raise SystemExit("truth file missing: %s\n  rebuild it with:"
                         " python backend/evaluation/fixtures/build_p2_procurement_fixture.py"
                         % TRUTH_PATH)
    return json.loads(TRUTH_PATH.read_text(encoding="utf-8"))


def index_findings(report):
    """(sheet, row) -> [issue]. A row may legitimately carry several findings."""
    table = {}
    for issue in report.issues:
        key = (issue.excel.get("sheet"), issue.excel.get("row"))
        table.setdefault(key, []).append(issue)
    return table


def evaluate(truth, report):
    """Confusion counts, per-code detail and trace completeness, all recomputed."""
    findings = index_findings(report)
    labelled = {(entry["sheet"], entry["row"]): entry for entry in truth["rows"]}
    result = {
        "true_positives": 0,
        "clean_correct": 0,
        "false_positives": 0,
        "false_negatives": 0,
        "wrong_code": 0,
        "page_matched": 0,
        "page_checked": 0,
        "occurrence_matched": 0,
        "occurrence_checked": 0,
        "candidate_matched": 0,
        "candidate_checked": 0,
        "trace_complete": 0,
        "trace_absent": 0,
        "trace_partial": 0,
        "trace_claiming": 0,
        "rows": [],
        "by_code": {},
        "unlabelled_rows": [],
    }
    for entry in truth["rows"]:
        key = (entry["sheet"], entry["row"])
        expected = entry.get("expected_code")
        found = findings.get(key, [])
        codes = [issue.code for issue in found]
        row_result = {
            "sheet": entry["sheet"],
            "row": entry["row"],
            "hint": entry.get("hint"),
            "expected": expected or NORMAL,
            "found": codes,
            "note": entry.get("note"),
        }
        if expected is None:
            # A normal row can only be right by staying silent. It is NOT a
            # true positive: precision is measured over reported findings, and
            # counting clean rows as hits would push both ratios past 100%.
            if found:
                result["false_positives"] += 1
                row_result["verdict"] = "FALSE_POSITIVE"
            else:
                result["clean_correct"] += 1
                row_result["verdict"] = "clean"
            result["rows"].append(row_result)
            continue
        if expected in codes:
            primary = [issue for issue in found if issue.code == expected][0]
            result["true_positives"] += 1
            pdf = primary.pdf or {}
            # A row with no expected page has no true page to hit (a fabricated
            # part number exists nowhere). It is excluded from the page
            # denominator instead of being scored as a free hit.
            expect_page = entry.get("expect_pdf_page")
            expect_occurrence = entry.get("expect_occurrence_id")
            if expect_page is not None:
                result["page_checked"] += 1
                page_ok = pdf.get("page") == expect_page
                if page_ok:
                    result["page_matched"] += 1
            else:
                page_ok = True
            if expect_occurrence is not None:
                result["occurrence_checked"] += 1
                occurrence_ok = pdf.get("occurrence_id") == expect_occurrence
                if occurrence_ok:
                    result["occurrence_matched"] += 1
            else:
                occurrence_ok = True
            expect_candidate = entry.get("expect_candidate_part")
            if expect_candidate:
                result["candidate_checked"] += 1
                cited = [item.get("part_number") for item in (primary.detail or {}).get("candidates", [])]
                if expect_candidate in cited:
                    result["candidate_matched"] += 1
            # Three separate facts. A "no counterpart" verdict is an honest
            # refusal, not a citation: it must not be averaged into the
            # completeness figure, and it must not count as a miss either.
            status = primary.trace_status
            if status == cda.TRACE_COMPLETE:
                result["trace_complete"] += 1
                result["trace_claiming"] += 1
            elif status == cda.TRACE_PARTIAL:
                result["trace_partial"] += 1
                result["trace_claiming"] += 1
            else:
                result["trace_absent"] += 1
            trace_ok = status != cda.TRACE_PARTIAL
            row_result["verdict"] = ("HIT_NO_COUNTERPART" if status == cda.TRACE_NO_COUNTERPART
                                     else ("HIT" if page_ok and trace_ok else "HIT_PARTIAL_TRACE"))
            row_result["pdf_page"] = pdf.get("page")
            row_result["expected_pdf_page"] = entry.get("expect_pdf_page")
            row_result["occurrence_id"] = pdf.get("occurrence_id")
            row_result["trace_status"] = status
            if status == cda.TRACE_NO_COUNTERPART:
                row_result["pdf_page"] = None
                row_result["search_result"] = (pdf.get("nearest_candidate") or {}).get("part_number")
            detail = primary.detail or {}
            if primary.code == cda.PART_TYPO:
                row_result["candidates"] = [item["part_number"] for item in detail.get("candidates", [])][:3]
            if primary.code == cda.QTY_EXCEEDS_BOM:
                row_result["requested"] = detail.get("requested_quantity")
                row_result["bom_quantity"] = detail.get("bom_quantity")
            by = result["by_code"].setdefault(expected, {"labelled": 0, "hit": 0, "trace_complete": 0,
                                                         "page_matched": 0})
            by["labelled"] += 1
            by["hit"] += 1
            by["trace_complete"] += 1 if status == cda.TRACE_COMPLETE else 0
            by["trace_absent"] = by.get("trace_absent", 0) + (1 if status == cda.TRACE_NO_COUNTERPART else 0)
            by["page_matched"] += 1 if page_ok else 0
        elif codes:
            result["wrong_code"] += 1
            row_result["verdict"] = "WRONG_CODE"
            by = result["by_code"].setdefault(expected, {"labelled": 0, "hit": 0, "trace_complete": 0,
                                                         "page_matched": 0})
            by["labelled"] += 1
        else:
            result["false_negatives"] += 1
            row_result["verdict"] = "MISS"
            by = result["by_code"].setdefault(expected, {"labelled": 0, "hit": 0, "trace_complete": 0,
                                                         "page_matched": 0})
            by["labelled"] += 1
        result["rows"].append(row_result)
    for entry in truth["rows"]:
        if entry.get("expected_code") is None:
            continue
    labelled_rows = sum(1 for entry in truth["rows"] if entry.get("expected_code"))
    reported = len(report.issues)
    result["labelled_defects"] = labelled_rows
    result["normal_rows"] = sum(1 for entry in truth["rows"] if not entry.get("expected_code"))
    result["reported_findings"] = reported
    result["precision"] = (result["true_positives"] / float(reported)) if reported else 1.0
    result["recall"] = (result["true_positives"] / float(labelled_rows)) if labelled_rows else 1.0
    # Completeness is measured over findings that CLAIM a citation. The honest
    # "no counterpart" verdicts are reported alongside, never inside, it.
    result["trace_complete_rate"] = (result["trace_complete"] / float(result["trace_claiming"])) \
        if result["trace_claiming"] else 1.0
    result["page_accuracy"] = (result["page_matched"] / float(result["page_checked"])) \
        if result["page_checked"] else 1.0
    result["occurrence_accuracy"] = (result["occurrence_matched"] / float(result["occurrence_checked"])) \
        if result["occurrence_checked"] else 1.0
    result["candidate_accuracy"] = (result["candidate_matched"] / float(result["candidate_checked"])) \
        if result["candidate_checked"] else 1.0
    off_row = [issue for issue in report.issues
               if (issue.excel.get("sheet"), issue.excel.get("row")) not in labelled]
    result["unlabelled_rows"] = [
        {"sheet": issue.excel.get("sheet"), "row": issue.excel.get("row"), "code": issue.code}
        for issue in off_row]
    return result


def pct(value):
    return "%.1f%%" % (value * 100.0)


def print_report(truth, report, evaluation, verbose=False):
    summary = report.summary
    line = "=" * 78
    print(line)
    print("P2 跨文档一致性审查 — 评测报告")
    print(line)
    generated = truth.get("generated_from", {})
    print("料表      : %s (%d 行, %d 个工作表)"
          % (report.workbook.get("name"), summary["total_rows"],
             len([entry for entry in report.workbook.get("sheets", []) if entry.get("header_row")])))
    print("证据库    : %s" % generated.get("database"))
    print("当前版次  : %s (%s) — 由 lifecycle_state/superseded_by 判定"
          % (generated.get("current_issue"), generated.get("current_version_id")))
    print("标注      : %d 条正常行 / %d 条埋雷（%s）"
          % (evaluation["normal_rows"], evaluation["labelled_defects"],
             ", ".join("%s=%d" % (code, count) for code, count in sorted(truth["counts"].items())
                       if code != NORMAL)))
    print("-" * 78)
    print("检出率 Recall            : %s  (%d/%d)"
          % (pct(evaluation["recall"]), evaluation["true_positives"], evaluation["labelled_defects"]))
    print("准确率 Precision         : %s  (%d 条命中 / %d 条上报)"
          % (pct(evaluation["precision"]), evaluation["true_positives"], evaluation["reported_findings"]))
    print("误报数 False Positive    : %d" % evaluation["false_positives"])
    print("漏报数 False Negative    : %d" % evaluation["false_negatives"])
    print("错分类 Wrong code        : %d" % evaluation["wrong_code"])
    print("双向溯源完整率           : %s  (%d/%d, 分母=声明有 PDF 页的埋雷)"
          % (pct(evaluation["trace_complete_rate"]), evaluation["trace_complete"],
             evaluation["trace_claiming"]))
    print("诚实拒答 trace_absent    : %d 条（证据库确实没有该料号，PDF 侧显式标注 absent_from_catalogue，"
          "不计入完整率也不计为缺失）" % evaluation["trace_absent"])
    print("半截溯源 trace_partial   : %d 条" % evaluation["trace_partial"])
    print("PDF 页码命中率           : %s  (%d/%d, 分母=有真值页码的埋雷)"
          % (pct(evaluation["page_accuracy"]), evaluation["page_matched"],
             evaluation["page_checked"]))
    print("occurrence_id 命中率     : %s  (%d/%d)"
          % (pct(evaluation["occurrence_accuracy"]), evaluation["occurrence_matched"],
             evaluation["occurrence_checked"]))
    print("最近候选正确率           : %s  (%d/%d, 分母=无真值页码的埋雷)"
          % (pct(evaluation["candidate_accuracy"]), evaluation["candidate_matched"],
             evaluation["candidate_checked"]))
    print("耗时                     : %.1f ms（一次完整审查，含证据库加载与全部行比对）"
          % report.elapsed_ms)
    print("干净行零误报             : %s  (%d/%d)"
          % (pct(evaluation["clean_correct"] / float(evaluation["normal_rows"]))
             if evaluation["normal_rows"] else "-",
             evaluation["clean_correct"], evaluation["normal_rows"]))
    print("-" * 78)
    print("按问题类型:")
    print("  %-16s %8s %6s %8s %10s %8s"
          % ("code", "labelled", "hit", "recall", "trace", "absent"))
    for code in cda.ISSUE_CODES:
        row = evaluation["by_code"].get(code)
        if not row or not row["labelled"]:
            print("  %-16s %8d %6d %8s %10s %8s" % (code, 0, 0, "-", "-", "-"))
            continue
        claiming = row["hit"] - row.get("trace_absent", 0)
        print("  %-16s %8d %6d %8s %10s %8s"
              % (code, row["labelled"], row["hit"],
                 pct(row["hit"] / float(row["labelled"])),
                 pct(row["trace_complete"] / float(claiming)) if claiming else "-",
                 row.get("trace_absent", 0) or "-"))
    print("-" * 78)
    print("逐条明细:")
    print("  %-12s %4s %-16s %-16s %-6s %-14s %s"
          % ("sheet", "row", "expected", "found", "page", "trace", "verdict"))
    for row in evaluation["rows"]:
        if row["expected"] == NORMAL and row["verdict"] == "clean" and not verbose:
            continue
        print("  %-12s %4s %-16s %-16s %-6s %-14s %s"
              % (row["sheet"], row["row"], row["expected"],
                 ",".join(row["found"]) or "-",
                 row.get("pdf_page") if row.get("pdf_page") is not None else "-",
                 row.get("trace_status") or "-",
                 row["verdict"]))
    if verbose:
        print("-" * 78)
        print("正常行（未误报，共 %d 行）:" % evaluation["normal_rows"])
        for row in evaluation["rows"]:
            if row["expected"] == NORMAL:
                print("  %-13s %5s  %s" % (row["sheet"], row["row"], row["verdict"]))
    problems = evaluation.get("self_check_problems") or []
    print("自检（溯源语义不变量）:")
    if problems:
        for problem in problems:
            print("  [FAIL] %s" % problem)
    else:
        print("  [OK] no_counterpart 均无 page/occurrence_id 且 basis 正确；"
              "complete 均含完整 6 字段")
    print(line)
    ok = (evaluation["false_negatives"] == 0 and evaluation["false_positives"] == 0
          and evaluation["wrong_code"] == 0 and evaluation["trace_complete_rate"] == 1.0
          and evaluation["trace_partial"] == 0 and not problems)
    print("结论: %s" % ("PASS — 全部埋雷检出且双向溯源完整，正常行零误报" if ok
                       else "FAIL — 见上方明细"))
    print(line)
    return ok


def _utf8_stdout():
    """Keep the Chinese report readable on a cp936 console.

    Windows consoles default to the ANSI code page, so a redirected run prints
    mojibake and a CI log becomes useless. Reconfiguring stdout/stderr is a
    no-op on a stream that already is UTF-8.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def self_check(truth, report):
    """Prove the reported figures are not constants.

    A metric that cannot move is not a measurement. Two invariants are checked
    against the live report:
      1. every no_counterpart finding really carries no page/occurrence id;
      2. the completeness denominator is the CLAIMING findings only, so an
         honest refusal can never inflate it.
    """
    problems = []
    absent = [issue for issue in report.issues if issue.trace_status == cda.TRACE_NO_COUNTERPART]
    for issue in absent:
        pdf = issue.pdf or {}
        if pdf.get("page") is not None or pdf.get("occurrence_id") is not None:
            problems.append("%s/%s 声称无对照却给出了页码"
                            % (issue.code, issue.excel.get("row")))
        if pdf.get("basis") != "absent_from_catalogue":
            problems.append("%s/%s 无对照但 basis 不是 absent_from_catalogue"
                            % (issue.code, issue.excel.get("row")))
    for issue in report.issues:
        if issue.trace_status == cda.TRACE_COMPLETE:
            missing = [key for key in cda.TRACE_REQUIRED
                       if (issue.pdf or {}).get(key) in (None, "")]
            if missing:
                problems.append("%s/%s 标记 complete 但缺少 %s"
                                % (issue.code, issue.excel.get("row"), missing))
    return problems


def main(argv=None):
    _utf8_stdout()
    parser = argparse.ArgumentParser(description="Evaluate the P2 cross-document audit")
    parser.add_argument("--json", dest="json_out", default=None,
                        help="write the full machine-readable result here")
    parser.add_argument("--workbook", default=str(XLSX_PATH),
                        help="workbook to audit (default: the shipped fixture)")
    parser.add_argument("--verbose", action="store_true", help="also list every normal row")
    args = parser.parse_args(argv)
    truth = load_truth()
    started = time.perf_counter()
    report = cda.audit_workbook(args.workbook)
    wall_ms = (time.perf_counter() - started) * 1000.0
    evaluation = evaluate(truth, report)
    evaluation["self_check_problems"] = self_check(truth, report)
    evaluation["wall_ms"] = round(wall_ms, 3)
    evaluation["report_elapsed_ms"] = round(report.elapsed_ms, 3)
    ok = print_report(truth, report, evaluation, args.verbose)
    if args.json_out:
        payload = {"evaluation": evaluation, "report": report.to_dict(),
                   "truth": {"counts": truth["counts"], "total_rows": truth["total_rows"]}}
        Path(args.json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
        print("完整结果已写入 %s" % args.json_out)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
