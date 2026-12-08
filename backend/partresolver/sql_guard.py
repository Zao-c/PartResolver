"""Validate a deliberately bounded SELECT dialect before any SQLite execution."""
from __future__ import annotations

import json
from pathlib import Path

import sqlglot
from sqlglot import exp


def load_semantics() -> dict:
    return json.loads(Path(__file__).with_name("chatbi_semantics.json").read_text(encoding="utf-8"))


class QueryRefused(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_SCALARS = {
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.Paren, exp.Or, exp.And,
    exp.Not, exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Is, exp.In,
    exp.Between, exp.Like, exp.Literal, exp.Boolean, exp.Null, exp.Identifier,
    exp.Column, exp.Star, exp.Distinct, exp.Alias,
}
_STRUCTURE = {exp.Select, exp.From, exp.Table, exp.TableAlias, exp.Join, exp.Where,
              exp.Group, exp.Having, exp.Order, exp.Ordered, exp.Limit}
_OPTIONS = {"expressions", "distinct", "from", "joins", "where", "group", "having", "order", "limit"}


class SQLGuard:
    def __init__(self, semantics: dict):
        self.semantics = semantics

    def _parse(self, sql: str) -> exp.Select:
        if not isinstance(sql, str) or not sql or len(sql) > 4096:
            raise QueryRefused("DISALLOWED_STATEMENT", "仅允许长度受限的单条 SELECT 查询。")
        try:
            statements = sqlglot.parse(sql, read="sqlite")
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            raise QueryRefused("DISALLOWED_STATEMENT", "无法解析受控 SELECT 查询。") from exc
        if len(statements) != 1 or type(statements[0]) is not exp.Select:
            raise QueryRefused("DISALLOWED_STATEMENT", "仅允许一条 SELECT 查询。")
        statement = statements[0]
        nodes = list(statement.walk())
        if (len(nodes) > 256 or any(value for key, value in statement.args.items() if key not in _OPTIONS)
                or any(type(node) is exp.Select for node in nodes[1:])):
            raise QueryRefused("DISALLOWED_STATEMENT", "查询超出受控 SELECT 语法范围。")
        self._validate_nodes(nodes)
        statement.comments = None
        return statement

    def _validate_nodes(self, nodes):
        permitted = self.semantics["functions"]
        for node in nodes:
            kind = type(node)
            if isinstance(node, exp.Func) and kind not in _SCALARS:
                if isinstance(node, exp.Anonymous) or node.sql_name() not in permitted:
                    raise QueryRefused("DISALLOWED_FUNCTION", "查询引用了未开放的函数。")
            elif kind not in _SCALARS | _STRUCTURE:
                raise QueryRefused("DISALLOWED_STATEMENT", "查询包含未开放的 SQL 结构。")
            if kind is exp.Star and (type(node.parent) is not exp.Count or any(node.args.values())):
                raise QueryRefused("UNAUTHORIZED_COLUMN", "仅 COUNT(*) 可使用星号。")

    def _resolve_tables(self, statement, policy):
        from_clause = statement.args.get("from")
        if not from_clause or type(from_clause.this) is not exp.Table:
            raise QueryRefused("UNAUTHORIZED_TABLE", "查询必须从受控数据表读取。")
        tables = [from_clause.this]
        for join in statement.args.get("joins", []):
            if (type(join.this) is not exp.Table or join.side not in ("", "LEFT")
                    or join.kind not in ("", "INNER", "OUTER") or join.method or not join.args.get("on")
                    or any(value for key, value in join.args.items()
                           if key not in ("this", "side", "kind", "on"))):
                raise QueryRefused("DISALLOWED_STATEMENT", "关联须使用带 ON 条件的普通连接。")
            tables.append(join.this)

        bindings = {}
        for table in tables:
            alias = table.args.get("alias")
            if (any(value for key, value in table.args.items() if key not in ("this", "alias"))
                    or not isinstance(table.this, exp.Identifier)
                    or (alias and alias.args.get("columns"))):
                raise QueryRefused("UNAUTHORIZED_TABLE", "仅可查询指定快照中的普通数据表。")
            name = table.name.lower()
            if name not in self.semantics["tables"] or name not in policy["tables"]:
                raise QueryRefused("UNAUTHORIZED_TABLE", "当前角色无权查询该数据表。")
            label = table.alias_or_name.lower()
            if label in bindings:
                raise QueryRefused("UNAUTHORIZED_TABLE", "数据表别名必须唯一。")
            bindings[label] = self.semantics["tables"][name]["columns"]
        return tables, bindings

    def _resolve_columns(self, statement, bindings):
        output = [projection.alias.lower() for projection in statement.expressions if projection.alias]
        if len(output) != len(set(output)):
            raise QueryRefused("UNAUTHORIZED_COLUMN", "输出列别名必须唯一。")
        for column in statement.find_all(exp.Column):
            if column.db or column.catalog or not isinstance(column.this, exp.Identifier):
                raise QueryRefused("UNAUTHORIZED_COLUMN", "列引用须位于已授权的查询范围。")
            name = column.name.lower()
            if column.table:
                if name in bindings.get(column.table.lower(), {}):
                    continue
            elif (type(column.parent) is exp.Ordered and column.parent.parent is statement.args.get("order")
                    and name in output):
                continue
            else:
                matches = [label for label, columns in bindings.items() if name in columns]
                if len(matches) == 1:
                    column.set("table", exp.to_identifier(matches[0]))
                    continue
            raise QueryRefused("UNAUTHORIZED_COLUMN", "列未开放，或缺少唯一的表限定符。")

    def rewrite(self, sql: str, role: str) -> str:
        policy = self.semantics["roles"].get(role)
        if policy is None:
            raise QueryRefused("UNAUTHORIZED_ROLE", "当前角色未开放问数权限。")
        select = self._parse(sql)
        tables, bindings = self._resolve_tables(select, policy)
        self._resolve_columns(select, bindings)
        # Scope each source before a join or aggregation, including the nullable
        # side of LEFT JOIN. The outer expression cannot weaken this predicate.
        for table in tables:
            name = table.name.lower()
            alias = table.alias_or_name
            contract = self.semantics["tables"][name]
            predicate = exp.column(contract["scope"]).isin(*(exp.Literal.string(site) for site in policy["sites"]))
            filtered = exp.select(*(exp.column(column) for column in contract["columns"]))
            filtered.from_(exp.to_table(name), copy=False).where(predicate, copy=False)
            table.replace(filtered.subquery(alias=alias))

        cap = self.semantics["max_rows"]
        limit = select.args.get("limit")
        if limit is not None:
            value = limit.expression
            if type(value) is not exp.Literal or not value.is_int or int(value.this) <= 0:
                raise QueryRefused("DISALLOWED_LIMIT", "LIMIT 只接受正整数。")
            cap = min(cap, int(value.this))
        select.limit(cap, copy=False)
        return select.sql(dialect="sqlite", identify=True, comments=False)
