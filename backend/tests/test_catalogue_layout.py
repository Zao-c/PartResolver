"""Regression for split unit/quantity headers and parallel BOM columns."""

import fitz
from partresolver.bom_page import extract_sheet


def test_parallel_tables_preserve_original_boxes_and_separate_rows():
    with fitz.open() as doc:
        page = doc.new_page(width=900, height=600)
        for shift, part, qty in [(0, "123456-1234", "3"), (425, "654321-4321", "7")]:
            for x, label, value in [
                (15, "Pos", "010"),
                (60, "Part No", part),
                (145, "UN", ""),
                (165, "Qty", qty),
                (205, "Description", "VALVE"),
            ]:
                page.insert_text((x + shift, 60), label, fontsize=8)
                if value:
                    page.insert_text((x + shift, 80), value, fontsize=8)
        result = extract_sheet(page, 5)
        left, right = result["lines"]
        assert [(r["part_number"], r["quantity"]) for r in (left, right)] == [
            ("123456-1234", 3),
            ("654321-4321", 7),
        ]
        assert left["row_bbox"][2] < right["row_bbox"][0]
        assert all(r["pdf_page"] == 5 for r in result["lines"])
