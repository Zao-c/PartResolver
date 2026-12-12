"""Compile combinations of Chinese business terms into SQL for the guard."""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlglot import exp, parse_one

from .sql_guard import QueryRefused

_OPERATORS = {
    "大于等于": exp.GTE, ">=": exp.GTE, "不少于": exp.GTE, "至少": exp.GTE,
    "小于等于": exp.LTE, "<=": exp.LTE, "不超过": exp.LTE, "至多": exp.LTE,
    "大于": exp.GT, ">": exp.GT, "高于": exp.GT, "超过": exp.GT,
    "小于": exp.LT, "<": exp.LT, "低于": exp.LT, "少于": exp.LT,
    "等于": exp.EQ, "=": exp.EQ, "为": exp.EQ,
    "不等于": exp.NEQ, "!=": exp.NEQ,
}
_SPLIT_FIELDS = re.compile(r"\s*(?:和|与|及|、|\+)\s*")
_SPLIT_TESTS = re.compile(r"\s*(?:且|并且|并满足)\s*")
_TOP = re.compile(r"\s*(?:[，,]\s*)?(?:top\s*|前\s*)([0-9]{1,4})\s*(?:条|项|个|名)?$", re.I)
_ORDER = re.compile(r"[，,]\s*(?:按|排序\s+)(?![，,])([^，,]+?)\s*(升序|降序)$")
_FILTER_MARK = re.compile(r"[，,]\s*(筛选|满足|其中|只看|条件[：:]?)\s*")
_QUESTION_END = re.compile(r"\s*(?:有哪些|分别是多少|是多少|有多少|给我看看)?[。？?\s]*$")
_LEADING = re.compile(r"^(?:请\s*)?(?:帮我\s*)?(?:(?:查询|列出|统计|查看|显示|查)(?:一下)?)?\s*")
_DESCENDING_TOP = re.compile(r"[，,]\s*降序排\s*$")
_EACH_GROUP = re.compile(r"各\s*(.+?)\s*的\s*(.+)")
_SITE_STOCK_MAX = re.compile(r"按站点统计(?:一下)?可用库存[，,]\s*看(?:一下|下)?哪个站点余量最多")


def _choices(terms):
    return "|".join(re.escape(name) for name in sorted(terms, key=len, reverse=True))


def _aliases(definitions):
    return {_alias_key(alias): key for key, entry in definitions.items() for alias in entry["names"]}


def _alias_key(text):
    return "".join(text.split()).casefold()


@dataclass(frozen=True)
class Condition:
    field: str
    operator: str
    value: str


@dataclass(frozen=True)
class Plan:
    metric: str | None
    group: tuple[str, ...]
    fields: tuple[str, ...]
    filters: tuple[Condition, ...]
    order: str | None
    descending: bool
    limit: int | None


class Planner:
    def __init__(self, semantics):
        self.semantics = semantics
        self.fields = semantics["fields"]
        self.metrics = semantics["metrics"]
        self.field_names = _aliases(self.fields)
        self.metric_names = _aliases(self.metrics)
        self.comparison = re.compile(
            rf"({_choices(self.field_names)})\s*({_choices(_OPERATORS)})\s*"
            r"([a-z0-9][a-z0-9_.-]{0,39}|-?[0-9]+(?:\.[0-9]+)?)\s*(?:件)?", re.I)
        # A common Chinese order puts filters before the requested dimension.
        self.leading_filters = re.compile(
            rf"(?:在\s*)?(版次|版本)\s*([a-z][a-z0-9-]{{0,39}})\s*(?:下|中|里)\s*"
            rf"(.+?)\s*的\s*({_choices(self.field_names)})", re.I)

    def _dimensions(self, text):
        names = [_alias_key(alias) for alias in _SPLIT_FIELDS.split(text)]
        if not all(name in self.field_names for name in names):
            raise QueryRefused("UNKNOWN_METRIC", "明细列或分组维度未在语义字典定义。")
        return tuple(dict.fromkeys(self.field_names[name] for name in names))

    def _condition(self, text):
        match = self.comparison.fullmatch(text.strip())
        if match is None:
            raise QueryRefused("UNSUPPORTED_FILTER", "筛选条件须采用已定义字段、比较符和值。")
        alias, operator, value = match.groups()
        field = self.field_names[alias.casefold()]
        spec = self.fields[field]
        if spec["type"] == "number" and not re.fullmatch(r"-?\d{1,12}(?:\.\d{1,6})?", value):
            raise QueryRefused("UNSUPPORTED_FILTER", "数值字段须与有限长度的数字比较。")
        if spec.get("case") == "upper":
            value = value.upper()
        elif spec.get("case") == "lower":
            value = value.lower()
        return Condition(field, operator, value)

    def parse(self, question):
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise QueryRefused("INVALID_QUESTION", "请输入 1 至 2000 字符的问数问题。")
        text = _QUESTION_END.sub("", _LEADING.sub("", question.strip())).strip()
        if _SITE_STOCK_MAX.fullmatch(text):
            text = "按站点统计可用库存合计，前1条"
        top = _TOP.search(text)
        limit = int(top[1]) if top else None
        if top:
            text = _DESCENDING_TOP.sub("", text[:top.start()].strip())
        ordering = _ORDER.search(text)
        order_name = _alias_key(ordering[1]) if ordering else None
        descending = ordering[2] == "降序" if ordering else bool(top)
        text = text[:ordering.start()].strip() if ordering else text
        parts = _FILTER_MARK.split(text, maxsplit=1)
        core = parts[0].strip()
        filters = ""
        if len(parts) == 3:
            marker, filters = parts[1:]
            if marker == "只看":
                filters = filters.removesuffix("的").strip()
            if not filters:
                raise QueryRefused("UNSUPPORTED_FILTER", "请提供完整的筛选条件。")
        leading = self.leading_filters.fullmatch(core)
        if leading and not filters:
            revision, value, condition, core = leading.groups()
            filters = f"{revision}等于{value}且{condition}"

        group = ()
        if core.startswith("按"):
            match = re.fullmatch(r"按\s*(.+?)\s*(?:统计|计算|汇总|分组看)\s*(.+)", core)
            if not match:
                raise QueryRefused("UNKNOWN_METRIC", "请说明分组维度和已定义的统计指标。")
            group = self._dimensions(match[1])
            core = match[2].strip()
        elif match := _EACH_GROUP.fullmatch(core):
            group = self._dimensions(match[1])
            core = match[2].strip()
        term = _alias_key(core)
        metric = self.metric_names.get(term)
        if metric:
            default_group = self.metrics[metric].get("group_by_alias", {}).get(term, [])
            group = tuple(dict.fromkeys((*group, *default_group)))
        if group and not metric:
            raise QueryRefused("UNKNOWN_METRIC", "语义字典没有定义所请求的指标。")
        order = None
        if order_name:
            order = self.metric_names.get(order_name) or self.field_names.get(order_name)
            if not order or (order in self.metrics and order != metric):
                raise QueryRefused("UNKNOWN_METRIC", "排序须使用已查询的指标或已定义字段。")
        dimensions = self._dimensions(core) if not metric else ()
        conditions = tuple(self._condition(value) for value in _SPLIT_TESTS.split(filters)) if filters else ()
        return Plan(metric, group, dimensions, conditions, order, descending, limit)

    def _source(self, plan, required):
        tables = self.semantics["tables"]
        joins = self.semantics["joins"]
        candidates = ([self.metrics[plan.metric]["source"]] if plan.metric else
                      sorted(tables, key=lambda name: not required <= tables[name]["columns"].keys()))
        for primary in candidates:
            related = joins.get(primary, {})
            available = {column: primary for column in tables[primary]["columns"]}
            for table in related:
                for column in tables[table]["columns"]:
                    available.setdefault(column, table)
            if required <= available.keys():
                return primary, available
        raise QueryRefused("UNSUPPORTED_JOIN", "当前字段组合缺少保留记录粒度的关联。")

    def compile(self, plan):
        scalar_fields = set(plan.group + plan.fields) | {item.field for item in plan.filters}
        if plan.order in self.fields:
            scalar_fields.add(plan.order)
        logic = {key: parse_one(self.fields[key]["expression"], read="sqlite") for key in scalar_fields}
        required = {column.name for expr in logic.values() for column in expr.find_all(exp.Column)}
        primary, bindings = self._source(plan, required)
        aliases = {primary: "s"}
        statement = exp.select().from_(exp.to_table(primary).as_("s"))
        for table, keys in self.semantics["joins"].get(primary, {}).items():
            if not any(bindings[column] == table for column in required):
                continue
            alias = f"j{len(aliases)}"
            aliases[table] = alias
            equality = (exp.column(key, "s").eq(exp.column(key, alias)) for key in keys)
            statement.join(exp.to_table(table).as_(alias), on=exp.and_(*equality), copy=False)

        for expr in logic.values():
            for column in expr.find_all(exp.Column):
                column.set("table", exp.to_identifier(aliases[bindings[column.name]]))
        for key in (*plan.group, *plan.fields):
            statement.select(exp.alias_(logic[key].copy(), key), copy=False)
        for condition in plan.filters:
            field = self.fields[condition.field]
            value = (exp.Literal.number(condition.value) if field["type"] == "number"
                     else exp.Literal.string(condition.value))
            statement.where(_OPERATORS[condition.operator](this=logic[condition.field].copy(), expression=value),
                            copy=False)
        if plan.metric:
            spec = self.metrics[plan.metric]
            metric = self._primary_expression(spec["expression"])
            statement.select(exp.alias_(metric, plan.metric), copy=False)
            if spec.get("predicate"):
                statement.where(self._primary_expression(spec["predicate"]), copy=False)
            if plan.group:
                statement.group_by(*(logic[key].copy() for key in plan.group), copy=False)
        self._order(statement, plan, logic, primary)
        if plan.limit is not None:
            statement.limit(plan.limit, copy=False)
        definitions = {key: self.fields[key]["definition"] for key in sorted(scalar_fields)
                       if "definition" in self.fields[key]}
        if plan.metric:
            definitions[plan.metric] = self.metrics[plan.metric]["definition"]
        return statement.sql(dialect="sqlite"), definitions

    @staticmethod
    def _primary_expression(sql):
        expr = parse_one(sql, read="sqlite")
        for column in expr.find_all(exp.Column):
            column.set("table", exp.to_identifier("s"))
        return expr

    def _order(self, statement, plan, logic, primary):
        sort = plan.order or (plan.metric if plan.limit is not None else None)
        if plan.metric and sort and sort not in (*plan.group, plan.metric):
            raise QueryRefused("UNSUPPORTED_GROUP", "聚合结果只能按指标或分组维度排序。")
        if sort:
            value = logic[sort].copy() if sort in logic else exp.column(sort)
            statement.order_by(exp.Ordered(this=value, desc=plan.descending), copy=False)
        # Stable order across equal metric values and across partial result pages.
        ties = [logic[key].copy() for key in plan.group] if plan.metric else [
            exp.column(key, "s") for key in self.semantics["tables"][primary]["key"]
        ]
        if ties:
            statement.order_by(*ties, copy=False)
