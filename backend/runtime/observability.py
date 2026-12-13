"""Request-local timing and usage for the workbench and runtime."""
from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from threading import Lock
from uuid import uuid4

_CURRENT = ContextVar("partresolver_ledger", default=None)
_WRITE_LOCK = Lock()
_LOG = logging.getLogger(__name__)
STAGES = ("retrieval_ms", "llm_ms", "render_ms")


class Ledger:
    def __init__(self, method, path):
        self.started = time.perf_counter()
        self.status = 500
        self.active = set()
        self.record = {
            "request_id": uuid4().hex, "ts": time.time(), "method": method, "path": path,
            "route_tier": "deterministic", "route_reason": "local_operation",
            "model": None, "actual_model": None, "model_calls": [],
            "prompt_tokens": 0, "completion_tokens": 0,
            "estimated_cost_usd": 0.0, "pricing_status": None, "usage_complete": True,
            **dict.fromkeys(STAGES, 0.0),
        }

    def elapsed_ms(self):
        return (time.perf_counter() - self.started) * 1000

    def finish(self):
        self.record.update(status=self.status, total_ms=round(self.elapsed_ms(), 3))
        self.record.update({key: round(self.record[key], 3) for key in STAGES})
        path = Path(os.getenv("PR_TELEMETRY_PATH") or
                    Path(__file__).resolve().parents[2] / ".artifacts/telemetry/ledger.jsonl")
        try:
            with _WRITE_LOCK:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(self.record, ensure_ascii=False) + "\n")
        except OSError:
            _LOG.exception("Could not persist telemetry for %s", self.record["request_id"])


@contextmanager
def request(method, path):
    ledger = Ledger(method, path)
    token = _CURRENT.set(ledger)
    try:
        yield ledger
    finally:
        _CURRENT.reset(token)
        ledger.finish()


def current():
    return _CURRENT.get()


@contextmanager
def stage(name):
    ledger = current()
    if ledger is None or ledger.active:
        # Nested operations belong to the outer stage. Count wall time once.
        yield
        return
    ledger.active.add(name)
    started = time.perf_counter()
    try:
        yield
    finally:
        ledger.record[name] += (time.perf_counter() - started) * 1000
        ledger.active.remove(name)


def timed(name):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with stage(name):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def _merge_pricing_status(ledger, status):
    """Widen the request pricing status to the least certain call it made."""
    if not status:
        return
    order = {"known": 0, "free": 1, "unknown": 2}
    current_status = ledger.record.get("pricing_status")
    if current_status is None:
        ledger.record["pricing_status"] = status
        return
    if order.get(status, 2) > order.get(current_status, 2):
        ledger.record["pricing_status"] = status


def record_model_call(model, outcome, usage):
    """Account one model call; "model" is the model actually requested.

    A model the rate table does not carry may be priced unknown. Such a call
    is recorded with estimated_cost_usd None and the request total is flagged
    incomplete, so an unpriced call is never published as free.
    """
    ledger = current()
    if ledger is None:
        return
    ledger.record["model"] = model
    ledger.record["actual_model"] = model
    ledger.record["model_calls"].append({"model": model, "outcome": outcome, "usage": usage})
    if usage is None:
        ledger.record["usage_complete"] = False
        return
    _merge_pricing_status(ledger, usage.get("pricing_status"))
    cost = usage.get("estimated_cost_usd")
    if cost is None:
        # Tokens are real even when the price is not; only the money is unknown.
        ledger.record["prompt_tokens"] += usage["prompt_tokens"]
        ledger.record["completion_tokens"] += usage["completion_tokens"]
        ledger.record["usage_complete"] = False
        if ledger.record.get("estimated_cost_usd") is not None:
            ledger.record["estimated_cost_usd"] = None
        return
    for key in ("prompt_tokens", "completion_tokens", "estimated_cost_usd"):
        value = ledger.record.get(key)
        if value is None:
            continue
        ledger.record[key] = value + usage[key]
    if ledger.record.get("estimated_cost_usd") is None:
        ledger.record["usage_complete"] = False
