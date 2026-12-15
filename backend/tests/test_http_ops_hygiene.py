# -*- coding: utf-8 -*-
"""REL-02 / QA-03 / SEC-03: HTTP connection reuse, probe layering and log hygiene.

Three defects, one transport-level root: this server speaks HTTP/1.1, so the
socket stays open unless a response says `Connection: close`. The upload and P3
paths set `close_connection = True` but never announced it, and a reusing client
therefore sent request #2 into a closed pipe. The same file also logged the raw
request line -- free-text search queries included -- and answered 500 with
`str(exc)`, which can name a local directory.

These tests drive the real handler over a real socket: a unit test on `_send()`
would pass while the browser still saw RemoteDisconnected."""
import json
import sys
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest

from runtime import observability
from workbench.server import build_server

SECRET_MARKER = "SECRET_MARKER_9981"


class Workbench:
    """Started server plus the address to talk to it, torn down deterministically."""

    def __init__(self, store_path):
        self.server = build_server(store_path, port=0)
        # daemon_threads = False so a finishing handler flushes its telemetry row
        # before the fixture reads the ledger.
        self.server.daemon_threads = False
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02})

    def __enter__(self):
        self.thread.start()
        return self.server.server_address

    def __exit__(self, *exc_info):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


@pytest.fixture
def workbench(tmp_path):
    store = tmp_path / "workbench.sqlite"
    with Workbench(store) as address:
        yield address


def call(address, method, path, payload=None, headers=None, connection=None):
    """One request. A caller may pass a live connection to force REUSE."""
    own = connection is None
    conn = HTTPConnection(*address, timeout=10) if own else connection
    try:
        body = None
        head = dict(headers or {})
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            head.setdefault("Content-Type", "application/json")
        conn.request(method, path, body, head)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        if own:
            conn.close()


def p3_question(path="/api/chatbi/query", **extra):
    return dict({"question": "请查 495765-0000 的库存"}, **extra)


# ----------------------------------------------------------------- REL-02
def test_reused_connection_survives_mixed_p3_requests(workbench):
    """20 requests on ONE socket: normal answers and refusals, no broken pipe.

    Before the fix the second request on a reused socket raised
    RemoteDisconnected, because /api/chatbi/query closed the connection without
    declaring `Connection: close`."""
    conn = HTTPConnection(*workbench, timeout=15)
    statuses = []
    try:
        for index in range(20):
            if index % 2 == 0:
                status, headers, raw = call(workbench, "POST", "/api/chatbi/query",
                                            p3_question(), connection=conn)
            else:
                # An invalid question is a legitimate refusal (400), not a
                # transport failure: the connection must answer both.
                status, headers, raw = call(workbench, "POST", "/api/chatbi/query",
                                            {"question": ""}, connection=conn)
            statuses.append(status)
            assert json.loads(raw.decode("utf-8"))["ok"] in (True, False)
    finally:
        conn.close()
    assert statuses.count(200) == 10
    assert statuses.count(400) == 10


def test_closing_paths_announce_connection_close(workbench):
    """A path that plans to close must SAY so, headers included in the refusal."""
    status, headers, _ = call(workbench, "POST", "/api/chatbi/query",
                              p3_question())
    assert status == 200
    assert headers.get("Connection") == "close"

    # The refusal branch is the interesting one: a 400 that closes silently
    # breaks the client just as hard as a 200 that does.
    status, headers, _ = call(workbench, "POST", "/api/chatbi/query", {"question": ""})
    assert status == 400
    assert headers.get("Connection") == "close"


def test_liveness_endpoint_still_reuses_connection(workbench):
    """ /api/health never closes: it must stay reusable, not become a one-shot."""
    conn = HTTPConnection(*workbench, timeout=10)
    try:
        for _ in range(5):
            status, headers, raw = call(workbench, "GET", "/api/health", connection=conn)
            assert status == 200
            assert headers.get("Connection") != "close"
            assert json.loads(raw.decode("utf-8"))["ok"] is True
    finally:
        conn.close()


# ------------------------------------------------------------------- QA-03
def test_health_stays_live_when_w3_material_is_absent(workbench, monkeypatch):
    """Liveness is about the process, not about the retained W3 directory."""
    monkeypatch.setenv("PR_RUNTIME_MODE", "authorized")
    status, _, raw = call(workbench, "GET", "/api/health")
    assert status == 200
    assert json.loads(raw.decode("utf-8"))["ok"] is True


def test_ready_public_mode_ignores_missing_w3(workbench, monkeypatch):
    """Public mode answers 200 even with no W3 material: the demo owns its store."""
    monkeypatch.delenv("PR_RUNTIME_MODE", raising=False)
    status, _, raw = call(workbench, "GET", "/api/ready")
    payload = json.loads(raw.decode("utf-8"))
    assert status == 200, payload
    assert payload["ok"] is True
    assert payload["mode"] == "public"
    assert payload["checks"], "ready must report what it probed"
    assert all("check" in row and "ok" in row for row in payload["checks"])


def test_ready_authorized_mode_reports_503_and_reasons(tmp_path, monkeypatch):
    """Authorized mode needs the retained evidence: missing it is NOT_READY."""
    monkeypatch.setenv("PR_RUNTIME_MODE", "authorized")
    monkeypatch.setattr("workbench.server.pr_config.W3_DATA", tmp_path / "absent-w3")
    monkeypatch.setattr("workbench.server.pr_config.W3_VERSIONS_DB",
                        tmp_path / "absent-w3" / "w3_versions.sqlite")
    with Workbench(tmp_path / "store.sqlite") as address:
        status, _, raw = call(address, "GET", "/api/ready")
    payload = json.loads(raw.decode("utf-8"))
    assert status == 503, payload
    assert payload["ok"] is False
    assert payload["mode"] == "authorized"
    assert payload["reasons"], "503 must explain itself"
    assert any(row["check"] == "w3_data_dir" and not row["ok"]
               for row in payload["checks"])


def test_ready_never_leaks_absolute_paths(workbench, monkeypatch):
    """The body is read by an untrusted browser: labels only, never D:\\..."""
    for mode in ("public", "authorized"):
        monkeypatch.setenv("PR_RUNTIME_MODE", mode)
        status, _, raw = call(workbench, "GET", "/api/ready")
        body = raw.decode("utf-8")
        assert status in (200, 503)
        for leak in ("D:\\", "C:\\", "/tmp/", "partresolver"):
            assert leak not in body, (mode, leak, body[:300])


def test_ready_is_read_only_and_creates_nothing(tmp_path, monkeypatch):
    """A probe that creates the store would hide the very failure it reports."""
    monkeypatch.delenv("PR_RUNTIME_MODE", raising=False)
    store = tmp_path / "never-created.sqlite"
    with Workbench(store) as address:
        status, _, raw = call(address, "GET", "/api/ready")
        assert store.exists() is False, "ready created the store"
    assert status == 200, json.loads(raw.decode("utf-8"))


# ------------------------------------------------------------------- SEC-03
def test_search_marker_never_reaches_stderr_or_ledger(workbench, tmp_path, monkeypatch, capsys):
    """A search query is the technician's sentence: it must not be persisted."""
    from evaluation.run_p35_muddlebench_eval import synthetic_bom

    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("PR_TELEMETRY_PATH", str(ledger))
    with synthetic_bom(tmp_path):
        status, _, _ = call(workbench, "GET",
                            "/api/search?text=" + SECRET_MARKER)
    assert status == 200
    captured = capsys.readouterr()
    assert SECRET_MARKER not in captured.err
    assert SECRET_MARKER not in captured.out
    if ledger.is_file():
        assert SECRET_MARKER not in ledger.read_text(encoding="utf-8")


def test_access_log_keeps_method_path_and_status_only(workbench, tmp_path, capsys):
    """Redaction must not gut the log: method, path and status stay readable."""
    from evaluation.run_p35_muddlebench_eval import synthetic_bom

    with synthetic_bom(tmp_path):
        call(workbench, "GET", "/api/search?text=" + SECRET_MARKER)
    stderr = capsys.readouterr().err
    assert SECRET_MARKER not in stderr
    assert "[redacted]" in stderr, stderr
    assert "GET" in stderr and "/api/search" in stderr
    assert " 200 " in stderr


def test_internal_error_hides_local_paths_and_names_request_id(tmp_path, monkeypatch):
    """A 500 body must not carry str(exc); the ledger still has the traceback."""
    # Force the failure INSIDE an observed route so a request id exists to cite.
    def explode(*args, **kwargs):
        raise RuntimeError("cannot open %s" % (tmp_path / "secret-store.sqlite"))

    monkeypatch.setattr("workbench.adapters.search_candidates", explode)
    with Workbench(tmp_path / "store.sqlite") as address:
        status, _, raw = call(address, "GET", "/api/search?text=issue-B")
    body = raw.decode("utf-8")
    payload = json.loads(body)
    assert status == 500
    assert payload["code"] == "internal_error"
    assert payload["request_id"]
    assert "secret-store.sqlite" not in body, body
    assert str(tmp_path) not in body, body
    assert "RuntimeError" not in body, body


def test_doctor_strict_prints_detail_before_failing(monkeypatch, capsys):
    """Exit 1 must not cost the operator the rows that explain the failure."""
    from partresolver import cli, selfcheck

    fake = {
        "app": "partresolver-maintenance-agent",
        "version": "0.1.0-r01",
        "round": "R01",
        "checks": [
            selfcheck._check("python_version", selfcheck.PASS, "Python 3.9.13"),
            selfcheck._check("w3_readonly_open", selfcheck.FAIL, "W3 missing on this box"),
        ],
        "summary": {selfcheck.PASS: 1, selfcheck.FAIL: 1, selfcheck.UNVERIFIED: 0},
        "verdict": "NOT_READY",
        "environment": {},
    }
    monkeypatch.setattr(selfcheck, "run_all", lambda: json.loads(json.dumps(fake)))
    code = cli.main(["doctor", "--strict"])
    captured = capsys.readouterr()
    assert code == 1
    # The detail is on stdout as parseable JSON, exactly as without --strict.
    printed = json.loads(captured.out)
    assert [row["check"] for row in printed["checks"]] == ["python_version",
                                                           "w3_readonly_open"]
    assert printed["verdict"] == "NOT_READY"
    # And stderr names the failing check next to the exit code.
    assert "w3_readonly_open" in captured.err
    assert "NOT_READY" in captured.err


def test_doctor_without_strict_still_exits_zero(monkeypatch, capsys):
    """Preservation: the non-strict contract (0 + JSON) must not regress."""
    from partresolver import cli, selfcheck

    fake = {
        "app": "partresolver-maintenance-agent",
        "version": "0.1.0-r01",
        "round": "R01",
        "checks": [selfcheck._check("w3_readonly_open", selfcheck.FAIL, "missing")],
        "summary": {selfcheck.PASS: 0, selfcheck.FAIL: 1, selfcheck.UNVERIFIED: 0},
        "verdict": "NOT_READY",
        "environment": {},
    }
    monkeypatch.setattr(selfcheck, "run_all", lambda: json.loads(json.dumps(fake)))
    assert cli.main(["doctor"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["verdict"] == "NOT_READY"
    assert captured.err == ""

def test_health_and_public_capability_do_not_expose_catalogue_paths(workbench, tmp_path, monkeypatch):
    monkeypatch.setenv("PR_RUNTIME_MODE", "public")
    monkeypatch.setattr("workbench.server.pr_config.W3_VERSIONS_DB", tmp_path / "private-catalogue.sqlite")
    status, _, raw = call(workbench, "GET", "/api/health")
    assert status == 200
    assert str(tmp_path) not in raw.decode("utf-8")
    assert json.loads(raw.decode("utf-8"))["store"] == "business_store"
    status, _, raw = call(workbench, "GET", "/api/ready")
    assert status == 200
    payload = json.loads(raw.decode("utf-8"))
    assert payload["capabilities"]["catalogue_file_available"] is False
    assert str(tmp_path) not in raw.decode("utf-8")
