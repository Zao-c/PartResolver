# -*- coding: utf-8 -*-
"""Minimal, spec-conformant MCP server core (JSON-RPC 2.0 over stdio).

WHY NOT THE OFFICIAL SDK
    `pip install mcp` cannot complete in this environment: TCP reaches pypi but
    the TLS handshake times out, so the wheel never downloads.  MCP is a
    published JSON-RPC 2.0 protocol, not an SDK feature, so the protocol is
    implemented directly against the specification.  Nothing here is a
    "pretend" server: a real MCP client connects over stdio and gets real
    `initialize` / `tools/list` / `tools/call` behaviour.

TRANSPORT
    stdio with newline-delimited JSON (the MCP stdio framing: one JSON-RPC
    message per line, no Content-Length header).  stdout carries protocol
    messages ONLY -- every log line goes to stderr, otherwise it corrupts the
    stream and the client reports a parse error.

PROTOCOL VERSIONS SUPPORTED
    2024-11-05, 2025-03-26, 2025-06-18.  The server echoes the client's
    requested version when supported, else answers with its preferred one, per
    spec ("if the server does not support the requested version, it MUST
    respond with a version it does support").
"""
from __future__ import annotations

import json
import sys
import traceback

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
PREFERRED_VERSION = "2025-06-18"

SERVER_INFO = {
    "name": "partresolver-mcp",
    "version": "0.1.0",
    "title": "PartResolver read-only part retrieval",
}

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def log(message):
    """Diagnostics go to stderr; stdout is reserved for protocol frames."""
    sys.stderr.write("[partresolver-mcp] %s\n" % message)
    sys.stderr.flush()


class McpServer:
    """Registry + dispatcher.  Transport-agnostic: `handle(msg)` -> response dict."""

    def __init__(self, tools, name=None):
        self.tools = {t.name: t for t in tools}
        self.initialized = False
        self.client_info = None
        self.protocol_version = None
        if name:
            SERVER_INFO["name"] = name

    # ------------------------------------------------------------- methods
    def _initialize(self, params):
        requested = (params or {}).get("protocolVersion")
        if requested in PROTOCOL_VERSIONS:
            negotiated = requested
        else:
            negotiated = PREFERRED_VERSION
        self.protocol_version = negotiated
        self.client_info = (params or {}).get("clientInfo")
        self.initialized = True
        log("initialize: client=%r protocol=%s" % (self.client_info, negotiated))
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                # This server has no resources/prompts/subscriptions: advertising
                # them would make a client wait for features that never arrive.
                "tools": {"listChanged": False},
            },
            "serverInfo": dict(SERVER_INFO),
            "instructions": (
                "PartResolver exposes READ-ONLY industrial spare-part retrieval over a "
                "frozen document version. Every answer carries an evidence id, a PDF page "
                "and the source PDF hash. Ambiguous queries return a candidate set with "
                "clarification conditions instead of guessing. Write operations "
                "(create_part_request) are NOT enabled."
            ),
        }

    def _tools_list(self, params):
        return {"tools": [t.descriptor() for t in self.tools.values()]}

    def _tools_call(self, params):
        params = params or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = self.tools.get(name)
        if tool is None:
            raise RpcError(INVALID_PARAMS, "Unknown tool: %s" % name,
                           {"available": sorted(self.tools)})
        try:
            payload = tool.run(arguments)
        except RpcError:
            raise
        except Exception as exc:  # a tool bug must not kill the connection
            log("tool %s failed: %r" % (name, exc))
            log(traceback.format_exc())
            return {
                "content": [{"type": "text",
                             "text": json.dumps({"error": "tool_execution_failed",
                                                 "tool": name,
                                                 "message": str(exc)[:400]},
                                                ensure_ascii=False)}],
                "isError": True,
            }
        structured = payload if isinstance(payload, dict) else {"result": payload}
        return {
            "content": [{"type": "text",
                         "text": json.dumps(structured, ensure_ascii=False, indent=2)}],
            "structuredContent": structured,
            "isError": False,
        }

    # ------------------------------------------------------------ dispatch
    def handle(self, message):
        """Process one JSON-RPC message.  Returns a response dict, or None for
        notifications (which MUST NOT be answered)."""
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Request must be a JSON object")

        method = message.get("method")
        msg_id = message.get("id")
        is_notification = "id" not in message

        if message.get("jsonrpc") != "2.0":
            if is_notification:
                return None
            return _error(msg_id, INVALID_REQUEST, "jsonrpc must be '2.0'")

        if method is None:
            if is_notification:
                return None
            return _error(msg_id, INVALID_REQUEST, "Missing method")

        try:
            if method == "initialize":
                result = self._initialize(message.get("params"))
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = self._tools_list(message.get("params"))
            elif method == "tools/call":
                result = self._tools_call(message.get("params"))
            elif method.startswith("notifications/"):
                # notifications/initialized and friends: no response at all
                log("notification: %s" % method)
                return None
            elif method == "shutdown":
                result = {}
            else:
                if is_notification:
                    return None
                raise RpcError(METHOD_NOT_FOUND, "Method not found: %s" % method)
        except RpcError as exc:
            if is_notification:
                return None
            return _error(msg_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - defensive
            if is_notification:
                return None
            return _error(msg_id, INTERNAL_ERROR, "Internal error: %s" % exc)

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    # --------------------------------------------------------------- loop
    def serve_stdio(self, stdin=None, stdout=None):
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        log("listening on stdio (%d tools)" % len(self.tools))
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                _write(stdout, _error(None, PARSE_ERROR, "Parse error: %s" % exc))
                continue
            response = self.handle(message)
            if response is not None:
                _write(stdout, response)
        log("stdin closed; exiting")


def _write(stream, payload):
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def _error(msg_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


class Tool:
    """A tool = name + JSON Schema + a callable.  No framework, no magic."""

    def __init__(self, name, title, description, input_schema, handler,
                 read_only=True, annotations=None):
        self.name = name
        self.title = title
        self.description = description
        self.input_schema = input_schema
        self.handler = handler
        self.read_only = read_only
        self.annotations = annotations or {}

    def descriptor(self):
        ann = {
            "title": self.title,
            "readOnlyHint": bool(self.read_only),
            "destructiveHint": False,
            "idempotentHint": bool(self.read_only),
            "openWorldHint": False,
        }
        ann.update(self.annotations)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": ann,
        }

    def run(self, arguments):
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        return self.handler(**arguments)
