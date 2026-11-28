# -*- coding: utf-8 -*-
"""R03 runtime: graph, state, policy bridge, checkpoints, trace.

langgraph is installed into the app-local .deps directory (this machine has no
PostgreSQL and the system interpreter has no langgraph). Importing this package
puts that directory on sys.path once, so every runtime module can just import it.

Warning handling matters here: langgraph.checkpoint.base emits a pending-
deprecation notice AT IMPORT TIME that lands on stderr. The CLI prints JSON on
stdout, so an unfiltered notice corrupts machine-readable output. The filter is
installed BEFORE the first langgraph import, which is the only order that works.
"""
import warnings

warnings.filterwarnings("ignore")

from . import checkpoint as _checkpoint  # noqa: E402

_checkpoint.ensure_deps_on_path()

__all__ = ["checkpoint", "graph"]
