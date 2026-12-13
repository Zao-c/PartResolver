# -*- coding: utf-8 -*-
"""A REAL MCP client: spawns the server as a subprocess and speaks stdio.

WHY A SUBPROCESS CLIENT AND NOT AN IN-PROCESS CALL
    Calling `tools.search_parts(...)` directly would prove the Python function
    works -- it would NOT prove the MCP server does.  Transport framing,
    initialize handshake, notification handling, schema validity and error
    mapping are exactly the parts that break in real use.  So this client:
      * launches `mcp/server.py` with subprocess.Popen,
      * writes newline-delimited JSON to its stdin,
      * reads newline-delimited JSON from its stdout,
      * and never imports the tool module.

It is intentionally strict: any stdout line that is not valid JSON fails the
test, because a stray print() is the #1 way an MCP server breaks.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))
SERVER = os.path.join(HERE, "server.py")
PROTOCOL = "2025-06-18"


class McpClient:
    def __init__(self, server_path=SERVER, timeout=180):
        env = dict(os.environ)
        env.update({"PYTHONIOENCODING": "utf-8", "USE_FLAX": "0", "USE_TF": "0",
                    "PYTHONPATH": os.pathsep.join([PROJECT, os.path.join(PROJECT, "backend")])})
        self.timeout = timeout
        self.proc = subprocess.Popen(
            [sys.executable, server_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1, cwd=PROJECT, env=env,
        )
        self._responses = {}
        self._queue = queue.Queue()
        self._next_id = 0
        self.stderr_lines = []
        self.bad_lines = []
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    # ------------------------------------------------------------- plumbing
    def _read_stdout(self):
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            try:
                self._queue.put(json.loads(line))
            except json.JSONDecodeError:
                # A non-JSON line on stdout is a protocol violation.  Record it
                # rather than ignoring it: this is how a stray print() surfaces.
                self.bad_lines.append(line)

    def _read_stderr(self):
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip("\n"))

    def _request(self, method, params=None):
        self._next_id += 1
        msg_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        deadline = time.time() + self.timeout
        while time.time() < deadline:
            try:
                msg = self._queue.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError("MCP error %s: %s"
                                       % (msg["error"].get("code"), msg["error"].get("message")))
                return msg.get("result")
        raise TimeoutError("no response to %s within %ss" % (method, self.timeout))

    def notify(self, method, params=None):
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    # ---------------------------------------------------------------- API
    def initialize(self):
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "w6-mcp-test-client", "version": "0.1.0"},
        })
        self.notify("notifications/initialized")
        return result

    def list_tools(self):
        return self._request("tools/list", {})

    def call_tool(self, name, arguments=None):
        return self._request("tools/call", {"name": name, "arguments": arguments or {}})

    def ping(self):
        return self._request("ping", {})

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def main():
    """Smoke: initialize, list tools, call each one once."""
    client = McpClient()
    try:
        init = client.initialize()
        print("server    :", json.dumps(init.get("serverInfo"), ensure_ascii=False))
        print("protocol  :", init.get("protocolVersion"))
        tools = client.list_tools()["tools"]
        print("tools     :", [t["name"] for t in tools])
        for name, args in (
            ("search_parts", {"description": "垫圈", "limit": 3}),
            ("get_assembly_bom", {"assembly_number": "1515495-0100", "limit": 3}),
            ("get_part_evidence", {"part_number": "90430-0335", "limit": 2}),
            ("compare_document_versions", {"part_number": "1514907-0000"}),
        ):
            res = client.call_tool(name, args)
            payload = res.get("structuredContent") or {}
            print("%-26s isError=%s keys=%s"
                  % (name, res.get("isError"), sorted(payload)[:6]))
        print("stderr lines:", len(client.stderr_lines))
        print("bad stdout lines:", len(client.bad_lines))
        return 0 if not client.bad_lines else 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
