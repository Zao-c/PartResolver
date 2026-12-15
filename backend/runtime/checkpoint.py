# -*- coding: utf-8 -*-
"""SQLite checkpointer and optional PostgreSQL backend."""
from __future__ import annotations

import os
import json
import sqlite3
from contextlib import closing
from pathlib import Path

LEGACY_APP = Path(__file__).resolve().parents[2] / "experiments" / "maintenance_agent"
RUNTIME_DIR = LEGACY_APP / ".runtime"


def default_path():
    env = os.environ.get("R03_CHECKPOINT")
    if env:
        return Path(env)
    return RUNTIME_DIR / "checkpoints.sqlite"


def available() -> dict:
    out = {"langgraph": False, "sqlite_saver": False, "postgres_saver": False}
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
