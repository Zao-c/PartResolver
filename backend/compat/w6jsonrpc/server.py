# -*- coding: utf-8 -*-
"""PartResolver MCP server -- hand-written JSON-RPC 2.0 over stdio.

    python experiments/w6_finalization/w6jsonrpc/server.py

Runs on the PROJECT interpreter (Python 3.9.13).  The official SDK requires
>=3.10 and therefore cannot be used here at all -- that is why this
implementation exists.

WHY THE PACKAGE IS NAMED w6jsonrpc AND NOT mcp
    This project previously kept the local protocol layer in a directory called
    `mcp/`, which SHADOWED the official MCP SDK whenever the working directory
    was w6_finalization.  The failure mode was nasty: `import mcp` succeeded but
    returned a package with no `server` submodule, so the error surfaced much
    later.  The package was renamed to `w6jsonrpc` to give the name `mcp` back to
    the official SDK.  See W6.2-MCP-RUNTIME-AUDIT.md section 5.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
W6_ROOT = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(W6_ROOT))

for _p in (W6_ROOT, os.path.join(PROJECT, "backend"), PROJECT):
    if _p not in sys.path:
        sys.path.append(_p)

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("USE_FLAX", "0")
os.environ.setdefault("USE_TF", "0")

from w6jsonrpc.core import McpServer  # noqa: E402
from w6jsonrpc.tools import TOOLS  # noqa: E402


def build_server():
    return McpServer(TOOLS)


def main():
    server = build_server()
    try:
        server.serve_stdio()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
