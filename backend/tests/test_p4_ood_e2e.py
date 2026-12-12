"""Unit & live-backend smoke tests for P4-P2 OOD 20-case E2E evaluator."""
from __future__ import annotations

import json
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from evaluation import run_p4_ood_e2e as ood  # noqa: E402


def test_ood_dataset_integrity():
    items = json.loads(ood.DEFAULT_DATASET.read_text(encoding="utf-8"))
    assert len(items) == 20
    ids = [x["id"] for x in items]
    assert len(set(ids)) == 20
    cats = {x["category"] for x in items}
    assert cats == {
        "single_part_lookup",
        "part_by_description",
        "position_clarify",
        "cross_version_compare",
        "analytics_query",
        "refusal",
    }


def test_normalize_ood_query_handles_typos():
    q1, r1 = ood.normalize_ood_query("查下 400833 0000 装在哪")
    assert "400833-0000" in q1
    assert "part_separator_to_hyphen" in r1

    q2, r2 = ood.normalize_ood_query("看着像 25429O2-OOOO")
    assert "2542902-0000" in q2
    assert "ocr_O_to_0" in r2

    q3, r3 = ood.normalize_ood_query("346800－0109 在2003版")
    assert "346800-0109" in q3
    assert "fullwidth_dash" in r3


def test_repair_model_json_fixes_lora_failure_modes():
    # Exact trailing bracket typo observed in 200-sample QLoRA shard eval
    broken = '{"document_version":"2003","status":"clarify","answer":{"resolved":false})}'
    parsed, repairs = ood.repair_model_json(broken)
    assert parsed["status"] == "clarify"
    assert "fix_trailing_bracket_typo" in repairs

    # Exact lowercase refusal_code + code fence
    fenced = '```json\n{"refusal_code":"ambiguous_cross_join","message":"拒绝"}\n```'
    parsed2, repairs2 = ood.repair_model_json(fenced)
    assert parsed2["refusal_code"] == "AMBIGUOUS_CROSS_JOIN"
    assert "strip_code_fence" in repairs2
    assert "uppercase_refusal_code" in repairs2


def test_openai_compat_mode_executes_real_backend_and_repairs():
    items = json.loads(ood.DEFAULT_DATASET.read_text(encoding="utf-8"))
    item = items[0]  # OOD-01: 400833 0000 -> 1515305-0100 page 19

    calls = iter([
        '<tool_call>\n[{"name":"search_candidates","arguments":{"intent":"part_lookup","route":{"tier":"light_model","reason":"single"},"params":{"text":"400833-0000","version":"2003"}}}]\n</tool_call>',
        '{"answer":{"part_number":"400833-0000","assembly":"1515305-0100","page":19})}',
    ])
    executor = ood.LiveBackendExecutor()
    try:
        res = ood.evaluate_case(
            item,
            executor,
            mode="openai_compat",
            model_fn=lambda _msgs: next(calls),
            guided_repair=True,
        )
    finally:
        executor.close()

    assert res["e2e_pass"] is True
    assert res["backend"]["top_assembly"] == "1515305-0100"
    assert res["backend"]["top_page"] == 19
    assert "fix_trailing_bracket_typo" in res["repairs"]
