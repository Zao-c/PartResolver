"""Model adapter robustness: malformed answers, priced ledger, and egress gate."""
import io
import json
import sys

import pytest

from partresolver import chatbi, vision_fallback
from partresolver.chatbi_data import create_demo_snapshot
from runtime import model_routing, observability, routing


def _body(payload):
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


def _choice(content, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason,
                         "message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                      "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10}}


def _online(monkeypatch, reply):
    """Enable the deepseek transport and serve one canned body per call."""
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    monkeypatch.delenv("PR_LIGHT_MODEL", raising=False)
    monkeypatch.delenv("PR_FLAGSHIP_MODEL", raising=False)
    calls = []

    def open_model(request, timeout):
        calls.append(json.loads(request.data))
        return _body(reply)

    monkeypatch.setattr(model_routing, "urlopen", open_model)
    return calls


def _ledger_path(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(path))
    return path


def _last_row(path):
    return json.loads(path.read_text(encoding="utf-8").strip().splitlines()[-1])


MALFORMED = [
    ("array_content", [{"type": "text", "text": "lookup_part"}]),
    ("object_content", {"action": "lookup_part"}),
    ("none_content", None),
    ("truncated_json", '{"action": "lookup_part"'),
    ("unknown_action", json.dumps({"action": "delete_everything"})),
    ("numeric_content", 42),
]


@pytest.mark.parametrize(("label", "content"), MALFORMED)
def test_unreadable_model_answer_degrades_instead_of_raising(tmp_path, monkeypatch, label, content):
    """Every unusable answer shape is a plan failure, never a 500."""
    path = _ledger_path(tmp_path, monkeypatch)
    _online(monkeypatch, _choice(content))
    with observability.request("GET", "/api/search") as ledger:
        action = model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                                     "parts workbench", {"lookup_part"})
        ledger.status = 200
    assert action is None
    row = _last_row(path)
    assert [call["outcome"] for call in row["model_calls"]] == ["invalid_plan"]


def test_empty_and_non_list_choices_are_plan_failures(tmp_path, monkeypatch):
    path = _ledger_path(tmp_path, monkeypatch)
    for payload in ({"choices": []}, {"choices": None}, {"choices": {"0": {}}},
                    {"choices": [None]}, {"choices": [{"message": None}]},
                    {"choices": [{"finish_reason": "stop", "message": {}}]}):
        _online(monkeypatch, payload)
        with observability.request("GET", "/api/search") as ledger:
            assert model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                                       "parts", {"lookup_part"}) is None
            ledger.status = 200
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 6
    assert all(row["model_calls"][0]["outcome"] == "invalid_plan" for row in rows)


def test_unreadable_answer_falls_back_to_the_local_plan(tmp_path, monkeypatch):
    """The public entry point keeps working when the model answer is unusable."""
    _ledger_path(tmp_path, monkeypatch)
    seen = []

    def open_model(request, timeout):
        seen.append(json.loads(request.data)["model"])
        return _body(_choice([{"type": "text", "text": "x"}]))

    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.setenv("PR_ROUTING_MODE", "tiered")
    monkeypatch.setattr(model_routing, "urlopen", open_model)
    with observability.request("GET", "/api/search") as ledger:
        selected = model_routing.execute_business("low_stock", "stock threshold",
                                                  lambda: "local", )
        ledger.status = 200
    assert selected == "local"
    assert len(seen) == 2, "light is retried once at the flagship tier"


def _credential_file(tmp_path, model):
    path = tmp_path / "compat.json"
    path.write_text(json.dumps({"api_key": "unit-test-only",
                                "base_url": "https://compat.invalid/v1beta/openai",
                                "model": model}), encoding="utf-8")
    return path


def _compat(monkeypatch, cred_path):
    monkeypatch.setenv("PR_MODEL_PROVIDER", "openai_compat")
    monkeypatch.setenv("PR_CREDENTIALS_PATH", str(cred_path))
    monkeypatch.delenv("PR_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PR_OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    monkeypatch.delenv("PR_LIGHT_MODEL", raising=False)
    monkeypatch.delenv("PR_FLAGSHIP_MODEL", raising=False)
    calls = []

    def open_model(request, timeout):
        calls.append(json.loads(request.data))
        return _body(_choice(json.dumps({"action": "lookup_part"})))

    monkeypatch.setattr(model_routing, "urlopen", open_model)
    return calls


def test_credential_file_model_is_requested_and_ledgered(tmp_path, monkeypatch):
    path = _ledger_path(tmp_path, monkeypatch)
    calls = _compat(monkeypatch, _credential_file(tmp_path, "file-selected"))
    with observability.request("GET", "/api/search") as ledger:
        assert model_routing._call(model_routing.MODELS[routing.LIGHT],
                                   "parts", {"lookup_part"}) == "lookup_part"
        ledger.status = 200
    row = _last_row(path)
    assert calls[0]["model"] == "file-selected"
    assert row["model"] == "file-selected"
    assert row["actual_model"] == "file-selected"


def test_environment_model_overrides_the_credential_file(tmp_path, monkeypatch):
    path = _ledger_path(tmp_path, monkeypatch)
    calls = _compat(monkeypatch, _credential_file(tmp_path, "file-selected"))
    monkeypatch.setenv("PR_LIGHT_MODEL", "env-selected")
    with observability.request("GET", "/api/search") as ledger:
        assert model_routing._call(model_routing.MODELS[routing.LIGHT],
                                   "parts", {"lookup_part"}) == "lookup_part"
        ledger.status = 200
    row = _last_row(path)
    assert calls[0]["model"] == "env-selected"
    assert row["model"] == "env-selected"
    assert row["actual_model"] == "env-selected"


@pytest.mark.parametrize(("model", "status", "cost_is_none", "positive"), [
    ("deepseek-flash", "known", False, True),
    ("deepseek-v4-pro", "known", False, True),
    ("gemini-3.5-flash-lite", "free", False, False),
    ("file-selected", "unknown", True, None),
    ("PR_FREE_MODELS", "free", False, False),
])
def test_pricing_ledger_samples(tmp_path, monkeypatch, model, status, cost_is_none, positive):
    """Known, declared-free and unknown prices are three distinct ledger facts."""
    path = _ledger_path(tmp_path, monkeypatch)
    monkeypatch.delenv("PR_FREE_MODELS", raising=False)
    if model == "PR_FREE_MODELS":
        model = "local-free-model"
        monkeypatch.setenv("PR_FREE_MODELS", "local-free-model,another-one")
    raw = {"prompt_tokens": 100, "completion_tokens": 20,
           "prompt_cache_hit_tokens": 40, "prompt_cache_miss_tokens": 60}
    usage = model_routing._usage(model, raw)
    assert usage["pricing_status"] == status
    if cost_is_none:
        assert usage["estimated_cost_usd"] is None
    elif positive:
        assert usage["estimated_cost_usd"] > 0
    else:
        assert usage["estimated_cost_usd"] == 0.0
    with observability.request("GET", "/api/search") as ledger:
        observability.record_model_call(model, "accepted", usage)
        ledger.status = 200
    row = _last_row(path)
    assert row["pricing_status"] == status
    assert row["usage_complete"] is (not cost_is_none)
    if cost_is_none:
        assert row["estimated_cost_usd"] is None
        assert row["prompt_tokens"] == 100, "tokens stay real when the price is not"
    elif positive:
        assert row["estimated_cost_usd"] > 0
    else:
        assert row["estimated_cost_usd"] == 0.0


def test_unknown_price_never_dilutes_a_priced_request_total(tmp_path, monkeypatch):
    """One unpriced call makes the request total unknown, not cheaper."""
    path = _ledger_path(tmp_path, monkeypatch)
    priced = model_routing._usage("deepseek-flash", {"prompt_tokens": 10, "completion_tokens": 2})
    unknown = model_routing._usage("file-selected", {"prompt_tokens": 10, "completion_tokens": 2})
    with observability.request("GET", "/api/search") as ledger:
        observability.record_model_call("deepseek-flash", "accepted", priced)
        assert ledger.record["estimated_cost_usd"] > 0
        observability.record_model_call("file-selected", "accepted", unknown)
        ledger.status = 200
    row = _last_row(path)
    assert row["estimated_cost_usd"] is None
    assert row["pricing_status"] == "unknown"
    assert row["usage_complete"] is False


class _FakeClient(object):
    def __init__(self, payload, counter):
        self.payload = payload
        self.counter = counter

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False

    def post(self, url, headers=None, json=None):
        self.counter.append(url)
        return _FakeResponse(self.payload)


class _FakeResponse(object):
    status_code = 200
    headers = {}

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    @property
    def text(self):
        return json.dumps(self.payload)


class _FakeHttpx(object):
    def __init__(self, payload, counter):
        self.payload = payload
        self.counter = counter

    def Client(self, **kwargs):
        return _FakeClient(self.payload, self.counter)


def _vision_counter(monkeypatch, payload=None):
    counter = []
    payload = payload or {"choices": [{"message": {"content": json.dumps({"rows": []})}}],
                          "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    monkeypatch.setitem(sys.modules, "httpx", _FakeHttpx(payload, counter))
    monkeypatch.setenv("PR_VISION_API_KEY", "unit-test-only")
    return counter


def _chatbi_counter(monkeypatch, calls):
    def open_model(request, timeout):
        calls.append(request)
        return _body(_choice(json.dumps({"sql": "SELECT 1"})))

    monkeypatch.setattr(chatbi, "urlopen", open_model)
    monkeypatch.setattr(chatbi.model_routing, "api_key", lambda: "unit-test-only")


def _three_channel_calls(tmp_path, monkeypatch):
    """Run one call per channel and return how many transports each used."""
    routing_calls = []
    monkeypatch.setattr(model_routing, "urlopen",
                        lambda request, timeout: (routing_calls.append(request),
                                                  _body(_choice(json.dumps({"action": "lookup_part"}))))[1])
    chatbi_calls = []
    _chatbi_counter(monkeypatch, chatbi_calls)
    vision_calls = _vision_counter(monkeypatch)
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    model_routing._call(model_routing.MODELS[routing.FLAGSHIP], "parts", {"lookup_part"})
    chatbi.ChatBI(snapshot, model_enabled=True,
                  source_status="pending").query("按装配统计装机总量 Top 2", role="technician")
    vision_fallback.OpenRouterVLMEngine().analyze(b"png-bytes", 1, None,
                                                 source_status="pending")
    return routing_calls, chatbi_calls, vision_calls


def test_offline_switch_blocks_every_channel(tmp_path, monkeypatch):
    """PR_OFFLINE_ONLY=1 admits nothing, whatever the source status says."""
    _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.setenv("PR_OFFLINE_ONLY", "1")
    routing_calls = []
    monkeypatch.setattr(model_routing, "urlopen",
                        lambda request, timeout: (routing_calls.append(request),
                                                  _body(_choice("{}")))[1])
    chatbi_calls = []
    _chatbi_counter(monkeypatch, chatbi_calls)
    vision_calls = _vision_counter(monkeypatch)
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    with observability.request("GET", "/api/search") as ledger:
        assert model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                                   "parts", {"lookup_part"}) is None
        result = chatbi.ChatBI(snapshot, model_enabled=True).query(
            "按装配统计装机总量 Top 2", role="technician")
        attempt = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None)
        ledger.status = 200
    assert routing_calls == []
    assert chatbi_calls == []
    assert vision_calls == []
    assert result["status"] == "ok", "the local plan still answers"
    assert attempt.outcome == "offline_mode"


def test_local_provider_blocks_every_channel(tmp_path, monkeypatch):
    _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "local")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    routing_calls = []
    monkeypatch.setattr(model_routing, "urlopen",
                        lambda request, timeout: (routing_calls.append(request),
                                                  _body(_choice("{}")))[1])
    chatbi_calls = []
    _chatbi_counter(monkeypatch, chatbi_calls)
    vision_calls = _vision_counter(monkeypatch)
    assert model_routing.check_egress_allowed("routing") == (False, "offline_mode")
    model_routing._call(model_routing.MODELS[routing.FLAGSHIP], "parts", {"lookup_part"})
    try:
        snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
        chatbi.ChatBI(snapshot, model_enabled=True).query(
            "按装配统计装机总量 Top 2", role="technician")
    except Exception:  # the provider is off; the channel must not transport
        pass
    vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None)
    assert routing_calls == []
    assert chatbi_calls == []
    assert vision_calls == []


def test_pending_source_status_blocks_every_channel(tmp_path, monkeypatch):
    """With the provider online, an unauthorised source still stops the image."""
    _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    routing_calls, chatbi_calls = [], []
    monkeypatch.setattr(model_routing, "urlopen",
                        lambda request, timeout: (routing_calls.append(request),
                                                  _body(_choice(json.dumps(
                                                      {"action": "lookup_part"}))))[1])
    _chatbi_counter(monkeypatch, chatbi_calls)
    _vision_counter(monkeypatch)
    snapshot = create_demo_snapshot(tmp_path / "demo.sqlite")
    assert model_routing.check_egress_allowed("vision", "pending") == (
        False, "source_not_approved")
    assert model_routing.check_egress_allowed("chatbi", "restricted") == (
        False, "source_not_approved")
    assert model_routing.check_egress_allowed("routing", "unknown") == (
        False, "source_not_approved")
    chatbi.ChatBI(snapshot, model_enabled=True,
                  source_status="pending").query("按装配统计装机总量 Top 2",
                                                 role="technician")
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(
        b"png", 1, None, source_status="pending")
    assert chatbi_calls == []
    assert attempt.outcome == "source_not_approved"
    assert model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                               "parts", {"lookup_part"}) == "lookup_part"
    assert len(routing_calls) == 1, "an approved routing call still reaches transport"


def test_approved_source_still_reaches_every_transport(tmp_path, monkeypatch):
    """The gate must not be vacuously closed: the happy path still transports."""
    _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    assert model_routing.check_egress_allowed("routing") == (True, "allowed")
    assert model_routing.check_egress_allowed("vision", "approved") == (True, "allowed")
    routing_calls = []
    monkeypatch.setattr(model_routing, "urlopen",
                        lambda request, timeout: (routing_calls.append(request),
                                                  _body(_choice(json.dumps({"action": "lookup_part"}))))[1])
    assert model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                               "parts", {"lookup_part"}) == "lookup_part"
    vision_calls = _vision_counter(monkeypatch)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None)
    assert len(routing_calls) == 1
    assert len(vision_calls) == 1
    assert attempt.outcome == "ok"


def test_vision_array_content_degrades_instead_of_raising(tmp_path, monkeypatch):
    _ledger_path(tmp_path, monkeypatch)
    payload = {"choices": [{"message": {"content": [{"type": "text", "text": "x"}]}}],
               "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    _vision_counter(monkeypatch, payload)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None)
    assert attempt.outcome == "malformed_response"
    assert attempt.degraded is True
    assert "list" in attempt.fallback_reason


def test_budget_guard_refuses_a_priced_call(tmp_path, monkeypatch):
    """Once the request has spent its allowance no new paid call is started."""
    path = _ledger_path(tmp_path, monkeypatch)
    calls = _online(monkeypatch, _choice(json.dumps({"action": "lookup_part"})))
    monkeypatch.setenv("PR_MAX_REQUEST_BUDGET_USD", "0.000001")
    with observability.request("GET", "/api/search") as ledger:
        ledger.record["estimated_cost_usd"] = 0.5
        assert model_routing._call(model_routing.MODELS[routing.FLAGSHIP],
                                   "parts", {"lookup_part"}) is None
        ledger.status = 200
    row = _last_row(path)
    assert calls == []
    assert row["model_calls"][0]["outcome"] == "budget_exceeded"
    assert row["egress_decisions"][-1] == {"channel": "routing",
                                           "allowed": False,
                                           "reason": "budget_exceeded"}

def test_malformed_answers_never_become_a_500_on_the_http_surface(tmp_path, monkeypatch):
    """Six unusable answer shapes cross the real endpoint as 200 + local plan."""
    from urllib.parse import urlencode
    from urllib.request import ProxyHandler, build_opener

    from evaluation.run_p35_muddlebench_eval import synthetic_bom
    from evaluation.stage4_business import live_workbench

    ledger_path = _ledger_path(tmp_path, monkeypatch)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.setenv("PR_ROUTING_MODE", "tiered")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    shapes = [payload for _, payload in [
        ("array", [{"type": "text", "text": "lookup_part"}]),
        ("object", {"action": "lookup_part"}),
        ("none", None),
    ]]
    current = {"payload": shapes[0]}

    def open_model(request, timeout):
        return _body(_choice(current["payload"]))

    monkeypatch.setattr(model_routing, "urlopen", open_model)
    opener = build_opener(ProxyHandler({}))
    query = "359241-0228 位号 A022.1 和位号 A025.1"
    statuses = []
    with synthetic_bom(tmp_path), live_workbench(tmp_path / "store.sqlite") as base:
        for payload in (shapes[0], shapes[1], shapes[2],
                        '{"action": "lookup_part"', json.dumps({"action": "rm_rf"}),
                        json.dumps({"nothing": True})):
            current["payload"] = payload
            params = {"text": query, "version": "issue-B", "configuration": "630451-0200"}
            with opener.open(base + "/api/search?" + urlencode(params)) as response:
                statuses.append(response.status)
                body = json.load(response)
            assert body["result"]["decision"] in {"clarify", "lookup_part"}
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert statuses == [200] * 6
    assert all(row["status"] == 200 for row in rows)
    outcomes = [call["outcome"] for row in rows for call in row["model_calls"]]
    assert set(outcomes) <= {"invalid_plan", "accepted"}
    assert outcomes.count("invalid_plan") >= 6
