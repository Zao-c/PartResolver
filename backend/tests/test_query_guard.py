import json
from http.client import HTTPConnection
from urllib.parse import urlencode

import pytest

from partresolver import retrieve
from partresolver.query_guard import normalize_ood_query, repair_model_json
from test_p3_chatbi_groundedrag import workbench


@pytest.mark.parametrize(("raw", "expected", "rules"), [
    ("400833 0000", "400833-0000", ["part_separator_to_hyphen"]),
    ("25429O2-OOOO", "2542902-0000", ["ocr_O_to_0"]),
    ("３４６８００－０１０９", "346800-0109", ["fullwidth_dash", "fullwidth_digits"]),
    ("查４００８３３／００００，2543105_0000", "查400833-0000，2543105-0000",
     ["fullwidth_digits", "part_separator_to_hyphen"]),
    ("O 型圈—保留 Pos O10，尺寸 5/10，版次 ２００３", "O 型圈—保留 Pos O10，尺寸 5/10，版次 ２００３", []),
    ("A400833 0000，OOOOO-OOOO，400833\n0000", "A400833 0000，OOOOO-OOOO，400833\n0000", []),
])
def test_normalize_ood_query_is_scoped_and_idempotent(raw, expected, rules):
    assert normalize_ood_query(raw) == (expected, rules)
    assert normalize_ood_query(expected) == (expected, [])


@pytest.mark.parametrize(("raw", "expected"), [
    ('{"answer":{"resolved":false})', {"answer": {"resolved": False}}),
    ('{"answer":{"resolved":false})}', {"answer": {"resolved": False}}),
    ('{"answer":false})', {"answer": False}),
])
def test_repair_trailing_bracket_typo(raw, expected):
    assert repair_model_json(raw) == (expected, ["fix_trailing_bracket_typo"])


def test_repair_wrapped_json_and_preserve_content():
    raw = '<tool_call>\n```JSON\n结果如下：{"refusal_code":"unknown_metric"}\n```\n</tool_call>'
    assert repair_model_json(raw) == (
        {"refusal_code": "UNKNOWN_METRIC"},
        ["strip_tool_call_tags", "strip_code_fence", "trim_leading_prose", "uppercase_refusal_code"],
    )
    payload = {"message": "```json {} ``` and <tool_call> [] </tool_call>"}
    assert repair_model_json(json.dumps(payload)) == (payload, [])


@pytest.mark.parametrize("raw", ['{"x":}', '{"x":1} {"y":2}', '```json\n{"x":1}\n```尾注'])
def test_repair_rejects_unhandled_json(raw):
    with pytest.raises(ValueError):
        repair_model_json(raw)


@pytest.mark.authorized_data
def test_retrieval_keeps_original_query_and_reports_rules():
    raw = "查 400833 0000，2003版"
    result = retrieve.search(raw, document_version="2003")
    assert result["query"] == raw
    assert result["trace"][0] == {
        "step": "normalize_ood_query", "applied_rules": ["part_separator_to_hyphen"],
    }
    assert result["candidates"][0]["pdf_page"] == 19
    baseline = retrieve.search(raw, document_version="2003", normalize_query=False)
    assert baseline["status"] == "clarify"
    assert all("applied_rules" not in step for step in baseline["trace"])


@pytest.mark.authorized_data
def test_workbench_search_returns_bom_evidence_for_typos(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_MODEL_PROVIDER", "local")
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    with workbench(tmp_path / "workbench.sqlite") as address:
        for raw, part, assembly, page, rule in (
            ("400833 0000", "400833-0000", "1515305-0100", 19, "part_separator_to_hyphen"),
            ("25429O2-OOOO", "2542902-0000", "2523914-0100", 253, "ocr_O_to_0"),
        ):
            connection = HTTPConnection(*address, timeout=10)
            try:
                query = urlencode({"text": raw, "version": "2003"})
                connection.request("GET", "/api/search?" + query)
                response = connection.getresponse()
                assert response.status == 200
                result = json.load(response)["result"]
            finally:
                connection.close()
            candidate = result["candidates"][0]
            assert (candidate["part_number"], candidate["assembly_number"], candidate["pdf_page"]) == (
                part, assembly, page,
            )
            assert candidate["evidence_id"]
            assert result["trace"] == [{"step": "normalize_ood_query", "applied_rules": [rule]}]
