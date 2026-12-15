# -*- coding: utf-8 -*-
"""PR-SEC-02: the workbench refuses oversized bodies and non-loopback binds.

Two transport-level holes, one theme: the server accepted whatever it was
handed. `_body()` had no ceiling unless a caller remembered to pass one, and a
`--host 0.0.0.0` only printed a warning to stderr -- invisible in a background
job -- before serving simulated business data to the network.

These tests exercise the real handler over a real socket for the body limits,
because the refusal status (400 vs 413) is produced by the request path, not by
`_body()` alone.
"""
import json
import sys
from email.message import Message
from http.client import HTTPConnection
from threading import Thread

import pytest

from workbench import server as server_module
from workbench.adapters import WorkbenchRefused
from workbench.server import MAX_JSON_BODY_BYTES, build_server, refusal_response


class Workbench:
    """A started server plus its address, torn down deterministically."""

    def __init__(self, store_path):
        self.server = build_server(store_path, port=0)
        self.server.daemon_threads = False
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02})

    def __enter__(self):
        self.thread.start()
        return self.server.server_address

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


@pytest.fixture()
def workbench(tmp_path):
    with Workbench(tmp_path / "workbench.sqlite") as address:
        yield address


def _post(address, path, raw, *, length_header=None):
    """Send a raw body with an optionally overridden Content-Length."""
    host, port = address[0], address[1]
    connection = HTTPConnection(host, port, timeout=5)
    try:
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", "application/json")
        announced = len(raw) if length_header is None else length_header
        connection.putheader("Content-Length", announced)
        connection.endheaders()
        body_bytes = raw if isinstance(raw, bytes) else raw.encode()
        if body_bytes:
            try:
                connection.send(body_bytes)
            except (BrokenPipeError, ConnectionResetError):
                # The server intentionally rejects oversized Content-Length
                # with 413 and closes the socket without draining the body.
                pass
        response = connection.getresponse()
        payload = response.read()
        return response.status, payload
    finally:
        connection.close()


def test_oversized_json_body_is_refused_with_413(workbench):
    """A body above the shared ceiling is 413, not a read into memory."""
    oversized = b'{"query":"' + b"a" * (MAX_JSON_BODY_BYTES + 64) + b'"}'
    status, payload = _post(workbench, "/api/search", oversized)
    assert status == 413
    body = json.loads(payload.decode("utf-8"))
    assert body["ok"] is False
    assert body["code"] == "body_too_large"


def test_body_exactly_at_the_ceiling_is_not_refused_as_too_large(workbench):
    """The ceiling is inclusive: only strictly larger bodies are 413."""
    # A well-formed JSON object padded to exactly the ceiling in bytes.
    filler = "a" * (MAX_JSON_BODY_BYTES - len('{"query":""}'))
    raw = ('{"query":"%s"}' % filler).encode("utf-8")
    assert len(raw) == MAX_JSON_BODY_BYTES
    status, payload = _post(workbench, "/api/search", raw)
    assert status == 400
    assert json.loads(payload)["code"] == "not_found"


@pytest.mark.parametrize("bad_length", ["abc", "-5", "", "1e9", "0x10"])
def test_malformed_content_length_is_refused_with_400(workbench, bad_length):
    """A length that cannot be trusted is the caller's mistake, not a 413."""
    status, payload = _post(workbench, "/api/search", b"{}", length_header=bad_length)
    assert status == 400
    body = json.loads(payload.decode("utf-8"))
    assert body["ok"] is False
    assert body["code"] == "invalid_length"


@pytest.mark.parametrize("raw_length", [" 12", "+12", "12 ", "\t12"])
def test_non_canonical_content_length_is_refused_at_the_handler(raw_length):
    """Whitespace- or sign-padded lengths are refused, not silently trimmed.

    These cannot be driven over a socket: http.client normalises the header
    before it is sent, so the padded value never reaches the server. The
    handler-level assertion is the one that pins the rule.
    """

    class Handler:
        _body = server_module.Handler._body

        def __init__(self, length):
            self.headers = Message()
            self.headers["Content-Length"] = length
            self.close_connection = False

    with pytest.raises(WorkbenchRefused) as caught:
        Handler(raw_length)._body()
    assert caught.value.code == "invalid_length"
    assert refusal_response(caught.value)[0] == 400


def test_body_ceiling_applies_without_an_explicit_max_bytes():
    """A call site that passes no limit still gets the global one.

    This is the actual regression: the loader used to accept any length when
    `max_bytes` was None.
    """

    class Handler:
        _body = server_module.Handler._body

        def __init__(self, length):
            self.headers = Message()
            self.headers["Content-Length"] = str(length)
            self.close_connection = False

    handler = Handler(MAX_JSON_BODY_BYTES + 1)
    with pytest.raises(WorkbenchRefused) as caught:
        handler._body()
    assert caught.value.code == "body_too_large"
    assert refusal_response(caught.value)[0] == 413
    assert handler.close_connection is True


def test_explicit_max_bytes_can_only_tighten_the_global_ceiling():
    """A per-endpoint limit smaller than the global one still wins."""

    class Handler:
        _body = server_module.Handler._body

        def __init__(self, length):
            self.headers = Message()
            self.headers["Content-Length"] = str(length)
            self.close_connection = False

    # 16 KiB endpoint limit: a 20 KiB body is refused even though it is far
    # below the 2 MiB global ceiling.
    handler = Handler(20_000)
    with pytest.raises(WorkbenchRefused) as caught:
        handler._body(max_bytes=16_384)
    assert caught.value.code == "body_too_large"


def test_non_loopback_host_without_the_flag_refuses_to_start(tmp_path, monkeypatch):
    """Binding the LAN is an explicit act; without the flag the CLI exits non-zero."""
    started = []
    monkeypatch.setattr(server_module, "build_server",
                        lambda *a, **k: started.append(a) or pytest.fail(
                            "must not build a server for a non-loopback host"))
    code = server_module.main(["--store", str(tmp_path / "w.sqlite"), "--host", "0.0.0.0"])
    assert code != 0
    assert started == []


def test_non_loopback_host_with_the_flag_starts(tmp_path, monkeypatch):
    """The flag is the documented escape hatch, so it must actually work."""
    calls = []

    class FakeServer:
        class state:
            store_path = str(tmp_path / "w.sqlite")

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_build(store, host, port, frontend, **kwargs):
        calls.append((store, host, port))
        return FakeServer()

    monkeypatch.setattr(server_module, "build_server", fake_build)
    code = server_module.main(["--store", str(tmp_path / "w.sqlite"),
                               "--host", "0.0.0.0", "--allow-non-loopback"])
    assert code == 0
    assert calls and calls[0][1] == "0.0.0.0"


def test_loopback_default_needs_no_flag(tmp_path, monkeypatch):
    """The default bind keeps working without any new required argument."""
    calls = []

    class FakeServer:
        class state:
            store_path = str(tmp_path / "w.sqlite")

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(server_module, "build_server",
                        lambda store, host, port, frontend, **kw:
                        calls.append((store, host, port)) or FakeServer())
    assert server_module.main(["--store", str(tmp_path / "w.sqlite")]) == 0
    assert calls and calls[0][1] == "127.0.0.1"


def test_refusal_response_keeps_generic_400_for_refusals_without_a_status():
    """Existing refusals must keep the status they had before this change."""
    plain = WorkbenchRefused("bad_json", "不是合法 JSON")
    assert refusal_response(plain)[0] == 400
    forbidden = WorkbenchRefused("not_authorised", "无权限")
    assert refusal_response(forbidden)[0] == 403
    # And the new status stays out of the response body.
    explicit = WorkbenchRefused("body_too_large", "太大", status=413)
    status, body = refusal_response(explicit)
    assert status == 413
    assert "status" not in body



@pytest.mark.parametrize("path, extra_headers, expected_status, expected_code", [
    ("/api/case", [("Content-Length", "2")], 400, "invalid_length"),
    ("/api/case", [("Transfer-Encoding", "chunked")], 400, "invalid_length"),
    ("/api/audit/excel-bom", [("Content-Length", "2")], 400, "invalid_body_length"),
    ("/api/chatbi/query", [("Transfer-Encoding", "chunked")], 400, "invalid_length"),
])
def test_ambiguous_framing_closes_the_connection(workbench, path, extra_headers, expected_status, expected_code):
    connection = HTTPConnection(*workbench, timeout=5)
    try:
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", "2")
        for name, value in extra_headers:
            connection.putheader(name, value)
        connection.endheaders(b"{}")
        response = connection.getresponse()
        assert response.status == expected_status
        assert response.getheader("Connection") == "close"
        assert json.loads(response.read())["code"] == expected_code

        # The client can reconnect and use the service normally.
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        assert response.status == 200 and json.loads(response.read())["ok"]
    finally:
        connection.close()


def test_truncated_json_body_is_refused(workbench):
    import socket

    connection = HTTPConnection(*workbench, timeout=5)
    try:
        connection.putrequest("POST", "/api/case")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", "10")
        connection.endheaders(b"{}")
        connection.sock.shutdown(socket.SHUT_WR)
        response = connection.getresponse()
        assert response.status == 400
        assert response.getheader("Connection") == "close"
        assert json.loads(response.read())["code"] == "invalid_body_length"
    finally:
        connection.close()
