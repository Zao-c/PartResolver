"""Replay P3.5 guard, planning and clarification regressions locally."""
import io
import json
import sqlite3
from contextlib import closing

import pytest

from partresolver import chatbi, evidence
from partresolver.chatbi_data import create_demo_snapshot
from partresolver.sql_guard import QueryRefused, SQLGuard, load_semantics
from runtime import observability
from test_p3_chatbi_groundedrag import post, workbench


QUESTION = "列出装配、料号和用量，筛选版次为R2且可用库存低于3"
JOIN = "SELECT b.part_number FROM bom_occurrence b JOIN inventory_snapshot i"


def test_workbench_inherits_only_the_latest_confirmed_selection(tmp_path, monkeypatch):
    from evaluation.run_p35_muddlebench_eval import synthetic_bom

    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    monkeypatch.delenv("PR_MODEL_PROVIDER", raising=False)
    db = tmp_path / "workbench.sqlite"
    with synthetic_bom(tmp_path), workbench(db) as address:
        def turn(thread, text, **options):
            status, _, body = post(address, "/api/case", {
                "thread": thread, "text": text, "principal_id": "eng:demo",
                **options,
            })
            assert status == 200 and body["ok"]
            return body["result"]

        part = "359241-0228"
        apply = "就申请这个，1 件"
        for thread in ("resolved-p35", "missing-p35", "conflict-p35", "other-principal-p35"):
            turn(thread, f"查 {part} issue-B", configuration="630451-0200")
        for thread in ("resolved-p35", "conflict-p35", "other-principal-p35"):
            turn(thread, f"{part} 位号 A022.1")
        missing = turn("missing-p35", apply)
        assert missing["status"] == "NEEDS_EVIDENCE"
        assert missing["reasons"][0]["code"] == "clarification_selection_required"
        conflict = turn("conflict-p35", f"{apply}，位号 A023.1")
        assert conflict["status"] == "NEEDS_EVIDENCE"
        assert conflict["reasons"][0]["code"] == "clarification_scope_changed"
        assert turn("conflict-p35", apply)["reasons"][0]["code"] == "clarification_selection_required"
        other = turn("other-principal-p35", apply, principal_id="tech:demo")
        assert other["status"] == "NEEDS_EVIDENCE"
        assert other["reasons"][0]["code"] == "clarification_selection_required"

        assert turn("resolved-p35", apply)["status"] == "REQUEST_DRAFTED"
        assert turn("resolved-p35", apply)["status"] == "NEEDS_EVIDENCE"

    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM part_request").fetchone() == (1,)
        assert connection.execute(
            "SELECT part_number, bom_position, document_version_id, request_quantity FROM part_request_line"
        ).fetchall() == [(part, "A022.1", evidence.VISSUEB, 1)]


@pytest.mark.parametrize("suffix", [
    "",
    " USING (site, part_number)",
    " ON b.part_number = i.part_number",
    " ON b.site = i.site AND b.part_number = i.part_number AND b.site = 'A'",
    " ON b.site = i.site AND b.part_number = i.part_number AND b.site = i.site",
    " ON b.site = i.site AND b.part_number = i.warehouse",
])
def test_join_must_match_semantic_table_and_keys(suffix):
    with pytest.raises(QueryRefused) as refusal:
        SQLGuard(load_semantics()).rewrite(JOIN + suffix, "technician")
    assert refusal.value.code == "UNAUTHORIZED_JOIN"
    hint = refusal.value.repair_hint
    assert hint["allowed_joins"] == {"bom_occurrence": {"inventory_snapshot": ["site", "part_number"]}}
    assert set(hint["allowed_tables"]) == {"bom_occurrence", "inventory_snapshot"}
    assert set(hint["allowed_columns"]) == set(hint["allowed_tables"])
    assert "order_count" not in hint["available_metrics"]
    assert hint["suggestion"]


def test_join_accepts_ast_equivalent_keys_and_refuses_undeclared_table_pair():
    guard = SQLGuard(load_semantics())
    assert "JOIN" in guard.rewrite(JOIN + " ON (i.part_number = b.part_number) AND i.site = b.site", "technician")
    with pytest.raises(QueryRefused) as refusal:
        guard.rewrite("SELECT b.part_number FROM bom_occurrence b JOIN work_orders w "
                      "ON b.site = w.site AND b.part_number = w.part_number", "engineer")
    assert refusal.value.code == "UNAUTHORIZED_JOIN"


def test_sqlite_preflight_precedes_rows_and_dry_run_only_plans(tmp_path, monkeypatch):
    db = create_demo_snapshot(tmp_path / "demo.sqlite")
    service = chatbi.ChatBI(db, model_enabled=False)
    statements = []
    connect = sqlite3.connect

    class RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql)
            return super().execute(sql, *args)

    monkeypatch.setattr(chatbi.sqlite3, "connect", lambda *args, **kwargs: connect(
        *args, **kwargs, factory=RecordingConnection))
    dry = service.query(QUESTION, role="technician", dry_run=True)
    assert dry["status"] == "ok" and dry["dry_run"] is True
    assert dry["rows"] == [] and dry["columns"] == [] and dry["query_plan"]
    explain = "EXPLAIN QUERY PLAN " + dry["rewritten_sql"]
    assert [sql for sql in statements if not sql.startswith("PRAGMA")] == [explain]
    assert service.dry_plan(dry["original_sql"], "technician") == dry["query_plan"]

    statements.clear()
    live = service.query(QUESTION, role="technician")
    assert live["status"] == "ok" and live["rows"] and live["query_plan"] == dry["query_plan"]
    assert [sql for sql in statements if not sql.startswith("PRAGMA")] == [explain, live["rewritten_sql"]]


def test_sqlite_preflight_refuses_schema_mismatch(tmp_path):
    db = tmp_path / "incomplete.sqlite"
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE bom_occurrence (site TEXT)")
    for dry_run in (False, True):
        result = chatbi.ChatBI(db, model_enabled=False).query(QUESTION, role="technician", dry_run=dry_run)
        assert result["status"] == "refused"
        assert result["rows"] == [] and not result["query_plan"]
        assert "bom_occurrence" in result["repair_hint"]["allowed_tables"]


def test_chatbi_http_dry_run_and_role_boundary(tmp_path, monkeypatch):
    monkeypatch.delenv("PR_CHATBI_MODEL", raising=False)
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    path = "/api/chatbi/query"
    with workbench(tmp_path / "workbench.sqlite") as address:
        status, _, body = post(address, path, {"question": QUESTION, "dry_run": True})
        assert status == 200 and body["ok"]
        result = body["result"]
        assert result["dry_run"] is True and result["rows"] == [] and result["query_plan"]

        status, _, body = post(address, path, {"question": QUESTION, "dry_run": "true"})
        assert status == 400 and body["code"] == "invalid_dry_run"

        status, _, body = post(address, path, {"question": "按装配统计工单数", "dry_run": True})
        assert status == 200 and not body["ok"]
        assert body["result"]["refusal_code"] == "UNAUTHORIZED_TABLE"
        assert "work_orders" not in body["result"]["repair_hint"]["allowed_tables"]


@pytest.mark.parametrize("first_error", ["UNAUTHORIZED_JOIN", "UNAUTHORIZED_COLUMN"])
@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_model_receives_scoped_repair_once_and_preserves_plan(tmp_path, monkeypatch, first_error, repair_succeeds):
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    db = create_demo_snapshot(tmp_path / "demo.sqlite")
    baseline = chatbi.ChatBI(db, model_enabled=False).query(QUESTION, role="technician")
    canonical = baseline["original_sql"]
    if first_error == "UNAUTHORIZED_JOIN":
        first = canonical.replace("s.site = j1.site AND ", "")
    else:
        first = canonical.replace("s.installed_quantity", "s.process_cost", 1)
    assert first != canonical
    requests = []

    def reply(request, timeout):
        messages = json.loads(request.data)["messages"]
        requests.append(messages)
        if len(requests) == 2:
            feedback = json.loads(messages[-1]["content"])
            assert feedback["code"] == first_error
            assert "work_orders" not in feedback["repair_hint"]["allowed_tables"]
            assert feedback["repair_hint"]["allowed_joins"]["bom_occurrence"]["inventory_snapshot"] == [
                "site", "part_number"]
        candidate = canonical if len(requests) == 2 and repair_succeeds else first
        return io.BytesIO(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"sql": candidate})}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                      "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 120},
        }).encode("utf-8"))

    monkeypatch.setattr(chatbi.model_routing, "api_key", lambda: "unit-test-only")
    monkeypatch.setattr(chatbi, "urlopen", reply)
    with observability.request("POST", "/api/chatbi/query") as ledger:
        result = chatbi.ChatBI(db, model_enabled=True, source_status="authorized").query(QUESTION, role="technician")
        assert result["rows"] == baseline["rows"] and result["query_plan"]
        assert result["repair_attempt"]["refusal_code"] == first_error
        assert result["repair_attempt"]["applied"] is repair_succeeds
        assert len(requests) == 2
        assert len(ledger.record["model_calls"]) == 2
        assert ledger.record["fallback_used"] is not repair_succeeds
        assert ledger.record["prompt_tokens"] == 240
        assert ledger.record["completion_tokens"] == 60
