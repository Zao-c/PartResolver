"""Plan a scoped analytical read and execute it against an immutable snapshot."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from runtime import model_routing, observability, routing

from .chatbi_plan import Planner
from .sql_guard import QueryRefused, SQLGuard, load_semantics

_REPAIRABLE = {"UNAUTHORIZED_JOIN", "UNAUTHORIZED_COLUMN"}


class ChatBI:
    def __init__(self, database, *, model_enabled=None, source_status="approved"):
        self.database = Path(database)
        # The analytical read has one outbound channel; the caller states the
        # authorization status of the data behind the question.
        self.source_status = source_status
        self.semantics = load_semantics()
        self.planner = Planner(self.semantics)
        self.guard = SQLGuard(self.semantics)
        self.model_enabled = os.getenv("PR_CHATBI_MODEL") == "deepseek" if model_enabled is None else model_enabled

    def query(self, question: str, *, role: str, dry_run: bool = False) -> dict:
        result = {"status": "refused", "original_sql": None, "rewritten_sql": None,
                  "rows": [], "columns": [], "metric_definitions": {}, "query_plan": [],
                  "dry_run": dry_run,
                  "semantics_version": self.semantics["version"]}
        ledger = observability.current()
        if ledger is not None:
            ledger.record["route_reason"] = "chatbi_local_plan"
        try:
            if role not in self.semantics["roles"]:
                raise QueryRefused("UNAUTHORIZED_ROLE", "当前角色未开放问数权限。")
            plan = self.planner.parse(question)
            sql, definitions = self.planner.compile(plan)
            if self.model_enabled:
                sql, repair = self._model_sql(plan, sql, role)
                if repair is not None:
                    result["repair_attempt"] = repair
            result.update(original_sql=sql, metric_definitions=definitions)
            with observability.stage("retrieval_ms"):
                result["rewritten_sql"] = self.guard.rewrite(sql, role)
                with self._read_snapshot(role) as connection:
                    result["query_plan"] = self._explain(connection, result["rewritten_sql"])
                    if not dry_run:
                        cursor = connection.execute(result["rewritten_sql"])
                        columns = [column[0] for column in cursor.description]
                        result.update(columns=columns, rows=[dict(zip(columns, row)) for row in cursor])
            result["status"] = "ok"
        except QueryRefused as exc:
            result.update(refusal_code=exc.code, message=str(exc),
                          repair_hint=exc.repair_hint or self.guard.repair_hint(role, exc.code))
        return result

    def dry_plan(self, sql: str, role: str) -> list[dict]:
        """Return the read-only execution plan for SQL accepted by the guard."""
        with observability.stage("retrieval_ms"):
            rewritten = self.guard.rewrite(sql, role)
            with self._read_snapshot(role) as connection:
                return self._explain(connection, rewritten)

    @staticmethod
    def _explain(connection, sql):
        return [
            {"id": node, "parent": parent, "detail": detail}
            for node, parent, _, detail in connection.execute("EXPLAIN QUERY PLAN " + sql)
        ]

    def _model_sql(self, plan, expected, role):
        # Approve the deterministic plan before a remote call, including its
        # role and budget. The model receives validated fields/values only.
        canonical = self.guard.rewrite(expected, role)
        model = model_routing.MODELS[routing.LIGHT]
        ledger = observability.current()
        if ledger is not None:
            ledger.record.update(route_tier=routing.LIGHT, route_reason="chatbi_model_sql")
        instructions = (
            'Convert the typed analytics plan to SQLite SELECT and return only JSON {"sql":"..."}. '
            "Use the semantics contract exactly. Alias the primary table s, related tables j1 onwards. "
            "Alias dimensions and metric by their keys. For stable ties sort by grouping dimensions "
            "or the primary key for a detail query. Top-N groups without an explicit sort order use "
            "descending metric. Leave scope and the default limit to the server. Do not use subqueries. "
            "If the SQL guard sends a repair hint, correct the previous SQL while preserving the typed plan."
        )
        schema = {key: self.semantics[key] for key in ("tables", "fields", "metrics", "joins")}
        body = {"model": model, "thinking": {"type": "disabled"}, "max_tokens": 512,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": instructions},
                             {"role": "user", "content": json.dumps({"plan": asdict(plan), "schema": schema})}]}
        candidate, repair = self._request_model_sql(body, model, role, canonical)
        if repair is not None:
            body["messages"].extend([
                {"role": "assistant", "content": json.dumps({"sql": candidate})},
                {"role": "user", "content": json.dumps(repair, ensure_ascii=False)},
            ])
            candidate, second_refusal = self._request_model_sql(body, model, role, canonical)
            if second_refusal is not None:
                candidate = None
            repair = {
                "refusal_code": repair["code"],
                "repair_hint": repair["repair_hint"],
                "applied": candidate is not None,
            }
        if ledger is not None:
            ledger.record["fallback_used"] = candidate is None
        return (candidate if candidate is not None else expected), repair

    def _request_model_sql(self, body, model, role, canonical):
        usage = None
        outcome = "transport_error"
        allowed, reason = model_routing.check_egress_allowed("chatbi", self.source_status)
        try:
            if not allowed:
                outcome = reason
                return None, None
            if model_routing.budget_exceeded(model_routing.pricing_status(model)):
                model_routing._record_egress("chatbi", False, "budget_exceeded")
                outcome = "budget_exceeded"
                return None, None
            key = model_routing.api_key()
            request = Request("https://api.deepseek.com/chat/completions", data=json.dumps(body).encode(),
                              headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
            outcome = "transport_error"
            with observability.stage("llm_ms"):
                with urlopen(request, timeout=6) as response:
                    payload = json.load(response)
            outcome = "invalid_plan"
            usage = model_routing._usage(model, payload.get("usage"))
            content, finish_reason = model_routing._model_text(payload)
            if content is None:
                return None, None
            reply = json.loads(content)
            candidate = reply.get("sql") if isinstance(reply, dict) else None
            if finish_reason == "stop" and isinstance(candidate, str):
                try:
                    if self.guard.rewrite(candidate, role) == canonical:
                        outcome = "accepted"
                        return candidate, None
                except QueryRefused as exc:
                    if exc.code in _REPAIRABLE:
                        outcome = exc.code
                        return candidate, {"code": exc.code, "message": str(exc), "repair_hint": exc.repair_hint}
        except HTTPError as exc:
            outcome = f"http_{exc.code}"
            exc.close()
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            pass
        finally:
            observability.record_model_call(model, outcome, usage)
        return None, None

    @contextmanager
    def _read_snapshot(self, role):
        deadline = monotonic() + 0.25
        interrupted = False
        policy = self.semantics["roles"][role]

        def progress():
            nonlocal interrupted
            interrupted = monotonic() >= deadline
            return int(interrupted)

        def authorize(action, subject, argument, database, origin):
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and database == "main" and origin is None:
                if subject in policy["tables"] and (
                        not argument or argument in self.semantics["tables"][subject]["columns"]):
                    return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and argument and argument.upper() in self.semantics["functions"]:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        uri = self.database.resolve().as_uri() + "?mode=ro&immutable=1"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.set_progress_handler(progress, 1000)
                connection.set_authorizer(authorize)
                yield connection
        except sqlite3.Error as exc:
            if interrupted:
                code, message = "QUERY_TIMEOUT", "查询超过只读沙箱执行时间。"
            else:
                code, message = "QUERY_EXECUTION_ERROR", "查询未能在只读快照中预检或执行。"
            raise QueryRefused(code, message, self.guard.repair_hint(role, code)) from exc
