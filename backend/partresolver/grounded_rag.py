"""Grounded answers over the local equipment-selection corpus.

The PDF adapters recognize the structured fields printed by the procurement
documents. Claims come from those fields, and citations slice the unmodified
source string. Page/row numbers are one-based; highlight offsets are Unicode
code point indices with an exclusive end.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .sources import SourceNotAuthorized, require_path

DEFAULT_DOCUMENT_DIR = Path(__file__).resolve().parents[1] / "evaluation" / "fixtures" / "p3_equipment_selection"
SPEC = "tech_spec_v1.pdf"
CATALOG = "vendor_catalog_a.pdf"
SELECTION = "selection_sheet.xlsx"


@dataclass(frozen=True)
class Source:
    doc_name: str
    text: str
    page: int | None = None
    sheet: str | None = None
    row: int | None = None

    def cite(self, start: int, end: int) -> dict:
        if not 0 <= start < end <= len(self.text):
            raise ValueError("Invalid evidence span")
        location = {"page": self.page} if self.page else {"sheet": self.sheet, "row": self.row}
        return {
            "doc_name": self.doc_name,
            **location,
            "exact_quote": self.text[start:end],
            "highlight_spans": [{"start": start, "end": end}],
        }


@dataclass(frozen=True)
class Field:
    label: str
    title: str
    value_pattern: str
    question_pattern: str


FIELDS = (
    Field("Rated power", "额定功率", r"[0-9]+(?:\.[0-9]+)? kW", r"额定功率|功率|rated power|power rating"),
    Field("Ingress protection", "防护等级", r"IP[0-6][0-9]", r"防护等级|防护|ingress protection|ip\s*[0-9]{2}|ip rating"),
    Field("Power supply", "供电", r"[0-9]+ V / [0-9]+ Hz", r"供电|电压|频率|power supply|voltage|frequency"),
    Field("Ambient temperature", "环境温度", r"-?[0-9]+ to -?[0-9]+ deg C", r"环境温度|温度范围|温度|ambient temperature|temperature range|temperature"),
)
FIELD_NAMES = tuple(field.label for field in FIELDS)
MODEL_ID = r"[A-Z][A-Z0-9-]*"
QUESTION_MODEL = re.compile(
    r"(?:型号|机型|\bmodel)\s*([A-Z](?:[A-Z0-9-]*[0-9-][A-Z0-9-]*)?)(?![a-z0-9-])",
    re.IGNORECASE | re.ASCII,
)
COMPLIANCE = re.compile(r"不?(?:符合|达标|满足|合规|合格)|compli\w*|meet(?:s)?|pass(?:es)?|fail(?:s)?", re.ASCII)
LOOKUP = re.compile(r"第几页|哪一页|哪页|页码|哪里|何处|写在|which page|where", re.ASCII)
CANDIDATE_LIST = re.compile(r"哪个|哪款|哪些|哪台|哪一个|哪几个|清单|which|shortlist|(?:list of )?candidates", re.ASCII)
QUESTION_TERMS = re.compile(
    r"采购技术规格书|技术规格书|技术规格|规格书|供应商样本|供应商|样本|"
    r"申请清单|选型清单|选型|采购|技术|文档|资料|原文|引用|型号|机型|里|中|"
    r"能否|是否|有没有|没有|请问|请给出|请说明|帮我|帮忙|告诉我|查一下|看看|为什么|原因|"
    r"最低|门槛|至少|强制|要求|条款|标准|参数|指标|多少|什么|如何|怎么样|"
    r"所有|完全|全部|各项|分别|哪一项|哪几项|这一项|范围|都|"
    r"的|了|是|在|为|有|和|与|及|或|吗|呢|对|按|从|看|低于|达到|通过|问题|"
    r"\b(?:the|a|an|in|on|is|are|at|for|of|and|what|does|do|did|why|which|"
    r"not|all|minimum|required|mandatory|selection|technical|specification|spec|"
    r"vendor|catalog|criteria|criterion|requirement|requirements|standard|listed|model|fully|"
    r"according|to|provide|source|evidence|page|its|have|has|with|compare|please)\b",
    re.ASCII,
)


@dataclass(frozen=True)
class Fact:
    value: str
    source: Source
    start: int
    end: int

    def cite(self) -> dict:
        return self.source.cite(self.start, self.end)


def _pdf_pages(directory: Path, filename: str):
    import fitz

    path = directory / filename
    if directory == DEFAULT_DOCUMENT_DIR:
        require_path(path, "read_local", "grounded_rag")
    with fitz.open(stream=path.read_bytes(), filetype="pdf") as document:
        for page, content in enumerate(document, 1):
            yield Source(filename, content.get_text(), page=page)


def _facts(sources: list[Source], *, spec: bool) -> dict[str, Fact]:
    facts = {}
    for field in FIELDS:
        prefix = r"[0-9]+\.[0-9]+ " if spec else ""
        minimum = "minimum " if spec and field.label in FIELD_NAMES[:2] else ""
        pattern = re.compile(rf"^{prefix}{field.label}: {minimum}(?P<value>{field.value_pattern})\.$", re.MULTILINE)
        matches = [(source, match) for source in sources for match in pattern.finditer(source.text)]
        if len(matches) == 1:
            source, match = matches[0]
            # Include the printed model heading in catalog citations so the
            # parameter is explicitly attributable even when viewed alone.
            start = match.start() if spec else re.search(rf"^Model {MODEL_ID}$", source.text, re.MULTILINE).start()
            facts[field.label] = Fact(match["value"], source, start, match.end())
    return facts


def _catalog(directory: Path) -> dict[str, dict[str, Fact]]:
    pages_by_model = {}
    for page in _pdf_pages(directory, CATALOG):
        models = re.findall(rf"^Model ({MODEL_ID})$", page.text, re.MULTILINE)
        if len(models) == 1:
            pages_by_model.setdefault(models[0], []).append(page)
    return {model: _facts(pages, spec=False) for model, pages in pages_by_model.items()}


def _selection(directory: Path) -> dict[str, Fact]:
    from openpyxl import load_workbook

    result = {}
    duplicate_models = set()
    path = directory / SELECTION
    if directory == DEFAULT_DOCUMENT_DIR:
        require_path(path, "read_local", "grounded_rag")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook:
            model_column = None
            for row_number, row in enumerate(sheet.values, 1):
                if "Model" in row and "Request ID" in row:
                    model_column = row.index("Model")
                    continue
                if model_column is None:
                    continue
                cells = ["" if cell is None else str(cell) for cell in row]
                model = cells[model_column]
                if re.fullmatch(MODEL_ID, model):
                    if model in result:
                        duplicate_models.add(model)
                    start = sum(len(cell) + 1 for cell in cells[:model_column])
                    source = Source(SELECTION, "\t".join(cells), sheet=sheet.title, row=row_number)
                    result[model] = Fact(model, source, start, start + len(model))
    finally:
        workbook.close()
    return {} if duplicate_models else result


def _meets_requirement(field: str, actual: str, required: str) -> bool:
    if field == "Rated power":
        return Decimal(actual.split()[0]) >= Decimal(required.split()[0])
    if field == "Ingress protection":
        return all(a >= r for a, r in zip(actual[2:], required[2:]))
    if field == "Ambient temperature":
        a_min, a_max = map(int, re.findall(r"-?[0-9]+", actual))
        r_min, r_max = map(int, re.findall(r"-?[0-9]+", required))
        return a_min <= r_min <= r_max <= a_max
    return actual == required


def _refuse() -> dict:
    return {
        "status": "insufficient_evidence",
        "answer": "现有选型文档没有足够依据回答这个问题。",
        "citations": [],
    }


def _answer(text: str, facts: list[Fact]) -> dict:
    citations = [fact.cite() for fact in facts]
    unique_citations = [item for index, item in enumerate(citations) if item not in citations[:index]]
    return {"status": "answered", "answer": text, "citations": unique_citations}


def _assess(
    models: list[str],
    fields: tuple[str, ...],
    requirements: dict[str, Fact],
    catalog: dict[str, dict[str, Fact]],
    selection: dict[str, Fact],
) -> dict:
    results = {}
    for model in models:
        actual = catalog.get(model, {})
        if not all(field in requirements and field in actual for field in fields):
            return _refuse()
        results[model] = [field for field in fields if not _meets_requirement(
            field, actual[field].value, requirements[field].value
        )]

    references = [requirements[field] for field in fields]
    lines = []
    if selection:
        eligible = [f"型号 {model}" for model, failures in results.items() if not failures]
        scope = "全部四项" if fields == FIELD_NAMES else "所问"
        summary = "、".join(eligible) if eligible else "无"
        lines.append(f"清单中符合{scope}采购要求的型号为 {summary}。")
    labels = {field.label: field.title for field in FIELDS}
    for model, failures in results.items():
        if model in selection:
            references.append(selection[model])
        actual = catalog[model]
        # On a catalog page all field spans start at the model heading.
        # Keep the longest span needed for the checked fields on each page.
        by_page = {}
        for field in fields:
            fact = actual[field]
            prior = by_page.get(fact.source)
            if prior is None or prior.end < fact.end:
                by_page[fact.source] = fact
        references.extend(by_page.values())
        if failures:
            evidence = "；".join(
                f"{labels[field]}为 {actual[field].value}，采购要求为 {requirements[field].value}"
                for field in failures
            )
            lines.append(f"型号 {model} 不符合所核对的采购要求。{evidence}。")
        else:
            evidence = "、".join(f"{labels[field]} {actual[field].value}" for field in fields)
            qualification = "全部四项" if fields == FIELD_NAMES else "所问"
            lines.append(f"型号 {model} 符合{qualification}采购要求。样本参数为 {evidence}。")
    return _answer("\n".join(lines), references) if lines else _refuse()


def ask(question: str, *, document_dir: Path = DEFAULT_DOCUMENT_DIR) -> dict:
    """Answer a locally grounded question over the supported procurement fields."""
    query = unicodedata.normalize("NFKC", question).casefold()
    models = list(dict.fromkeys(match.upper() for match in QUESTION_MODEL.findall(query)))
    fields = tuple(field.label for field in FIELDS if re.search(field.question_pattern, query, re.ASCII))
    assessment = bool(COMPLIANCE.search(query))
    spec_lookup = bool(LOOKUP.search(query)) or "要求" in query or "minimum" in query
    shortlist = bool(CANDIDATE_LIST.search(query)) and not models
    remainder = QUESTION_MODEL.sub("", query)
    for field in FIELDS:
        remainder = re.sub(field.question_pattern, "", remainder, flags=re.ASCII)
    for pattern in (COMPLIANCE, LOOKUP, CANDIDATE_LIST, QUESTION_TERMS):
        remainder = pattern.sub("", remainder)
    if any(char.isalnum() for char in remainder):
        return _refuse()
    if not fields and not (assessment and (models or shortlist)):
        return _refuse()
    if shortlist and not assessment and not spec_lookup:
        return _refuse()

    try:
        document_dir = Path(document_dir).resolve()
        explicit_ip = set(re.findall(r"ip\s*([0-9]{2})", query, re.ASCII))
        if assessment and (models or shortlist):
            requirements = _facts(list(_pdf_pages(document_dir, SPEC)), spec=True)
            if explicit_ip and not _contains_ip(requirements, explicit_ip):
                return _refuse()
            selection = _selection(document_dir) if shortlist else {}
            return _assess(models or sorted(selection), fields or FIELD_NAMES,
                           requirements, _catalog(document_dir), selection)
        spec_question = not models or "规格" in query or "采购要求" in query or "specification" in query
        if len(models) > 1 or not fields:
            return _refuse()
        repository = (_facts(list(_pdf_pages(document_dir, SPEC)), spec=True) if spec_question
                      else _catalog(document_dir).get(models[0], {}))
        if not all(field in repository for field in fields):
            return _refuse()
        if explicit_ip and not _contains_ip(repository, explicit_ip):
            return _refuse()
        facts = [repository[field] for field in fields]
        return _answer("\n".join(
            f"{fact.source.doc_name} 第 {fact.source.page} 页原文：{fact.cite()['exact_quote']}"
            for fact in facts
        ), facts)
    except (FileNotFoundError, SourceNotAuthorized):
        return _refuse()


def _contains_ip(facts: dict[str, Fact], ip_codes: set[str]) -> bool:
    ingress = facts.get("Ingress protection")
    return ingress is not None and {ingress.value[2:]} == ip_codes
