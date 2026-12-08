"""Publish a request-local demo snapshot from the registered synthetic seed."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import config, sources
from .sql_guard import load_semantics


def create_demo_snapshot(path: Path) -> Path:
    seed = config.FIXTURES / "p3_chatbi_seed.json"
    sources.require_path(seed, "read_local", "p3_chatbi_snapshot")
    rows = json.loads(seed.read_text(encoding="utf-8"))
    path = Path(path)
    # Exclusive file creation prevents accidentally replacing a live database.
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path)) as connection, connection:
        for name, contract in load_semantics()["tables"].items():
            columns = [f"{column} {kind} NOT NULL" for column, kind in contract["columns"].items()]
            key = ", ".join(contract["key"])
            connection.execute(f"CREATE TABLE {name} ({', '.join(columns)}, PRIMARY KEY ({key}))")
            placeholders = ", ".join("?" for _ in columns)
            connection.executemany(f"INSERT INTO {name} VALUES ({placeholders})", rows[name])
    return path
