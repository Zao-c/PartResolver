"""Review procurement workbooks against a read-only, scoped BOM catalogue."""
from __future__ import annotations

import io
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import audit_scope
from . import audit_workbook_input as workbook_input
from . import config as config
from .audit_evidence import EvidenceIndex as EvidenceIndex
from .audit_policy import (
    DEFAULT_POLICY as DEFAULT_POLICY,
    ISSUE_CODES as ISSUE_CODES,
    ISSUE_OUTDATED as ISSUE_OUTDATED,
    PART_NOT_FOUND as PART_NOT_FOUND,
    PART_TYPO as PART_TYPO,
    QTY_EXCEEDS_BOM as QTY_EXCEEDS_BOM,
    SPEC_MISMATCH as SPEC_MISMATCH,
    resolve_policy as resolve_policy,
)
from .audit_text import (
    PART_CATEGORY_TERMS as PART_CATEGORY_TERMS,
    _category_conflict,
    _nfkc,
    edit_distance as edit_distance,
    measure_tokens as measure_tokens,
    normalize_description as normalize_description,
    normalize_header as normalize_header,
    normalize_part as normalize_part,
    part_categories as part_categories,
    similarity as similarity,
    token_similarity as token_similarity,
)
from .audit_workbook_input import AuditInputError as AuditInputError


# ------------------------------------------------------------ column mapping
# One MAP table, normalised on both sides. Order inside a tuple does not matter;
# a header is matched by full normalised equality first, then by containment
# with the LONGEST alias winning ('申请数量' beats '数量').
COLUMN_ALIASES = {
    "part_number": (
        "料号", "物料编码", "物料号", "物料编号", "物料代码", "零件号", "零件编码",
        "图号", "编号", "物料", "part number", "part no", "partno", "p/n", "pn",
        "item code", "item number", "material number", "material no", "partnumber",
    ),
    "description": (
        "名称", "描述", "品名", "物料描述", "零件名称", "规格", "规格描述", "品名规格",
        "description", "desc", "name", "part description", "material description",
    ),
    "assembly": (
        "装配", "装配号", "装配体", "总成", "总成号", "所属装配", "assembly",
        "assembly number", "assy", "assy no", "parent part",
    ),
    "position": (
        "位号", "位置", "位置号", "序号", "项号", "项目号", "bom位号",
        "position", "pos", "item", "item no", "bom pos", "bom position", "ref",
    ),
    "issue": (
        "版次", "版本", "修订", "版次号", "图纸版次", "issue", "rev", "revision",
        "edition", "version",
    ),
    "quantity": (
        "数量", "申请数量", "需求数量", "用量", "装机量", "采购数量", "请购数量",
        "quantity", "qty", "requested qty", "requested quantity", "amount",
    ),
}

FIELD_ORDER = ("part_number", "description", "assembly", "position", "issue", "quantity")


def _alias_index():
    """normalised alias -> field, plus its length for containment scoring."""
    table = {}
    for name in FIELD_ORDER:
        for alias in COLUMN_ALIASES[name]:
            key = normalize_header(alias)
            if key and key not in table:
                table[key] = (name, len(key))
    return table


_ALIASES = None


def map_columns(headers):
    """Header cells -> {field: column index} for whatever this sheet provides.

    A sheet is not required to carry every field: a maintenance list may have no
    issue column, and then the issue rule simply never fires for that sheet.
    """
    global _ALIASES
    if _ALIASES is None:
        _ALIASES = _alias_index()
    mapping, taken = {}, set()
    candidates = []
    for index, header in enumerate(headers):
        key = normalize_header(header)
        if not key:
            continue
        hit = _ALIASES.get(key)
        if hit is not None:
            candidates.append((hit[1], index, hit[0], key))
    # Exact matches first, then longest alias, so '申请数量' wins over '数量'.
    for _length, index, name, _key in sorted(candidates, key=lambda item: -item[0]):
        if name in mapping or index in taken:
            continue
        mapping[name] = index
        taken.add(index)
    return mapping


def _cell(headers, mapping, field, values):
    index = mapping.get(field)
    if index is None or index >= len(values):
        return None
    value = values[index]
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return value


def _as_number(value):
    """Cell -> float or None. Accepts '12', '12.0', '12 个', '1,5'."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _nfkc(value).strip().replace(",", ".").replace(" ", "")
    if not text:
        return None
    digits = []
    for ch in text:
        if ch.isdigit() or ch == ".":
            digits.append(ch)
        elif digits:
            break
    if not digits:
        return None
    try:
        return float("".join(digits))
    except ValueError:
        return None


def _as_text(value):
    if value is None:
        return ""
    return _nfkc(value).strip()


def _json_safe(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


# ---------------------------------------------------------------- findings
# What the PDF side of a finding honestly is.
TRACE_COMPLETE = "complete"          # a real catalogue row a reviewer can open
TRACE_NO_COUNTERPART = "no_counterpart"   # nothing in the library corresponds
TRACE_PARTIAL = "partial"            # a row exists but a field is missing

TRACE_STATUSES = (TRACE_COMPLETE, TRACE_NO_COUNTERPART, TRACE_PARTIAL)

TRACE_REQUIRED = ("pdf_file", "page", "printed_page", "occurrence_id",
                  "assembly_number", "bom_pos")


def _trace_complete(trace):
    """A citation is complete only when both sides can be opened by a human."""
    if not trace:
        return False
    return all(trace.get(key) not in (None, "") for key in TRACE_REQUIRED)


def describe_trace(trace):
    """Classify a PDF side as complete / partial / explicitly absent.

    The "absent" branch is keyed on the structured basis the rule wrote, not on
    a missing page: a trace that deliberately says "nothing corresponds" is a
    different fact from a trace that leaked a half-filled citation.
    """
    if not trace:
        return TRACE_NO_COUNTERPART
    if trace.get("basis") == "absent_from_catalogue" or trace.get("is_evidence") is False:
        return TRACE_NO_COUNTERPART
    return TRACE_COMPLETE if _trace_complete(trace) else TRACE_PARTIAL


@dataclass
class Issue:
    """One claim that did not hold, with both sides of the citation.

    trace_status is not decoration: it is the difference between "here is the
    catalogue row" and "there is no such row". Collapsing the two is what makes
    a report look complete while citing unrelated pages.
    """

    code: str
    severity: str
    message: str
    excel: Dict[str, Any]
    pdf: Optional[Dict[str, Any]]
    detail: Dict[str, Any] = field(default_factory=dict)
    needs_human_review: bool = True
    trace_status: str = TRACE_COMPLETE
    trace_reason: Optional[str] = None

    def to_dict(self):
        return {
            "code": self.code,
            "severity": self.severity,
            "needs_human_review": True,
            "message": self.message,
            "excel": self.excel,
            "pdf": self.pdf,
            "detail": self.detail,
            "trace_status": self.trace_status,
            "trace_reason": self.trace_reason,
        }


@dataclass
class AuditReport:
    """The whole audit: counts, findings, and the policy that produced them."""

    workbook: Dict[str, Any]
    issues: List[Issue]
    rows_scanned: int
    rows_audited: int
    summary: Dict[str, Any]
    diagnostics: Dict[str, Any]
    policy: Dict[str, Any]
    elapsed_ms: float = 0.0
    coverage: Dict[str, Any] = field(default_factory=dict)
    scope: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        return {
            "workbook": self.workbook,
            "summary": dict(self.summary, elapsed_ms=round(self.elapsed_ms, 3)),
            "issues": [issue.to_dict() for issue in self.issues],
            "diagnostics": self.diagnostics,
            "coverage": self.coverage,
            "scope": self.scope,
            "policy": self.policy,
        }

    def to_review_queue(self):
        """Flatten the findings into a reviewer worklist. Nothing is approved.

        This is a projection only: it carries no approval, no work order and no
        write intent, so a caller cannot mistake it for a transaction.
        """
        queue = []
        for number, issue in enumerate(self.issues, start=1):
            excel = issue.excel or {}
            pdf = issue.pdf or {}
            queue.append({
                "item": number,
                "code": issue.code,
                "severity": issue.severity,
                "requires_human_review": True,
                "requires_approval": False,
                "sheet": excel.get("sheet"),
                "row": excel.get("row"),
                "part_number": (excel.get("raw_values") or {}).get("part_number"),
                "message": issue.message,
                "trace_status": issue.trace_status,
                "excel_ref": {"sheet": excel.get("sheet"), "row": excel.get("row")},
                "pdf_ref": ({key: pdf.get(key) for key in
                             ("pdf_file", "page", "printed_page", "occurrence_id",
                              "assembly_number", "bom_pos")}
                            if issue.trace_status == TRACE_COMPLETE else None),
                "search_result": (pdf or {}).get("nearest_candidate")
                if issue.trace_status == TRACE_NO_COUNTERPART else None,
                "suggested_action": ("review_against_catalogue"
                                     if issue.trace_status == TRACE_COMPLETE
                                     else "confirm_part_number_with_supplier"),
            })
        return queue


def _now_ms(started):
    return (time.perf_counter() - started) * 1000.0


# --------------------------------------------------------------- the audit
class _Auditor:
    """Per-report state. Holds the index and the policy; applies the rules."""

    def __init__(self, index, policy):
        self.index = index
        self.policy = policy
        self.diagnostics = {
            "rows_without_part_number": 0,
            "rows_skipped_no_digit": 0,
            "sheets_without_header": [],
            "unresolved_issue_values": [],
            "qty_not_numeric": [],
            "current_version": index.current["document_version_id"],
            "current_issue": index.current["issue"],
            "max_rows_hit": False,
            "oversized_field_rows": [],
            "version_count": len(index.versions),
            "historical_only_rows": [],
            "unmatched_bom_locations": [],
        }

    # -- citation --------------------------------------------------------
    def _trace(self, occurrence, version, basis):
        """The PDF side of the citation, or None when nothing can be cited."""
        if occurrence is None:
            return None
        evidence = self.index.evidence_of(occurrence)
        source = self.index.by_version.get(occurrence["document_version_id"]) or version or {}
        text = ""
        if evidence and evidence.get("text_raw"):
            text = evidence["text_raw"][:int(self.policy["trace_text_chars"])]
        printed = occurrence.get("printed_page")
        if printed is None and evidence:
            printed = evidence.get("printed_page")
        return {
            "pdf_file": source.get("source_filename") or source.get("document_id"),
            "page": occurrence.get("pdf_page"),
            "pdf_page": occurrence.get("pdf_page"),
            "printed_page": printed,
            "occurrence_id": occurrence.get("occurrence_id"),
            "bom_row_id": occurrence.get("occurrence_id"),
            "assembly_number": occurrence.get("assembly_number"),
            "bom_pos": occurrence.get("bom_pos"),
            "description": occurrence.get("description"),
            "quantity": occurrence.get("quantity"),
            "unit": occurrence.get("unit"),
            "configuration_id": occurrence.get("configuration_id"),
            "document_version_id": occurrence.get("document_version_id"),
            "document_id": source.get("document_id"),
            "issue": source.get("issue"),
            "evidence_id": (evidence or {}).get("evidence_id"),
            "pdf_sha256": (evidence or {}).get("pdf_sha256"),
            "text_excerpt": text,
            "basis": basis,
        }

    def _excel(self, row):
        return {
            "sheet": row["sheet"],
            "row": row["row"],
            "raw_values": row["values"],
        }

    def _finding(self, code, message, row, pdf, detail, reason=None, severity=None):
        """Build an Issue whose trace_status follows the trace it actually has.

        One place decides what "complete" means, so a rule cannot claim a
        citation it did not produce. severity may be escalated by a rule, but
        the default still comes from policy.
        """
        status = describe_trace(pdf)
        return Issue(
            code=code,
            severity=severity or self.policy["severity"][code],
            message=message,
            excel=self._excel(row),
            pdf=pdf,
            detail=detail,
            trace_status=status,
            trace_reason=reason if status != TRACE_COMPLETE else None,
        )

    # -- one rule per condition -----------------------------------------
    def _search_scope(self, row):
        """What was actually searched, so an absent result is auditable.

        An "absent from catalogue" verdict is only trustworthy if the reader can
        see the scope it was pronounced over.
        """
        current = self.index.current or {}
        return {
            "document_id": self.index.scope["document_id"],
            "configuration_id": self.index.scope["configuration_id"],
            "dictionary_size": len(self.index.part_pool),
            "versions_checked": [entry.get("issue") for entry in self.index.versions],
            "current_version_id": current.get("document_version_id"),
            "current_issue": current.get("issue"),
            "assembly_filter": row["values"].get("assembly"),
            "position_filter": row["values"].get("position"),
            "part_number_written": row["values"].get("part_number"),
            "normalized_part_number": self.index.part_key(row["values"].get("part_number")),
        }

    def _absent_trace(self, row, candidates, cutoff, reason):
        """The honest PDF side when the library genuinely has no such part.

        It carries NO page, NO occurrence id and NO assembly: those fields would
        read as evidence. The nearest candidate is reported as a SEARCH RESULT
        with explicitly_not_evidence=True so nothing downstream can mistake it
        for a catalogue citation.
        """
        listed = [{"part_number": number, "similarity": round(score, 4),
                   "page": None, "occurrence_id": None,
                   "explicitly_not_evidence": True}
                  for score, number in candidates[:int(self.policy["typo_top_k"])]]
        best = listed[0] if listed else None
        return {
            "basis": "absent_from_catalogue",
            "searched": self._search_scope(row),
            "is_evidence": False,
            "similarity_threshold": cutoff,
            "nearest_candidate": best,
            "search_result_count": len(listed),
            "search_results": listed,
            "note": "该料号在证据库中不存在，PDF 侧没有可引用的行；"
                    "下面是检索结果，不是证据",
        }

    def _same_assembly_occurrence(self, candidate_part, row):
        """The candidate's BOM row, only if it sits in the named assembly.

        Returns (occurrence, refused_reason). A cross-assembly hit is exactly the
        misleading evidence this rule must not emit, so it is refused and the
        caller falls back to an honest absent trace.
        """
        assembly = row["values"].get("assembly") if self.policy["typo_requires_same_assembly"] else None
        occurrence = self.index.pick_occurrence(
            candidate_part, assembly, row["values"].get("position"), self.index.scope["document_version_id"])
        if occurrence is None:
            return None, "candidate_has_no_bom_row"
        written_assembly = self.index.part_key(row["values"].get("assembly"))
        if not written_assembly:
            return occurrence, None
        if not self.policy.get("typo_requires_same_assembly"):
            return occurrence, None
        if self.index.part_key(occurrence.get("assembly_number")) != written_assembly:
            return None, "candidate_sits_in_another_assembly"
        return occurrence, None

    def _check_part_identity(self, row, part_key):
        """Part exists? Otherwise typo vs unknown, decided by similarity.

        The two outcomes carry DIFFERENT kinds of PDF side:
          * PART_TYPO     -> the candidate is the part the author probably meant,
                             so its catalogue row is real evidence (if it lives
                             in the same assembly).
          * PART_NOT_FOUND-> nothing corresponds, so the PDF side is a search
                             verdict, never a page.
        """
        occurrences = self.index.by_part.get(part_key) or []
        if occurrences:
            return None
        candidates = self.index.nearest_parts(
            part_key, self.policy["typo_top_k"], cutoff=0.0)
        cutoff = float(self.policy["typo_min_similarity"])
        close = [item for item in candidates if item[0] >= cutoff]
        written = row["values"].get("part_number")
        if close:
            listed = [{"part_number": number, "similarity": round(score, 4),
                       "page": None, "occurrence_id": None,
                       "explicitly_not_evidence": True}
                      for score, number in close]
            occurrence, refused = self._same_assembly_occurrence(close[0][1], row)
            if occurrence is not None:
                return self._finding(
                    PART_TYPO,
                    "料号 %r 不在库中，最相近 %r（相似度 %.3f，同装配），疑似拼写错误"
                    % (written, close[0][1], close[0][0]),
                    row, self._trace(occurrence, None, "typo_candidate"),
                    {"written_part_number": written,
                     "normalized_part_number": part_key,
                     "candidates": listed,
                     "similarity_threshold": cutoff,
                     "nearest_part_number": close[0][1],
                     "citation_basis": "typo_candidate_same_assembly"})
            return self._finding(
                PART_TYPO,
                "料号 %r 疑似 %r 的拼写错误（相似度 %.3f），但无法在同一装配中定位候选，"
                "因此不给 PDF 页码" % (written, close[0][1], close[0][0]),
                row, self._absent_trace(row, close, cutoff, refused),
                {"written_part_number": written,
                 "normalized_part_number": part_key,
                 "candidates": listed,
                 "similarity_threshold": cutoff,
                 "nearest_part_number": close[0][1],
                 "citation_basis": "typo_candidate_no_same_assembly_row"},
                reason=refused or "candidate_has_no_usable_row")
        return self._finding(
            PART_NOT_FOUND,
            "料号 %r 在证据库中不存在（最相近候选相似度 %.3f，低于阈值 %.3f），PDF 侧无对照"
            % (written, candidates[0][0] if candidates else 0.0, cutoff),
            row, self._absent_trace(row, candidates, cutoff, "no_candidate_above_threshold"),
            {"written_part_number": written,
             "normalized_part_number": part_key,
             "candidates": [{"part_number": number, "similarity": round(score, 4)}
                            for score, number in candidates],
             "similarity_threshold": cutoff,
             "nearest_part_number": candidates[0][1] if candidates else None},
            reason="absent_from_catalogue")

    def _check_issue(self, row, part_key, *, check_lifecycle=True):
        """Declared issue vs the lifecycle of the catalogue that holds the part."""
        declared = row["values"].get("issue")
        if not _as_text(declared):
            return None
        current = self.index.current or {}
        version = self.index.version_of_issue(declared)
        if version is None:
            label = str(declared)
            if label not in self.diagnostics["unresolved_issue_values"]:
                self.diagnostics["unresolved_issue_values"].append(label)
            return self._finding(
                ISSUE_OUTDATED,
                "无法将填写的版次 %r 匹配到证据库中已登记的版次或版本 ID，请核对原始单据" % declared,
                row, None,
                detail={"declared_issue": declared,
                        "current_version_id": current.get("document_version_id"),
                        "current_issue": current.get("issue"),
                        "reason": "unresolved_declared_issue"},
                reason="unresolved_declared_issue")
        if not check_lifecycle:
            return None
        if self.index.is_current(version):
            return None
        if version.get("document_version_id") == current.get("document_version_id"):
            return None
        # The part may also have been retired from the current issue.
        current_rows = self.index.occurrences(part_key, current["document_version_id"]) if current else []
        old_rows = self.index.occurrences(part_key, version["document_version_id"])
        assembly, position = row["values"].get("assembly"), row["values"].get("position")
        old_matches = self.index.matching_occurrences(part_key, assembly, position, version["document_version_id"])
        new_matches = self.index.matching_occurrences(part_key, assembly, position, current["document_version_id"])
        changed = {}
        # A field change requires one unambiguous occurrence at the same physical location.
        if len(old_matches) == len(new_matches) == 1:
            old_row, new_row = old_matches[0], new_matches[0]
            old_location = tuple(normalize_part(old_row.get(key)) for key in ("assembly_number", "bom_pos"))
            new_location = tuple(normalize_part(new_row.get(key)) for key in ("assembly_number", "bom_pos"))
            if all(old_location) and old_location == new_location:
                if old_row.get("quantity") != new_row.get("quantity"):
                    changed["quantity"] = [old_row.get("quantity"), new_row.get("quantity")]
                if normalize_description(old_row.get("description")) != normalize_description(new_row.get("description")):
                    changed["description"] = [old_row.get("description"), new_row.get("description")]
        reason = "part_retired_from_current_issue" if (old_rows and not current_rows) else (
            "part_changed_in_current_issue" if changed else "issue_superseded")
        # Escalation is a policy decision, not a branch: a part that actually
        # moved between issues is riskier than a bare issue rollover.
        severity = self.policy["severity"][ISSUE_OUTDATED]
        if self.policy.get("issue_outdated_escalates_on_change") and (changed or (old_rows and not current_rows)):
            severity = self.policy.get("issue_outdated_escalated_severity") or severity
        cited = self.index.pick_occurrence(part_key, assembly, position, current["document_version_id"])
        issue = self._finding(
            ISSUE_OUTDATED,
            "引用版次 %r 已失效（lifecycle_state=%r, superseded_by=%r），当前有效版次为 %r"
                    % (declared, version.get("lifecycle_state"), version.get("superseded_by"),
                       current.get("issue")),
            row, self._trace(cited, current or version, "current_issue_row"),
            detail={"declared_issue": declared,
                    "declared_version_id": version.get("document_version_id"),
                    "declared_lifecycle_state": version.get("lifecycle_state"),
                    "superseded_by": version.get("superseded_by"),
                    "current_version_id": current.get("document_version_id"),
                    "current_issue": current.get("issue"),
                    "reason": reason,
                    "changed_fields": changed},
            severity=severity)
        return issue

    def _check_quantity(self, row, part_key):
        requested = row["values"].get("quantity")
        if requested is None:
            return None
        amount = _as_number(requested)
        if amount is None or not math.isfinite(amount) or amount < 0:
            self.diagnostics["qty_not_numeric"].append(
                {"sheet": row["sheet"], "row": row["row"], "value": str(requested)})
            return None
        cited = self.index.pick_occurrence(
            part_key, row["values"].get("assembly"), row["values"].get("position"),
            (self.index.current or {}).get("document_version_id"))
        if cited is None:
            return None
        standard = cited.get("quantity")
        try:
            standard = float(standard) if standard is not None else None
        except (TypeError, ValueError):
            standard = None
        if not standard:
            return None
        limit = standard * float(self.policy["qty_tolerance_factor"]) + float(self.policy["qty_absolute_slack"])
        if amount <= limit:
            return None
        return self._finding(
            QTY_EXCEEDS_BOM,
            "申请数量 %s 超过 BOM 标准装机用量 %s（容差系数 %s）"
                    % (_format_number(amount), _format_number(standard),
                       self.policy["qty_tolerance_factor"]),
            row, self._trace(cited, self.index.current, "bom_quantity_row"),
            {"requested_quantity": amount,
                    "bom_quantity": standard,
                    "unit": cited.get("unit"),
                    "tolerance_factor": self.policy["qty_tolerance_factor"],
             "ratio": round(amount / standard, 4),
             "assembly_number": cited.get("assembly_number"),
             "bom_pos": cited.get("bom_pos")})

    def _check_description(self, row, part_key):
        written = row["values"].get("description")
        if not written:
            return None
        cited = self.index.pick_occurrence(
            part_key, row["values"].get("assembly"), row["values"].get("position"),
            (self.index.current or {}).get("document_version_id"))
        if cited is None or not cited.get("description"):
            return None
        score = token_similarity(written, cited["description"])
        written_measures = measure_tokens(written)
        catalogue_measures = measure_tokens(cited["description"])
        measures_differ = bool(written_measures) and bool(catalogue_measures)             and written_measures != catalogue_measures
        cutoff = float(self.policy["description_min_similarity"])
        # Noun-level check: identical dimensions and near-identical wording are
        # not enough when the two sides name mutually exclusive part categories.
        # Only an unambiguous pair fires; otherwise this stays None and the
        # original similarity decision below is untouched.
        categories = _category_conflict(written, cited["description"])
        category_conflict = categories if self.policy["category_conflict_is_mismatch"] else None
        if score >= cutoff and not measures_differ and category_conflict is None:
            return None
        if measures_differ:
            reason = "measurement_tokens_differ"
        elif category_conflict is not None:
            reason = "part_category_conflict"
        else:
            reason = "token_overlap_below_threshold"
        detail = {"written_description": written,
                  "catalogue_description": cited["description"],
                  "token_similarity": round(score, 4),
                  "threshold": cutoff,
                  "reason": reason,
                  "written_measures": sorted(written_measures),
                  "catalogue_measures": sorted(catalogue_measures),
                  "bom_pos": cited.get("bom_pos"),
                  "assembly_number": cited.get("assembly_number")}
        if category_conflict is not None:
            detail["written_category"] = category_conflict[0]
            detail["catalogue_category"] = category_conflict[1]
        return self._finding(
            SPEC_MISMATCH,
            "描述 %r 与目录描述 %r 不一致（相似度 %.3f）"
                    % (written, cited["description"], score),
            row, self._trace(cited, self.index.current, "catalogue_description_row"),
            detail)

    # -- a whole row -----------------------------------------------------
    def audit_row(self, row):
        found = []
        raw_part = row["values"].get("part_number")
        if raw_part is None:
            self.diagnostics["rows_without_part_number"] += 1
            return found
        part_key = self.index.part_key(raw_part)
        if not part_key:
            self.diagnostics["rows_without_part_number"] += 1
            return found
        if self.policy.get("require_digit_in_part_number") and not any(ch.isdigit() for ch in part_key):
            self.diagnostics["rows_skipped_no_digit"] += 1
            return found
        if (self.index.occurrences(part_key) and not self.index.occurrences(
                part_key, self.index.scope["document_version_id"])):
            self.diagnostics["historical_only_rows"].append({"sheet": row["sheet"], "row": row["row"]})
        identity = self._check_part_identity(row, part_key)
        if identity is not None:
            found.append(identity)
        issue = self._check_issue(row, part_key, check_lifecycle=identity is None)
        if issue is not None:
            found.append(issue)
        if identity is not None:
            return found
        values = row["values"]
        current_version = self.index.scope["document_version_id"]
        if (self.index.occurrences(part_key, current_version)
                and self.index.pick_occurrence(part_key, values.get("assembly"), values.get("position"),
                                               current_version) is None):
            self.diagnostics["unmatched_bom_locations"].append({
                "sheet": row["sheet"], "row": row["row"],
                "assembly": values.get("assembly"), "position": values.get("position"),
            })
        for rule in (self._check_description, self._check_quantity):
            issue = rule(row, part_key)
            if issue is not None:
                found.append(issue)
        return found


def _format_number(value):
    if value is None:
        return "?"
    if float(value) == int(float(value)):
        return str(int(float(value)))
    return ("%.3f" % float(value)).rstrip("0").rstrip(".")


# ------------------------------------------------------------ workbook read
def _open_workbook(source, policy):
    """Preflight OOXML before invoking the workbook parser."""
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from zipfile import BadZipFile

    stats = workbook_input.inspect_workbook(source, policy["max_upload_bytes"])
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    elif not hasattr(source, "read"):
        source = str(source)
    try:
        workbook = load_workbook(filename=source, read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError, TypeError) as exc:
        raise AuditInputError("workbook_format", "工作簿无法解析，请重新保存为标准 Excel 文件") from exc
    if len(workbook.worksheets) != stats["sheets"]:
        workbook.close()
        raise AuditInputError("workbook_format", "工作表结构与 OOXML 目录不一致")
    return workbook, stats


def read_rows(workbook, policy):
    """Return a lazy row iterator and descriptors populated as sheets are read.

    A single pass discovers headers and emits records. The consumer owns the
    row budget; blank physical rows and cells are independently archive-bounded.
    """
    sheets = []

    def records():
        for sheet in workbook.worksheets:
            # The archive preflight checks actual coordinates; a stale dimension
            # metadata field must not silently hide real rows.
            sheet.reset_dimensions()
            mapping = {}
            columns = {}
            header_row = None
            for offset, values in enumerate(sheet.iter_rows(
                    max_col=workbook_input.MAX_COLUMNS, values_only=True), start=1):
                if header_row is None:
                    if offset > policy["header_scan_rows"]:
                        break
                    candidate = map_columns(values)
                    if "part_number" in candidate and len(candidate) >= 2:
                        mapping, header_row = candidate, offset
                        columns = {name: _as_text(values[index]) for name, index in mapping.items()}
                        sheets.append({"sheet": sheet.title, "header_row": header_row, "columns": columns})
                    continue
                if not any(value not in (None, "") for value in values):
                    continue
                record = {name: _json_safe(values[mapping[name]]) for name in FIELD_ORDER if name in mapping}
                yield {"sheet": sheet.title, "row": offset, "values": record, "headers": columns}
            if header_row is None:
                sheets.append({"sheet": sheet.title, "header_row": None, "columns": {}})

    return records(), sheets


def audit_workbook(source, db_path=None, policy=None, index=None, *, scope=None):
    """Audit one workbook against the frozen BOM library.

    source : a path, the raw .xlsx bytes, or a binary stream.
    db_path: evidence database; defaults to config.W3_VERSIONS_DB.
    policy : mapping merged over DEFAULT_POLICY (thresholds, severities).
    index  : a prebuilt EvidenceIndex, so a batch of workbooks loads the
             library once instead of per file.
    scope  : document_id, document_version_id, configuration_id; automatic
             resolution is permitted only when exactly one valid scope remains.
    """
    started = time.perf_counter()
    resolved = resolve_policy(policy)
    workbook, input_stats = _open_workbook(source, resolved)
    owns_index = index is None
    issues = []
    rows_scanned = 0
    sheets = []
    try:
        if index is None:
            index = EvidenceIndex(db_path, resolved, scope=scope)
        else:
            requested = audit_scope.validate_scope(scope)
            if any(index.scope[key] != value for key, value in requested.items()):
                raise AuditInputError("scope_mismatch", "预加载证据索引与请求范围不一致")
            if db_path is not None and Path(db_path).resolve() != index.db_path.resolve():
                raise AuditInputError("scope_mismatch", "预加载证据索引与请求证据库不一致")
            if any(index.policy[key] != resolved[key] for key in
                   ("current_lifecycle_states", "strip_raw_prefixes")):
                raise AuditInputError("scope_mismatch", "索引策略已变化，请重建证据索引")
            index.policy = resolved
        auditor = _Auditor(index, resolved)
        auditor.diagnostics["formulas_without_cache"] = input_stats["formulas_without_cache"]
        data_rows, sheets = read_rows(workbook, resolved)
        try:
            for row in data_rows:
                if rows_scanned >= resolved["max_rows"]:
                    auditor.diagnostics["max_rows_hit"] = True
                    break
                rows_scanned += 1
                values = row["values"]
                if any(len(str(v)) > workbook_input.MAX_FIELD_CHARS for v in values.values()
                       if v is not None) or len(normalize_part(values.get("part_number"))) > workbook_input.MAX_PART_CHARS:
                    auditor.diagnostics["oversized_field_rows"].append(
                        {"sheet": row["sheet"], "row": row["row"]})
                    continue
                issues.extend(auditor.audit_row(row))
        finally:
            data_rows.close()
    finally:
        workbook.close()
        if owns_index and index is not None:
            index.close()
    for entry in sheets:
        if entry["header_row"] is None:
            auditor.diagnostics["sheets_without_header"].append(entry["sheet"])
    rows_audited = (rows_scanned - auditor.diagnostics["rows_without_part_number"]
                    - auditor.diagnostics["rows_skipped_no_digit"]
                    - len(auditor.diagnostics["oversized_field_rows"]))
    reasons = []
    if auditor.diagnostics["max_rows_hit"]:
        reasons.append("row_limit_reached")
    if auditor.diagnostics["sheets_without_header"]:
        reasons.append("unmapped_sheets")
    if rows_scanned != rows_audited:
        reasons.append("skipped_rows")
    if auditor.diagnostics["qty_not_numeric"]:
        reasons.append("invalid_quantity")
    if input_stats["formulas_without_cache"]:
        reasons.append("uncached_formulas")
    if auditor.diagnostics["historical_only_rows"]:
        reasons.append("historical_only_parts")
    if auditor.diagnostics["unmatched_bom_locations"]:
        reasons.append("unmatched_bom_locations")
    if rows_audited == 0:
        reasons.append("no_auditable_rows")
    status = "INVALID" if rows_audited == 0 else ("PARTIAL" if reasons else "COMPLETE")
    coverage = {
        "status": status, "reasons": reasons,
        "review_ready": status == "COMPLETE",
        "rows_scanned": rows_scanned, "rows_audited": rows_audited,
        "skipped_rows": rows_scanned - rows_audited,
        "row_limit": resolved["max_rows"],
        "sheets_examined": len(sheets), "sheets_total": input_stats["sheets"],
    }
    by_code = {code: 0 for code in ISSUE_CODES}
    by_severity = {}
    for issue in issues:
        by_code[issue.code] = by_code.get(issue.code, 0) + 1
        by_severity[issue.severity] = by_severity.get(issue.severity, 0) + 1
    # Three DIFFERENT facts, counted separately. Rolling them into one
    # "complete rate" is what let an unrelated page look like a citation.
    trace_complete = sum(1 for issue in issues if issue.trace_status == TRACE_COMPLETE)
    trace_absent = sum(1 for issue in issues if issue.trace_status == TRACE_NO_COUNTERPART)
    trace_partial = sum(1 for issue in issues if issue.trace_status == TRACE_PARTIAL)
    citable = trace_complete + trace_partial
    summary = {
        "total_rows": rows_scanned,
        "audited_rows": rows_audited,
        "issue_count": len(issues),
        "by_code": by_code,
        "by_severity": by_severity,
        "by_trace_status": {
            TRACE_COMPLETE: trace_complete,
            TRACE_PARTIAL: trace_partial,
            TRACE_NO_COUNTERPART: trace_absent,
        },
        "needs_human_review": len(issues),
        "trace_complete": trace_complete,
        "trace_absent": trace_absent,
        "trace_partial": trace_partial,
        # "complete" is measured over the findings that CLAIM a citation, and
        # the absent ones are reported next to it instead of inside it.
        "trace_citable": citable,
        "trace_complete_rate": round(trace_complete / float(citable), 4) if citable else 1.0,
    }
    report = AuditReport(
        workbook={"name": _workbook_name(source), "sheets": sheets},
        issues=issues,
        rows_scanned=rows_scanned,
        rows_audited=rows_audited,
        summary=summary,
        diagnostics=auditor.diagnostics,
        policy=dict(resolved, severity=dict(resolved["severity"])),
        coverage=coverage,
        scope=index.scope_metadata(),
    )
    report.elapsed_ms = _now_ms(started)
    return report


def _workbook_name(source):
    if hasattr(source, "name"):
        return str(getattr(source, "name"))
    if isinstance(source, (bytes, bytearray)):
        return "<uploaded bytes>"
    return Path(source).name
