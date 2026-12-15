# -*- coding: utf-8 -*-
"""Exercise source authorization and outbound transport behavior."""
import io
import json
import sys

import pytest

from partresolver import sources, vision_fallback
from runtime import model_routing


# ---------------------------------------------------------------------------
# Transport spies: count calls AND bytes, so "zero bytes" is a measurement.
# ---------------------------------------------------------------------------
class _Response(object):
    status_code = 200
    headers = {}

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    @property
    def text(self):
        return json.dumps(self.payload)


class _Client(object):
    def __init__(self, payload, spy):
        self.payload = payload
        self.spy = spy

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False

    def post(self, url, headers=None, json=None):
        body = json if json is not None else {}
        # A data URL embeds the encoded page image; its length is the bytes that
        # would have left this host. Counting it is the point of the measurement.
        raw = globals()["json"].dumps(body).encode("utf-8")
        self.spy.append({"url": url, "bytes": len(raw), "body": body})
        return _Response(self.payload)


class _Httpx(object):
    """Stand-in for the httpx module: records every outbound attempt."""

    def __init__(self, spy, payload=None):
        self.spy = spy
        self.payload = payload or {
            "choices": [{"message": {"content": __import__("json").dumps({"rows": []})}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        }

    def Client(self, **kwargs):
        return _Client(self.payload, self.spy)


def _vision_spy(monkeypatch, payload=None):
    """Install the counting httpx double; return the call log."""
    spy = []
    monkeypatch.setitem(sys.modules, "httpx", _Httpx(spy, payload))
    monkeypatch.setenv("PR_VISION_API_KEY", "unit-test-only")
    return spy


def _sent_bytes(spy):
    return sum(call["bytes"] for call in spy)


def _online(monkeypatch):
    """A provider that is online: the gate is the only thing that can refuse."""
    monkeypatch.setenv("PR_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unit-test-only")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)


DOCUMENT_STATUSES_REFUSED = ["pending", "denied", "unknown", "restricted", "", "APPROVED"]


# ---------------------------------------------------------------------------
# 1. The decision, per channel.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["approved", "authorized"])
@pytest.mark.parametrize("channel", ["vision", "chatbi", "routing"])
def test_approving_statuses_open_every_channel(monkeypatch, channel, status):
    """Both spellings of approval admit: the registry's and the caller's."""
    _online(monkeypatch)
    assert model_routing.check_egress_allowed(channel, status) == (True, "allowed")


@pytest.mark.parametrize("status", DOCUMENT_STATUSES_REFUSED)
@pytest.mark.parametrize("channel", ["vision", "chatbi"])
def test_document_channels_refuse_every_non_approving_status(monkeypatch, channel, status):
    _online(monkeypatch)
    assert model_routing.check_egress_allowed(channel, status) == (
        False, "source_not_approved")


@pytest.mark.parametrize("channel", ["vision", "chatbi"])
def test_document_channel_refuses_when_status_is_none(monkeypatch, channel):
    """None on a document channel is "unsaid", and unsaid is not consent.

    This is the hardening itself: the signature used to default to "approved",
    so a caller that forgot the argument sent the document anyway.
    """
    _online(monkeypatch)
    assert model_routing.check_egress_allowed(channel, None) == (
        False, "source_not_approved")
    assert model_routing.check_egress_allowed(channel) == (False, "source_not_approved")


def test_internal_text_routing_keeps_its_approved_default(monkeypatch):
    """The channel-aware default is what keeps existing text routing unchanged."""
    _online(monkeypatch)
    assert model_routing.check_egress_allowed("routing") == (True, "allowed")
    # ... and an explicit non-approving status still refuses on that channel.
    assert model_routing.check_egress_allowed("routing", "pending") == (
        False, "source_not_approved")


def test_non_string_status_is_refused_not_crashed(monkeypatch):
    """A list or a number is not an approval; it must refuse, never raise."""
    _online(monkeypatch)
    for value in (["approved"], 1, {"status": "approved"}, True):
        assert model_routing.check_egress_allowed("vision", value) == (
            False, "source_not_approved")


def test_offline_and_local_take_precedence_over_any_status(monkeypatch):
    """Offline stays the first decision: an approved source cannot open it."""
    _online(monkeypatch)
    monkeypatch.setenv("PR_OFFLINE_ONLY", "1")
    for channel in ("vision", "chatbi", "routing"):
        assert model_routing.check_egress_allowed(channel, "approved") == (
            False, "offline_mode")
    monkeypatch.delenv("PR_OFFLINE_ONLY", raising=False)
    monkeypatch.setenv("PR_MODEL_PROVIDER", "local")
    assert model_routing.check_egress_allowed("routing") == (False, "offline_mode")


def test_refusal_is_recorded_in_the_ledger(tmp_path, monkeypatch):
    """A denial is attributed to a channel, so it can be audited later."""
    from runtime import observability

    _online(monkeypatch)
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(tmp_path / "ledger.jsonl"))
    with observability.request("GET", "/api/search") as ledger:
        assert model_routing.check_egress_allowed("vision", "pending") == (
            False, "source_not_approved")
        ledger.status = 200
    assert ledger.record["egress_decisions"][-1] == {
        "channel": "vision", "allowed": False, "reason": "source_not_approved"}


# ---------------------------------------------------------------------------
# 2. The transport: a refusal is measured as zero calls and zero bytes.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("channel_status",
                         [None, "pending", "denied", "unknown", "restricted", "", "APPROVED"])
def test_refused_vision_call_sends_zero_bytes(monkeypatch, channel_status):
    """A refusal leaves the transport untouched."""
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(
        b"\x89PNG-page-bytes", 1, None, source_status=channel_status)
    assert attempt.outcome == "source_not_approved"
    assert attempt.degraded is True
    assert spy == [], "no remote client may be opened"
    assert _sent_bytes(spy) == 0
    assert attempt.tokens["total"] == 0, "a refused call consumes no tokens"


def test_approved_vision_call_does_leave_this_host(monkeypatch):
    """The gate must not be vacuously closed: approval still transports."""
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(
        b"\x89PNG-page-bytes", 1, None, source_status="approved")
    assert attempt.outcome == "ok"
    assert len(spy) == 1
    assert _sent_bytes(spy) > 0
    assert "data:image/png;base64," in json.dumps(spy[0]["body"])


def test_authorized_vision_call_also_transports(monkeypatch):
    """The registry's own spelling ("authorized") is a real approval."""
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(
        b"\x89PNG-page-bytes", 1, None, source_status="authorized")
    assert attempt.outcome == "ok"
    assert len(spy) == 1


# ---------------------------------------------------------------------------
# 3. The gate cannot be switched off by making it unreachable.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("error", [ImportError, RuntimeError])
def test_vision_gate_fails_closed_when_runtime_import_fails(monkeypatch, error):
    import builtins

    real_import = builtins.__import__

    def deny_runtime(name, *args, **kwargs):
        if name == "runtime.model_routing" or name.startswith("runtime.model_routing"):
            raise error("runtime unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny_runtime)
    assert vision_fallback.check_egress_allowed("vision", "approved") == (
        False, "runtime_unavailable")


def test_missing_gate_blocks_the_engine_end_to_end(monkeypatch):
    """With the runtime unreachable, no page image reaches the wire either."""
    import builtins

    real_import = builtins.__import__

    def deny_runtime(name, *args, **kwargs):
        if name == "runtime.model_routing" or name.startswith("runtime.model_routing"):
            raise ImportError("runtime is not importable in this test")
        return real_import(name, *args, **kwargs)

    spy = _vision_spy(monkeypatch)
    monkeypatch.setattr(builtins, "__import__", deny_runtime)
    attempt = vision_fallback.OpenRouterVLMEngine().analyze(
        b"\x89PNG-page-bytes", 1, None, source_status="approved")
    assert attempt.outcome == "runtime_unavailable"
    assert spy == []
    assert _sent_bytes(spy) == 0


# ---------------------------------------------------------------------------
# 4. Registry resolution: absence is never proof of permission.
# ---------------------------------------------------------------------------
def test_resolve_source_status_reads_the_permission(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"entries": [
        {"source_id": "OK", "permissions": {"model_processing": "authorized"}},
        {"source_id": "PENDING", "permissions": {"model_processing": "pending"}},
        {"source_id": "NOFIELD", "permissions": {"read_local": "authorized"}},
        {"source_id": "NOPERMS"},
    ]}), encoding="utf-8")
    assert vision_fallback.resolve_source_status("OK", registry) == "authorized"
    assert vision_fallback.resolve_source_status("PENDING", registry) == "pending"
    assert vision_fallback.resolve_source_status("NOFIELD", registry) == "unknown"
    assert vision_fallback.resolve_source_status("NOPERMS", registry) == "unknown"
    assert vision_fallback.resolve_source_status("ABSENT", registry) == "unknown"


def test_resolve_source_status_never_raises_on_a_broken_registry(tmp_path):
    """Missing file, corrupt JSON and wrong shape all answer "unknown"."""
    assert vision_fallback.resolve_source_status("X", tmp_path / "absent.json") == "unknown"
    broken = tmp_path / "broken.json"
    broken.write_text("{not json at all", encoding="utf-8")
    assert vision_fallback.resolve_source_status("X", broken) == "unknown"
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert vision_fallback.resolve_source_status("X", wrong) == "unknown"
    noentries = tmp_path / "noentries.json"
    noentries.write_text(json.dumps({"entries": "not-a-list"}), encoding="utf-8")
    assert vision_fallback.resolve_source_status("X", noentries) == "unknown"


def test_model_permission_is_bound_to_the_registered_full_path(tmp_path, monkeypatch):
    monkeypatch.setattr(sources.config, "ROOT", tmp_path)
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"entries": [
        {"source_id": "SYN", "path": "approved/spec.pdf",
         "permissions": {"model_processing": "authorized"}},
        {"source_id": "DOC", "path": "private/spec.pdf",
         "permissions": {"model_processing": "pending"}},
    ]}), encoding="utf-8")
    for path, expected in [
        (tmp_path / "approved/spec.pdf", "authorized"),
        (tmp_path / "private/spec.pdf", "pending"),
        (tmp_path / "unregistered/spec.pdf", "unknown"),
        (None, "unknown"),
    ]:
        assert vision_fallback.resolve_source_status_for_path(path, registry) == expected


def test_same_named_pdf_cannot_inherit_model_permission(tmp_path, monkeypatch):
    import fitz

    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    approved = tmp_path / "approved" / "spec.pdf"
    unknown = tmp_path / "unregistered" / "spec.pdf"
    for path in (approved, unknown):
        path.parent.mkdir()
        with fitz.open() as document:
            document.new_page(width=144, height=144)
            document.save(str(path))
    registry = {"entries": [{
        "source_id": "SYN", "path": str(approved),
        "permissions": {"read_local": "authorized", "model_processing": "authorized"},
    }]}
    monkeypatch.setattr(sources.ActiveRegistry, "_override", registry)

    for status in (None, "authorized"):
        result = vision_fallback.analyze_document(
            unknown, [1], chain=[vision_fallback.OpenRouterVLMEngine()], source_status=status)[0]
        assert result["outcome"] == "source_not_approved"
        assert _sent_bytes(spy) == 0

    restricted = vision_fallback.analyze_document(
        approved, [1], chain=[vision_fallback.OpenRouterVLMEngine()], source_status="pending")[0]
    assert restricted["outcome"] == "source_not_approved"
    assert _sent_bytes(spy) == 0

    result = vision_fallback.analyze_document(
        approved, [1], chain=[vision_fallback.OpenRouterVLMEngine()])[0]
    assert result["outcome"] == "ok"
    assert len(spy) == 1
    assert _sent_bytes(spy) > 0


# ---------------------------------------------------------------------------
# 5. Document, page and transport entry points share the authorization boundary.
# ---------------------------------------------------------------------------
class _Raster(object):
    """A page with no text layer and a full-page image: forces the fallback."""

    import fitz as _fitz

    rect = _fitz.Rect(0.0, 0.0, 612.0, 792.0)

    def get_text(self, mode="text"):
        return "" if mode == "text" else {"blocks": []}

    def get_image_info(self):
        return [{"bbox": (0.0, 0.0, 612.0, 792.0)}]

    def get_drawings(self):
        return []

    def get_pixmap(self, dpi=72, clip=None):
        class _Pixmap(object):
            def tobytes(self, fmt="png"):
                return b"\x89PNG-rendered-page"

        return _Pixmap()


def test_analyze_page_defaults_to_the_strict_status(monkeypatch):
    """analyze_page with no source_status must refuse; zero bytes leave."""
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    result = vision_fallback.analyze_page(
        _Raster(), 1, chain=[vision_fallback.OpenRouterVLMEngine()])
    assert result["outcome"] == "source_not_approved"
    assert result["degraded"] is True
    assert result["extracted_rows"] == []
    assert spy == []
    assert _sent_bytes(spy) == 0


def test_analyze_page_still_transports_when_approved(monkeypatch):
    """The page path is only closed by default, not closed unconditionally."""
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    result = vision_fallback.analyze_page(
        _Raster(), 1, chain=[vision_fallback.OpenRouterVLMEngine()],
        source_status="authorized")
    assert result["outcome"] == "ok"
    assert len(spy) == 1


def test_analyze_document_resolves_the_registry_instead_of_assuming_approval(tmp_path, monkeypatch):
    """The document path asks the registry; it no longer defaults to approved."""
    _online(monkeypatch)
    import fitz

    pdf = tmp_path / "some-doc.pdf"
    document = fitz.open()
    document.new_page(width=612, height=792)
    document.save(str(pdf))
    document.close()

    seen = {}

    def fake_analyze_page(page, page_number, policy=None, chain=None, source_status="pending"):
        seen["source_status"] = source_status
        return {"page": page_number, "outcome": "source_not_approved", "degraded": True,
                "extracted_rows": [], "extracted_text": "", "confidence": None,
                "tokens": {"prompt": 0, "completion": 0, "total": 0}, "cost_usd": 0.0,
                "fallback_reason": "egress_refused", "route_mode": "vision_fallback",
                "engine_attempts": [], "engine": "none", "page_kind": "raster_scan",
                "route_reason": "test", "latency_ms": 0.0, "metrics": {},
                "extraction_mode": "bom"}

    monkeypatch.setattr(vision_fallback, "analyze_page", fake_analyze_page)
    monkeypatch.setattr(vision_fallback, "resolve_source_status_for_path",
                        lambda path, registry_path=None: "denied")

    vision_fallback.analyze_document(pdf, [1], chain=[])
    assert seen["source_status"] == "denied", "the registry value must be forwarded"


def test_analyze_document_caller_cannot_upgrade_registry_status(tmp_path, monkeypatch):
    """A caller may restrict the registry permission, not elevate it."""
    _online(monkeypatch)
    import fitz

    pdf = tmp_path / "other-doc.pdf"
    document = fitz.open()
    document.new_page(width=612, height=792)
    document.save(str(pdf))
    document.close()

    seen = {}

    def fake_analyze_page(page, page_number, policy=None, chain=None, source_status="pending"):
        seen["source_status"] = source_status
        return {}

    monkeypatch.setattr(vision_fallback, "analyze_page", fake_analyze_page)
    monkeypatch.setattr(vision_fallback, "resolve_source_status_for_path",
                        lambda path, registry_path=None: "denied")

    vision_fallback.analyze_document(pdf, [1], chain=[], source_status="authorized")
    assert seen["source_status"] == "denied"


@pytest.mark.parametrize("source_status, offline, expected, calls", [
    ("pending", "0", "source_not_approved", 0),
    ("authorized", "1", "offline_mode", 0),
    ("authorized", "0", "ok", 1),
])
def test_adapter_obeys_source_and_offline_gate(monkeypatch, source_status, offline, expected, calls):
    _online(monkeypatch)
    monkeypatch.setenv("PR_OFFLINE_ONLY", offline)

    class Adapter:
        name = "test-adapter"
        kind = "vlm"
        calls = 0

        def analyze(self, image_png, page_number, policy, *, table_mode, crop_rect, source_status):
            self.calls += 1
            assert source_status == "authorized"
            return vision_fallback.EngineResult(self.name, "ok")

    adapter = Adapter()
    result = vision_fallback.analyze_page(_Raster(), 1, chain=[adapter], source_status=source_status)
    assert adapter.calls == calls
    assert result["outcome"] == expected


def test_direct_engine_defaults_to_refusal(monkeypatch):
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    result = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None)
    assert result.outcome == "source_not_approved"
    assert _sent_bytes(spy) == 0


def test_remote_adapter_receives_bytes_only_after_gate(monkeypatch):
    _online(monkeypatch)

    class Adapter:
        name = "test-adapter"
        kind = "vlm"
        calls = 0

        def analyze(self, image_png, page_number, policy, **kwargs):
            self.calls += 1
            raise TypeError("engine implementation error")

    adapter = Adapter()
    result = vision_fallback.analyze_page(_Raster(), 1, chain=[adapter])
    assert result["outcome"] == "source_not_approved"
    assert adapter.calls == 0
    with pytest.raises(TypeError, match="engine implementation error"):
        vision_fallback.analyze_page(_Raster(), 1, chain=[adapter], source_status="authorized")
    assert adapter.calls == 1


def test_local_ocr_remains_available_offline(monkeypatch):
    monkeypatch.setenv("PR_OFFLINE_ONLY", "1")

    class LocalOcr:
        name = "test-ocr"
        kind = "ocr"

        def analyze(self, image_png, page_number, policy, **kwargs):
            return vision_fallback.EngineResult(self.name, "ok", text="local extraction")

    result = vision_fallback.analyze_page(_Raster(), 1, chain=[LocalOcr()])
    assert result["outcome"] == "ok"
    assert result["extracted_text"] == "local extraction"


def test_truncated_model_answer_retains_complete_rows_with_partial_status(monkeypatch):
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch, {
        "choices": [{"message": {"content": '{"rows":[{"position":"100","quantity":0},{"position":"200",'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
    })
    result = vision_fallback.analyze_page(
        _Raster(), 1, chain=[vision_fallback.OpenRouterVLMEngine()], source_status="authorized")
    assert result["outcome"] == "partial_response"
    assert result["degraded"] is True
    assert result["fallback_reason"] == "truncated_model_json"
    assert [(row["position"], row["quantity"]) for row in result["extracted_rows"]] == [("100", "0")]
    assert result["tokens"]["total"] == 30
    assert len(spy) == 1


@pytest.mark.parametrize("rows", [17, "not rows", {"position": "100"}])
def test_malformed_model_rows_are_explicit_failures(monkeypatch, rows):
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch, {
        "choices": [{"message": {"content": json.dumps({"rows": rows})}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1},
    })
    result = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None, source_status="authorized")
    assert result.outcome == "malformed_response"
    assert result.rows == []
    assert result.tokens["total"] == 6
    assert len(spy) == 1


@pytest.mark.parametrize("credential, expected, calls", [
    ("unit-test-only", "ok", 1),
    (None, "unavailable", 0),
])
def test_page_reads_model_credentials_once(monkeypatch, credential, expected, calls):
    _online(monkeypatch)
    spy = _vision_spy(monkeypatch)
    engine = vision_fallback.OpenRouterVLMEngine()
    reads = []

    def read_key():
        reads.append(True)
        return credential

    monkeypatch.setattr(engine, "_api_key", read_key)
    result = vision_fallback.analyze_page(_Raster(), 1, chain=[engine], source_status="authorized")
    assert result["outcome"] == expected
    assert len(reads) == 1
    assert len(spy) == calls


@pytest.mark.parametrize("statuses, retry_after, expected, waits", [
    ([429, 200], "2", "ok", [4.0]),
    ([503, 502, 200], None, "ok", [4.0, 8.0]),
    ([503, 503, 503], None, "http_503", [4.0, 8.0]),
    ([429], "21", "http_429", []),
    ([402], None, "http_402", []),
    ([401], None, "http_401", []),
])
def test_vision_http_retry_budget(monkeypatch, statuses, retry_after, expected, waits):
    import httpx

    _online(monkeypatch)
    monkeypatch.setenv("PR_VISION_API_KEY", "unit-test-only")
    config = vision_fallback.VisionEngineConfig(retries=2)
    requests, clients, sleeps = [], [], []
    real_client = httpx.Client

    def handler(request):
        requests.append(request)
        status = statuses[len(requests) - 1]
        if status == 200:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": '{"rows":[]}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            })
        return httpx.Response(status, text="private provider diagnostic",
                              headers={"Retry-After": retry_after} if retry_after else {})

    def client(**kwargs):
        clients.append(kwargs)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(vision_fallback.time, "sleep", sleeps.append)
    result = vision_fallback.OpenRouterVLMEngine(config).analyze(b"png", 1, None, source_status="authorized")
    assert result.outcome == expected
    assert len(requests) == len(statuses)
    assert len(clients) == 1
    assert sleeps == waits
    if expected == "ok":
        assert result.tokens["total"] == 6
    else:
        assert result.fallback_reason == "provider returned " + expected.split("_")[1]


def test_retry_rechecks_offline_gate(monkeypatch):
    import httpx

    _online(monkeypatch)
    monkeypatch.setenv("PR_VISION_API_KEY", "unit-test-only")
    requests = []
    real_client = httpx.Client

    def handler(request):
        requests.append(request)
        return httpx.Response(503)

    monkeypatch.setattr(httpx, "Client", lambda **kwargs:
                        real_client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(vision_fallback.time, "sleep",
                        lambda delay: monkeypatch.setenv("PR_OFFLINE_ONLY", "1"))
    result = vision_fallback.OpenRouterVLMEngine().analyze(b"png", 1, None, source_status="authorized")
    assert result.outcome == "offline_mode"
    assert len(requests) == 1


def test_transport_classifies_network_errors_but_exposes_programming_errors(monkeypatch):
    import httpx

    _online(monkeypatch)
    monkeypatch.setenv("PR_VISION_API_KEY", "unit-test-only")
    real_client = httpx.Client
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectTimeout("private endpoint detail", request=request)
        raise TypeError("internal implementation defect")

    monkeypatch.setattr(httpx, "Client", lambda **kwargs:
                        real_client(transport=httpx.MockTransport(handler), **kwargs))
    engine = vision_fallback.OpenRouterVLMEngine()
    result = engine.analyze(b"png", 1, None, source_status="authorized")
    assert result.outcome == "transport_error"
    assert result.fallback_reason == "ConnectTimeout"
    assert len(requests) == 1
    with pytest.raises(TypeError, match="internal implementation defect"):
        engine.analyze(b"png", 1, None, source_status="authorized")
    assert len(requests) == 2
