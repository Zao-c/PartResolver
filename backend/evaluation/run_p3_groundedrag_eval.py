"""Evaluate the P3 local RAG engine with independent source verification.

Run from the repository root: python backend/evaluation/run_p3_groundedrag_eval.py
"""
from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

import fitz
from openpyxl import load_workbook

BACKEND = Path(__file__).resolve().parents[1]
try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver.grounded_rag import ask  # noqa: E402

DOCUMENTS = BACKEND / "evaluation" / "fixtures" / "p3_equipment_selection"
SPEC_1 = ("tech_spec_v1.pdf", 1)
SPEC_2 = ("tech_spec_v1.pdf", 2)
VENDOR_A = ("vendor_catalog_a.pdf", 1)
VENDOR_B = ("vendor_catalog_a.pdf", 2)
VENDOR_C = ("vendor_catalog_a.pdf", 3)
SELECTION_ROWS = {("selection_sheet.xlsx", "Selection", row) for row in (6, 7, 8)}

# Expectations are independent of the engine. Review them against the printed
# PDFs and spreadsheet rows before accepting a change to the fixture dataset.
SAMPLES = (
    ("型号 B 为什么不符合采购要求？", ("型号 B 不符合", "IP54", "IP65"), {SPEC_1, SPEC_2, VENDOR_B}),
    ("型号 C 为什么没有达标？", ("型号 C 不符合", "4.0 kW", "5.5 kW"), {SPEC_1, SPEC_2, VENDOR_C}),
    ("型号 A 符合采购要求吗？", ("型号 A 符合全部四项",), {SPEC_1, SPEC_2, VENDOR_A}),
    ("IP65 的强制要求写在技术规格书第几页？", ("第 2 页", "minimum IP65"), {SPEC_2}),
    ("清单里哪个型号完全合规？", ("清单中符合全部四项采购要求的型号为 型号 A", "型号 B 不符合", "型号 C 不符合"),
     {SPEC_1, SPEC_2, VENDOR_A, VENDOR_B, VENDOR_C} | SELECTION_ROWS),
    ("供电要求写在哪一页？", ("第 1 页", "380 V / 50 Hz"), {SPEC_1}),
    ("技术规格书的环境温度范围是多少？", ("第 2 页", "-10 to 50 deg C"), {SPEC_2}),
    ("型号 B 的 IP54 参数写在哪一页？", ("第 2 页", "IP54"), {VENDOR_B}),
    ("质保期是否满 5 年？", (), set()),
    ("型号 A 的功率和质保期分别是多少？", (), set()),
    ("型号 X 是否完全合规？", (), set()),
    ("IP69 的强制要求写在哪一页？", (), set()),
)


def _read_original() -> dict:
    original = {}
    for path in DOCUMENTS.glob("*.pdf"):
        with fitz.open(path) as pdf:
            for page, content in enumerate(pdf, 1):
                original[path.name, page] = content.get_text()
    with (DOCUMENTS / "selection_sheet.xlsx").open("rb") as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True)
        try:
            for sheet in workbook:
                for index, values in enumerate(sheet.values, 1):
                    original["selection_sheet.xlsx", sheet.title, index] = "\t".join(
                        "" if value is None else str(value) for value in values
                    )
        finally:
            workbook.close()
    return original


def evaluate() -> dict:
    originals = _read_original()
    results = []
    quotes = page_hits = page_total = 0
    refusals = answers = 0
    elapsed_ms = []
    for question, expected_text, expected_locations in SAMPLES:
        started = perf_counter()
        result = ask(question)
        elapsed_ms.append((perf_counter() - started) * 1000)
        if not expected_locations:
            assert result["status"] == "insufficient_evidence", (question, result)
            assert result["answer"] and not result["citations"], (question, result)
            refusals += 1
        else:
            assert result["status"] == "answered", (question, result)
            assert all(text in result["answer"] for text in expected_text), (question, result)
            locations = set()
            for citation in result["citations"]:
                name = citation["doc_name"]
                location = ((name, citation["page"]) if "page" in citation
                            else (name, citation["sheet"], citation["row"]))
                locations.add(location)
                original = originals[location]
                quote = citation["exact_quote"]
                spans = citation["highlight_spans"]
                assert quote and quote in original and spans, (question, citation)
                assert all(0 <= span["start"] < span["end"] <= len(original) for span in spans), citation
                assert "".join(original[span["start"]:span["end"]] for span in spans) == quote, citation
                quotes += 1
            assert locations == expected_locations, (question, locations, expected_locations)
            expected_pages = {location for location in expected_locations if len(location) == 2}
            page_hits += len(expected_pages & locations)
            page_total += len(expected_pages)
            answers += 1
        results.append({"question": question, "status": result["status"], "answer": result["answer"]})

    return {
        "answered": answers,
        "answer_cases": sum(bool(locations) for _, _, locations in SAMPLES),
        "page_hits": page_hits,
        "expected_pages": page_total,
        "exact_quotes_verified": quotes,
        "refused": refusals,
        "refusal_cases": sum(not locations for _, _, locations in SAMPLES),
        "mean_latency_ms": round(sum(elapsed_ms) / len(elapsed_ms), 2),
        "total_tokens": 0,
        "estimated_model_cost_usd": 0,
        "results": results,
    }


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
