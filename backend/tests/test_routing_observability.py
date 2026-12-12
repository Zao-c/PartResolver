import json
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

import pytest

from evaluation.stage4_business import live_workbench
from evaluation.run_p35_muddlebench_eval import synthetic_bom
from runtime import model_routing, observability, routing


@pytest.mark.parametrize(("text", "tier"), [
    ("请查 495765-0000", routing.DETERMINISTIC),
    ("帮我查一下料号 359241-0228", routing.DETERMINISTIC),
    ("装配 2524111-0100 位号 010", routing.DETERMINISTIC),
    ("查一下进料处的垫圈", routing.LIGHT),
    ("495765-0000 和 359241-0228 哪个能替换", routing.FLAGSHIP),
    ("请比较 Pos 10 和 Pos 20 在 issue-B 的差异", routing.FLAGSHIP),
    ("495765-0000 在 2003、issue-B 的替代件", routing.FLAGSHIP),
])
def test_query_routes(text, tier):
    assert routing.classify(text, "tiered").tier == tier
    assert routing.classify(text, "flagship_only").tier == routing.FLAGSHIP


def test_request_ledger_counts_nested_span_once_and_preserves_failure(tmp_path, monkeypatch):
    ledger_path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(ledger_path))
    with pytest.raises(RuntimeError):
        with observability.request("GET", "/api/search"):
            with observability.stage("retrieval_ms"):
                with observability.stage("render_ms"):
                    raise RuntimeError("failed read")
    row = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert row["status"] == 500
    assert row["total_ms"] >= row["retrieval_ms"]
    assert row["render_ms"] == 0
    assert observability.current() is None


def test_light_rejected_plan_escalates_and_accounts_for_both_calls(tmp_path, monkeypatch):
    ledger_path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(ledger_path))
    monkeypatch.setenv("PR_ROUTING_MODE", "tiered")
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-api-key")
    sent = []

    def open_model(req, timeout):
        request = json.loads(req.data)
        sent.append(request["model"])
        action = "nonexistent_tool" if len(sent) == 1 else "low_stock"
        return Response({"usage": {"prompt_tokens": 50, "completion_tokens": 8,
                                    "prompt_cache_hit_tokens": 10, "prompt_cache_miss_tokens": 40},
                         "choices": [{"finish_reason": "stop",
                                      "message": {"content": json.dumps({"action": action})}}]})

    monkeypatch.setattr(model_routing, "urlopen", open_model)
    with observability.request("GET", "/api/inventory-risk") as ledger:
        assert model_routing.execute_business("low_stock", "stock threshold", lambda: "local") == "local"
        ledger.status = 200
    row = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert sent == ["deepseek-flash", "deepseek-v4-pro"]
    assert row["route_tier"] == routing.FLAGSHIP
    assert row["prompt_tokens"] == 100 and row["completion_tokens"] == 16
    assert row["estimated_cost_usd"] > 0
    assert [call["outcome"] for call in row["model_calls"]] == ["invalid_plan", "accepted"]


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        pass

    def read(self):
        return json.dumps(self.payload).encode()


def test_http_keeps_multiple_positions_and_permissions_guarded(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(path))
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PR_ROUTING_MODE", "tiered")
    seen = []

    def model(model, description, allowed):
        seen.append(model)
        return "lookup_part"

    monkeypatch.setattr(model_routing, "_call", model)
    opener = build_opener(ProxyHandler({}))
    with synthetic_bom(tmp_path), live_workbench(tmp_path / "store.sqlite") as base:
        with pytest.raises(HTTPError) as forbidden:
            opener.open(base + "/api/work-order-impact?part_number=495765-0000")
        assert forbidden.value.code == 403
        assert not seen
        forbidden.value.close()

        query = {"text": "359241-0228 位号 A022.1 和位号 A025.1", "version": "issue-B",
                 "configuration": "630451-0200"}
        with opener.open(base + "/api/search?" + urlencode(query)) as response:
            request_id = response.headers["X-PR-Request-ID"]
            assert response.headers["X-Route-Tier"] == routing.FLAGSHIP
            result = json.load(response)["result"]
        assert seen == ["deepseek-v4-pro"]
        assert result["decision"] == "clarify"
        assert result["candidates"] == []
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert records[1]["request_id"] == request_id
    assert "359241" not in path.read_text(encoding="utf-8")
