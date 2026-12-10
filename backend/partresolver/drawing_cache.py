"""Cache boolean sheet comparisons for pages in a verified PDF snapshot."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SheetMatchKey:
    pdf_sha256: str
    first_page: int
    other_page: int
    parameters: tuple

    def encode(self) -> str:
        return json.dumps(
            (self.pdf_sha256, self.first_page, self.other_page, self.parameters),
            separators=(",", ":"), allow_nan=False,
        )


@dataclass(frozen=True)
class CacheStats:
    memory_hits: int
    disk_hits: int
    misses: int


class DrawingCache:
    """Bounded memory LRU with an optional SQLite tier shared across processes."""

    def __init__(self, capacity: int = 1024, sqlite_path: Path | None = None):
        if capacity < 1:
            raise ValueError("cache capacity must be positive")
        self._capacity = capacity
        self._path = sqlite_path
        self._memory: OrderedDict[SheetMatchKey, bool] = OrderedDict()
        self._lock = Lock()
        self._memory_hits = self._disk_hits = self._misses = 0
        if self._path is not None:
            self._sqlite(
                "CREATE TABLE IF NOT EXISTS drawing_sheet_match ("
                "cache_key TEXT PRIMARY KEY, matched INTEGER NOT NULL CHECK (matched IN (0, 1)))"
            )

    def _sqlite(self, statement, params=()):
        if self._path is None:
            return None
        try:
            with closing(sqlite3.connect(self._path, timeout=0.1)) as conn, conn:
                return conn.execute(statement, params).fetchone()
        except (sqlite3.Error, OSError):
            _LOG.warning("Drawing cache SQLite operation failed")
            return None

    def _remember(self, key, value):
        self._memory[key] = value
        self._memory.move_to_end(key)
        if len(self._memory) > self._capacity:
            self._memory.popitem(last=False)

    def get(self, key: SheetMatchKey) -> bool | None:
        with self._lock:
            if key in self._memory:
                self._memory_hits += 1
                self._memory.move_to_end(key)
                return self._memory[key]
            if self._path is not None:
                row = self._sqlite(
                    "SELECT matched FROM drawing_sheet_match WHERE cache_key=?", (key.encode(),)
                )
                if row is not None and type(row[0]) is int and row[0] in (0, 1):
                    self._disk_hits += 1
                    value = bool(row[0])
                    self._remember(key, value)
                    return value
            self._misses += 1
            return None

    def put(self, key: SheetMatchKey, value: bool) -> None:
        if type(value) is not bool:
            raise TypeError("drawing cache accepts boolean results only")
        with self._lock:
            self._remember(key, value)
            if self._path is not None:
                self._sqlite(
                    "INSERT OR IGNORE INTO drawing_sheet_match (cache_key, matched) VALUES (?, ?)",
                    (key.encode(), int(value)),
                )

    def stats(self) -> CacheStats:
        with self._lock:
            return CacheStats(self._memory_hits, self._disk_hits, self._misses)


@lru_cache(maxsize=1)
def _configured_cache(path: str) -> DrawingCache:
    return DrawingCache(sqlite_path=Path(path) if path else None)


def drawing_match_cache() -> DrawingCache | None:
    """Enable memory caching by default and SQLite only with an explicit path."""
    if os.environ.get("PARTRESOLVER_DRAWING_CACHE") == "0":
        return None
    return _configured_cache(os.environ.get("PARTRESOLVER_DRAWING_CACHE_SQLITE", ""))
