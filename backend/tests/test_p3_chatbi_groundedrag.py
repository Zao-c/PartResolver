"""Exercise P3 through the real workbench and verify its source locations."""
import hashlib
import io
import json
import sqlite3
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread

import fitz
import openpyxl
import pytest
from sqlglot import exp, parse_one

from partresolver import chatbi
from partresolver.chatbi_data import create_demo_snapshot
from partresolver.grounded_rag import DEFAULT_DOCUMENT_DIR
from partresolver.sql_guard import QueryRefused, SQLGuard, load_semantics
from runtime import observability
from workbench.server import build_server


@contextmanager
def workbench(store_path, role="technician"):
    with build_server(store_path, port=0, chatbi_role=role) as server:
        # Wait for request handlers to flush telemetry before reading the ledger.
        server.daemon_threads = False
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join(timeout=5)


def post(address, path, payload):
    connection = HTTPConnection(*address, timeout=10)
    try:
        connection.request("POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.headers, json.load(response)
    finally:
        connection.close()


def test_ast_scopes_both_sides_of_join_and_clamps_result(tmp_path):
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    before = hashlib.sha256(snapshot.read_bytes()).digest()
    guard = SQLGuard(load_semantics())
    query = (
        "SELECT b.site AS bom_site, i.site AS stock_site, b.part_number "
        "FROM bom_occurrence AS b LEFT JOIN inventory_snapshot AS i "
        "ON b.site = i.site AND b.part_number = i.part_number "
        "ORDER BY b.site, b.part_number LIMIT 900"
    )
    scoped_sql = guard.rewrite(query, "technician")
    parsed = parse_one(scoped_sql, read="sqlite")
    assert parsed.args["limit"].expression.this == "100"
    assert all(sub.this.args.get("where") for sub in parsed.find_all(exp.Subquery))
    assert len(list(parsed.find_all(exp.Subquery))) == 2

    connection = sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        scoped = connection.execute(scoped_sql).fetchall()
        full = connection.execute(guard.rewrite(query, "auditor")).fetchall()
    finally:
        connection.close()
    assert scoped and all(bom_site == "A" and stock_site in ("A", None)
                          for bom_site, stock_site, _ in scoped)
    assert any(bom_site == "B" for bom_site, _, _ in full)
    assert hashlib.sha256(snapshot.read_bytes()).digest() == before


@pytest.mark.parametrize("query, code", [
    ("SELECT order_id FROM work_orders", "UNAUTHORIZED_TABLE"),
    ("SELECT process_cost FROM bom_occurrence", "UNAUTHORIZED_COLUMN"),
    ("WITH data AS (SELECT site FROM bom_occurrence) SELECT site FROM data", "DISALLOWED_STATEMENT"),
])
def test_ast_refusals_for_unavailable_scope_and_dialect(query, code):
    with pytest.raises(QueryRefused) as refusal:
        SQLGuard(load_semantics()).rewrite(query, "technician")
    assert refusal.value.code == code


@pytest.mark.parametrize("drift", [False, True])
def test_model_sql_preserves_business_plan_and_accounts_usage(tmp_path, monkeypatch, drift):
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    question = "按装配统计装机总量 Top 2"
    baseline = chatbi.ChatBI(snapshot, model_enabled=False).query(question, role="technician")
    candidate = baseline["original_sql"]
    if drift:
        candidate = candidate.replace("SUM(", "MAX(", 1)
        assert candidate != baseline["original_sql"]

    def reply(request, timeout):
        prompt = json.loads(request.data)
        assert json.loads(prompt["messages"][1]["content"])["plan"]["metric"] == "installed_total"
        assert question not in request.data.decode("utf-8")
        return io.BytesIO(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"sql": candidate})}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                      "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 120},
        }).encode("utf-8"))

    monkeypatch.setattr(chatbi.model_routing, "api_key", lambda: "unit-test-only")
    monkeypatch.setattr(chatbi, "urlopen", reply)
    with observability.request("POST", "/api/chatbi/query") as ledger:
        result = chatbi.ChatBI(snapshot, model_enabled=True, source_status="authorized").query(question, role="technician")
        assert result["rows"] == baseline["rows"]
        assert ledger.record["fallback_used"] is drift
        assert ledger.record["model_calls"][0]["outcome"] == ("invalid_plan" if drift else "accepted")
        assert ledger.record["prompt_tokens"] == 120
        assert ledger.record["completion_tokens"] == 30


def test_chatbi_http_observes_server_role_and_refusals(tmp_path, monkeypatch):
    ledger_path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(ledger_path))
    monkeypatch.delenv("PR_CHATBI_MODEL", raising=False)
    path = "/api/chatbi/query"
    with workbench(tmp_path / "workbench.sqlite") as address:
        status, headers, body = post(address, path, {"question": "按装配统计装机总量 Top 2"})
        assert status == 200 and body["ok"]
        result = body["result"]
        assert result["status"] == "ok"
        assert result["rows"] == [
            {"assembly": "ASM-10", "installed_total": 14},
            {"assembly": "ASM-20", "installed_total": 13},
        ]
        assert result["original_sql"] != result["rewritten_sql"]
        assert result["metric_definitions"]
        assert headers["X-Prompt-Tokens"] == "0"
        request_id = headers["X-PR-Request-ID"]

        status, _, body = post(address, path, {"question": "按装配统计高频更换备件 Top 5"})
        assert status == 200 and body["ok"] is False
        assert body["result"]["status"] == "refused"
        assert body["result"]["refusal_code"] == "UNAUTHORIZED_TABLE"
        assert body["result"]["rows"] == []

    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert [(row["path"], row["business_status"]) for row in records] == [(path, "ok"), (path, "refused")]
    assert records[0]["request_id"] == request_id and records[0]["retrieval_ms"] > 0
    assert records[1]["refusal_code"] == "UNAUTHORIZED_TABLE"
    assert "更换备件" not in ledger_path.read_text(encoding="utf-8")


def test_grounded_rag_http_citations_match_independently_extracted_text(tmp_path, monkeypatch):
    ledger_path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(ledger_path))
    with workbench(tmp_path / "workbench.sqlite") as address:
        path = "/api/rag/ask"
        status, headers, body = post(address, path, {"question": "型号 B 为什么不符合采购要求？"})
        assert status == 200 and body["ok"]
        result = body["result"]
        assert result["status"] == "answered"
        assert "IP54" in result["answer"] and "IP65" in result["answer"]
        request_id = headers["X-PR-Request-ID"]
        assert headers["X-Prompt-Tokens"] == "0"
        assert "retrieval" in headers["Server-Timing"]

        citations = result["citations"]
        assert {"tech_spec_v1.pdf", "vendor_catalog_a.pdf"} == {c["doc_name"] for c in citations}

        status, _, body = post(address, path, {"question": "清单里哪个型号完全合规？"})
        assert status == 200 and body["ok"]
        shortlist = body["result"]
        assert "型号 A" in shortlist["answer"]
        assert {"tech_spec_v1.pdf", "vendor_catalog_a.pdf", "selection_sheet.xlsx"} == {
            citation["doc_name"] for citation in shortlist["citations"]
        }
        citations += shortlist["citations"]
        for citation in citations:
            source = DEFAULT_DOCUMENT_DIR / citation["doc_name"]
            if "page" in citation:
                with fitz.open(source) as pdf:
                    page = citation["page"]
                    assert 1 <= page <= len(pdf)
                    raw = pdf[page - 1].get_text()
            else:
                wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
                try:
                    cells = wb[citation["sheet"]][citation["row"]]
                    raw = "\t".join("" if cell.value is None else str(cell.value) for cell in cells)
                finally:
                    wb.close()
            quote = citation["exact_quote"]
            spans = citation["highlight_spans"]
            assert quote and spans and quote in raw
            assert all(0 <= span["start"] < span["end"] <= len(raw) for span in spans)
            assert quote == "".join(raw[span["start"]:span["end"]] for span in spans)

        status, _, body = post(address, path, {"question": "质保期是否满 5 年？"})
        assert status == 200 and body["ok"] is False
        assert body["result"]["status"] == "insufficient_evidence"
        assert body["result"]["citations"] == []

    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert [(row["method"], row["path"], row["business_status"]) for row in records] == [
        ("POST", path, "answered"), ("POST", path, "answered"),
        ("POST", path, "insufficient_evidence"),
    ]
    assert records[0]["request_id"] == request_id and records[0]["retrieval_ms"] > 0
    assert "质保期" not in ledger_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path, payload", [
    ("/api/chatbi/query", {"question": "统计库存", "role": "auditor"}),
    ("/api/chatbi/query", {"question": "统计库存", "sql": "SELECT 1"}),
    ("/api/rag/ask", {"question": "哪个型号合规", "document_dir": "other"}),
    ("/api/rag/ask", {"question": ["型号 A"]}),
])
def test_p3_http_only_accepts_a_question(tmp_path, monkeypatch, path, payload):
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    with workbench(tmp_path / "workbench.sqlite") as address:
        status, _, body = post(address, path, payload)
    assert status == 400 and body["code"] == "invalid_question"


def test_chatbi_missing_source_approval_keeps_query_local(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    question = "按装配统计装机总量 Top 2"
    baseline = chatbi.ChatBI(snapshot, model_enabled=False).query(question, role="technician")

    def forbidden(*args, **kwargs):
        pytest.fail("Unapproved ChatBI source reached model transport")

    monkeypatch.setattr(chatbi, "urlopen", forbidden)
    monkeypatch.setattr(chatbi.model_routing, "api_key", forbidden)
    with observability.request("POST", "/api/chatbi/query") as ledger:
        result = chatbi.ChatBI(snapshot, model_enabled=True).query(question, role="technician")
        assert result["status"] == "ok"
        assert result["rows"] == baseline["rows"]
        assert ledger.record["fallback_used"] is True
        assert ledger.record["model_calls"][0]["outcome"] == "source_not_approved"
