# -*- coding: utf-8 -*-
"""Checkpointer factory: one place that decides where state persists.

Backend choice (documented, not hidden)
---------------------------------------
M20 planned PostgreSQL + PostgresSaver. This machine has no PostgreSQL server and
no psycopg, so R03 uses SqliteSaver. The checkpoint CONTRACT (durable across
processes, keyed by thread_id) is identical; only the backend differs.

Switching to Postgres later means changing the branch below, nothing else:
    if backend == "postgres": use langgraph.checkpoint.postgres.PostgresSaver
"""
from __future__ import annotations

import importlib.util
import os
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

LEGACY_APP = Path(__file__).resolve().parents[2] / "experiments" / "maintenance_agent"
DEPS = LEGACY_APP / ".deps"
RUNTIME_DIR = LEGACY_APP / ".runtime"


def ensure_deps_on_path():
    """langgraph is installed into the app's isolated .deps, not the system env."""
    if (DEPS.is_dir() and str(DEPS) not in sys.path
            and importlib.util.find_spec("langgraph") is None):
        sys.path.insert(0, str(DEPS))


def default_path():
    env = os.environ.get("R03_CHECKPOINT")
    if env:
        return Path(env)
    return RUNTIME_DIR / "checkpoints.sqlite"


def available() -> dict:
    ensure_deps_on_path()
    out = {"langgraph": False, "sqlite_saver": False, "postgres_saver": False,
           "deps_dir": str(DEPS), "deps_present": DEPS.is_dir()}
    try:
        import langgraph  # noqa: F401
        out["langgraph"] = True
    except Exception:
        pass
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: F401
        out["sqlite_saver"] = True
    except Exception:
        pass
    try:
        from langgraph.checkpoint.postgres import PostgresSaver  # noqa: F401
        out["postgres_saver"] = True
    except Exception:
        pass
    return out


class NotACheckpoint(RuntimeError):
    """The target is not a supported runtime checkpoint file."""


def _readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def validate_path(path):
    target = Path(path).resolve()
    if not target.exists() or (target.is_file() and target.stat().st_size == 0):
        return
    try:
        with closing(_readonly(target)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables == {"checkpoints", "writes"}:
                conn.execute("SELECT thread_id, checkpoint_ns, checkpoint_id, metadata FROM checkpoints LIMIT 0")
                return
    except sqlite3.Error as exc:
        raise NotACheckpoint(f"invalid checkpoint database: {target}") from exc
    raise NotACheckpoint(f"not an R03 checkpoint database: {target}")


def thread_metadata(path, thread_id):
    """Read metadata without letting SqliteSaver initialize or write the database."""
    target = Path(path).resolve()
    if not target.is_file() or target.stat().st_size == 0:
        return None
    with closing(_readonly(target)) as conn:
        row = conn.execute(
            "SELECT metadata FROM checkpoints WHERE thread_id=? AND checkpoint_ns='' "
            "ORDER BY checkpoint_id DESC LIMIT 1", (thread_id,)).fetchone()
    if not row:
        return None
    metadata = json.loads(row[0] or '{}')
    if not isinstance(metadata, dict):
        raise NotACheckpoint("invalid checkpoint metadata")
    return metadata


def make_saver(path=None, backend="sqlite"):
    """Return a context manager yielding a checkpointer.

    Callers use:  with make_saver(p) as saver: graph.compile(checkpointer=saver)
    """
    ensure_deps_on_path()
    if backend == "postgres":  # pragma: no cover - no server on this host
        from langgraph.checkpoint.postgres import PostgresSaver
        dsn = os.environ.get("R03_PG_DSN")
        if not dsn:
            raise RuntimeError("R03_PG_DSN is not set; PostgreSQL backend needs a DSN")
        return PostgresSaver.from_conn_string(dsn)
    if str(path) == ":memory:":
        from langgraph.checkpoint.sqlite import SqliteSaver
        return SqliteSaver.from_conn_string(":memory:")
    target = (Path(path) if path else default_path()).resolve()
    validate_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    from langgraph.checkpoint.sqlite import SqliteSaver
    return SqliteSaver.from_conn_string(str(target))
