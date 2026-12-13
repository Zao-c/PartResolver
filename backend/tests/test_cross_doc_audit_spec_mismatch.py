# -*- coding: utf-8 -*-
"""PR-ALG-01: SPEC_MISMATCH must fire on mutually exclusive part categories.

The defect this file locks down: a purchase line and the catalogue line it
cites can carry the SAME dimension tokens and most of the same characters, yet
name different articles ("O型圈 15X32X9 MM PA BLUE" vs "垫片 15X32X9 MM PA BLUE").
Word overlap alone accepts that, because Dice similarity crossed
description_min_similarity; only the part noun separates them.

Invariants held by these tests:
  * a conflict is reported only when BOTH sides resolve to exactly one category
    and the two differ;
  * synonyms of one category (O型圈 / O-RING / 密封圈) never report;
  * an ambiguous side (two categories) or a side with no category word falls
    back to the original similarity rule, so no new false positive appears;
  * differing dimensions still report — the old rule is untouched.

Every case is built so that the OLD rule really did accept the line: the
dimension tokens are identical and the description Dice similarity is at or
above the 0.55 cutoff. The tests assert that premise explicitly, so they cannot
silently degrade into "reported for the wrong reason".

Catalogue data lives in a tmp_path sqlite file built the same way as
test_p2_crossdoc_vision.audit_catalogue; no real corpus is touched.
"""
import io
import sqlite3

import pytest
from openpyxl import Workbook

from partresolver import cross_doc_audit as audit
from partresolver import sources


CATALOGUE_PART = "1515495-0100"
CURRENT_VERSION = "version-2"
# Shared tail tokens: they make the two descriptions look alike (Dice >= 0.55)
# while carrying no part-category meaning of their own.
TAIL = "15X32X9 MM PA BLUE"


def _desc(noun, tail=TAIL):
    return "%s %s" % (noun, tail)


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    """A one-part catalogue whose description each test chooses."""
    path = tmp_path / "catalogue.sqlite"

    def build(description):
        path.unlink(missing_ok=True)
        monkeypatch.setattr(sources.ActiveRegistry, "_override", {"entries": [{
            "source_id": "SYN:PR-ALG-01",
            "path": str(path),
            "permissions": {"read_local": "authorized"},
        }]})
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE source_document_version (
                    document_version_id, document_id, issue, lifecycle_state, superseded_by,
                    source_filename, page_count, source_bytes
                );
                INSERT INTO source_document_version VALUES
                    ('version-2', 'catalogue', 'B', 'active', NULL, 'catalogue.pdf', 1, 1000);
                CREATE TABLE bom_occurrence_v (
                    occurrence_id, part_number, part_number_raw, description, assembly_number,
                    bom_pos, quantity, unit, pdf_page, printed_page, document_version_id,
                    configuration_id
                );
                CREATE TABLE bom_evidence_v (
                    occurrence_id, document_version_id, evidence_id, pdf_sha256,
                    text_raw, evidence_kind, printed_page, row_ordinal
                );
            """)
            db.execute(
                "INSERT INTO bom_occurrence_v VALUES "
                "('line-1', ?, ?, ?, 'A100', '10', 2, 'pc', 1, '1', ?, 'base')",
                (CATALOGUE_PART, CATALOGUE_PART, description, CURRENT_VERSION))
            db.commit()
        finally:
            db.close()
        return path

    return build


def _audit(path, written_description, policy=None):
    """One purchase row citing CATALOGUE_PART, with the written description."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Part number", "Description", "Assembly", "Position", "Revision", "Qty"])
    sheet.append([CATALOGUE_PART, written_description, "A100", "10", "B", 2])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    result = audit.audit_workbook(buffer.getvalue(), db_path=path, policy=policy)
    return [issue for issue in result.issues if issue.code == audit.SPEC_MISMATCH]


def _spec_mismatch(path, written, policy=None):
    findings = _audit(path, written, policy)
    assert len(findings) == 1, [issue.code for issue in findings]
    return findings[0]


def _assert_old_rule_would_accept(written, catalogue_desc):
    """The premise of every case below: old rule saw same spec, high overlap."""
    assert audit.measure_tokens(written) == audit.measure_tokens(catalogue_desc)
    assert audit.token_similarity(written, catalogue_desc) >= 0.55


# ---------------------------------------------------------------- vocabulary
def test_category_table_covers_at_least_six_categories():
    assert len(audit.PART_CATEGORY_TERMS) >= 6
    for category, spec in audit.PART_CATEGORY_TERMS.items():
        assert spec["cjk"], category
        assert spec["latin"], category
        assert spec["note"], category


def test_same_category_different_spellings_are_one_category():
    # 同义写法必须归到同一类，否则「不误报」就无从谈起。
    assert audit.part_categories("O型圈 15X32X9") == {"oring"}
    assert audit.part_categories("O-RING 15X32X9") == {"oring"}
    assert audit.part_categories("密封圈 15X32X9") == {"oring"}
    assert audit.part_categories("O形圈 15X32X9") == {"oring"}


def test_full_width_and_half_width_fold_together():
    # _nfkc 折叠全角：Ｏ型圈 与 O型圈 是同一类别。
    assert audit.part_categories("Ｏ型圈 15X32X9") == audit.part_categories("O型圈 15X32X9")
    assert audit.part_categories("Ｏ型圈 15X32X9") == {"oring"}


def test_latin_terms_match_whole_tokens_only():
    # 'PIN' 不得在 'SPINDLE' 内部命中，否则词表会到处乱报。
    assert audit.part_categories("SPINDLE 15X32X9") == set()
    assert audit.part_categories("PIN 15X32X9") == set()


def test_unknown_description_has_no_category():
    assert audit.part_categories("FRAME") == set()
    assert audit.part_categories("") == set()
    assert audit.part_categories(None) == set()


# --------------------------------- 尺寸一致 + 类别互斥 → 必报 SPEC_MISMATCH
@pytest.mark.parametrize("written_noun, catalogue_noun, expected", [
    ("O型圈", "垫片", ("oring", "gasket")),
    ("密封圈", "平垫", ("oring", "washer")),
    ("螺栓", "螺母", ("fastener", "nut")),
    ("O-RING", "GASKET", ("oring", "gasket")),
    ("BOLT", "NUT", ("fastener", "nut")),
    ("BALL BEARING", "SPRING", ("bearing", "spring")),
    ("TUBE", "VALVE", ("hose", "valve")),
    ("法兰", "软管", ("fitting", "hose")),
])
def test_identical_measures_plus_exclusive_categories_is_a_mismatch(
        catalogue, written_noun, catalogue_noun, expected):
    written, catalogue_desc = _desc(written_noun), _desc(catalogue_noun)
    path = catalogue(catalogue_desc)
    _assert_old_rule_would_accept(written, catalogue_desc)

    issue = _spec_mismatch(path, written)
    assert issue.code == audit.SPEC_MISMATCH
    assert issue.detail["reason"] == "part_category_conflict"
    assert (issue.detail["written_category"], issue.detail["catalogue_category"]) == expected
    # 既有字段必须原样保留：报告、前端和 bench 都依赖它们。
    assert issue.detail["written_description"] == written
    assert issue.detail["catalogue_description"] == catalogue_desc
    assert issue.detail["token_similarity"] == pytest.approx(
        round(audit.token_similarity(written, catalogue_desc), 4))
    assert issue.detail["threshold"] == pytest.approx(0.55)
    assert "written_measures" in issue.detail
    assert "catalogue_measures" in issue.detail
    assert issue.pdf["page"] == 1
    assert issue.trace_status == audit.TRACE_COMPLETE


@pytest.mark.parametrize("written_noun", ["Ｏ型圈", "Ｏ－ＲＩＮＧ"])
def test_full_width_written_description_still_conflicts(catalogue, written_noun):
    # 全角输入经 _nfkc 折叠后必须仍能解析出类别。
    written, catalogue_desc = _desc(written_noun), _desc("垫片")
    path = catalogue(catalogue_desc)
    _assert_old_rule_would_accept(written, catalogue_desc)
    issue = _spec_mismatch(path, written)
    assert issue.detail["reason"] == "part_category_conflict"
    assert issue.detail["written_category"] == "oring"


# --------------------------------------- 尺寸一致 + 同类同义写法 → 不报
@pytest.mark.parametrize("written_noun, catalogue_noun", [
    ("O型圈", "O-RING"),
    ("O型圈", "密封圈"),
    ("密封圈", "O形圈"),
    ("Ｏ型圈", "O型圈"),          # 全角 vs 半角
    ("垫片", "GASKET"),
    ("螺栓", "SCREW"),
    ("螺栓", "螺钉"),
    ("TUBE", "HOSE"),
])
def test_synonymous_written_and_catalogue_descriptions_are_not_reported(
        catalogue, written_noun, catalogue_noun):
    written, catalogue_desc = _desc(written_noun), _desc(catalogue_noun)
    path = catalogue(catalogue_desc)
    _assert_old_rule_would_accept(written, catalogue_desc)
    assert audit._category_conflict(written, catalogue_desc) is None
    assert _audit(path, written) == []


# ----------------- 任一侧无类别词 / 多个类别 → 退回相似度判定，不新增误报
@pytest.mark.parametrize("written_noun, catalogue_noun", [
    ("FRAME", "垫片"),                  # 写入侧无类别词
    ("垫片", "FRAME"),                  # 目录侧无类别词
    ("FRAME", "BRACKET"),               # 两侧都无类别词
    ("SCREW WITH WASHER", "GASKET"),    # 写入侧多类别 = 不确定
    ("O型圈", "螺栓+垫片"),              # 目录侧多类别 = 不确定
])
def test_missing_or_ambiguous_category_falls_back_without_reporting(
        catalogue, written_noun, catalogue_noun):
    written, catalogue_desc = _desc(written_noun), _desc(catalogue_noun)
    path = catalogue(catalogue_desc)
    _assert_old_rule_would_accept(written, catalogue_desc)
    assert audit._category_conflict(written, catalogue_desc) is None
    # 退回旧判定后相似度够高，因此不报。
    assert _audit(path, written) == []


def test_ambiguous_category_reports_only_through_the_old_similarity_rule(catalogue):
    # 退回旧判定不等于放弃旧规则：相似度不够时仍按原逻辑报，且不带类别字段。
    written, catalogue_desc = _desc("O型圈"), "螺栓+垫片组件"
    path = catalogue(catalogue_desc)
    assert audit.part_categories(catalogue_desc) == {"fastener", "gasket"}
    assert audit.token_similarity(written, catalogue_desc) < 0.55
    issue = _spec_mismatch(path, written)
    assert issue.detail["reason"] == "token_overlap_below_threshold"
    assert "written_category" not in issue.detail
    assert "catalogue_category" not in issue.detail


# ------------------------------------------------- 尺寸不同 → 仍然报（回归）
@pytest.mark.parametrize("written, catalogue_desc", [
    (_desc("O型圈"), _desc("O型圈", "20X40X10 MM PA BLUE")),   # 同类别，尺寸不同
    (_desc("垫片"), _desc("垫片", "20X40X10 MM PA BLUE")),
    ("SCREW M5X10 A480", "SCREW M6X10 A480"),
])
def test_differing_measures_still_report(catalogue, written, catalogue_desc):
    path = catalogue(catalogue_desc)
    assert audit.measure_tokens(written) != audit.measure_tokens(catalogue_desc)
    assert audit._category_conflict(written, catalogue_desc) is None
    issue = _spec_mismatch(path, written)
    assert issue.detail["reason"] == "measurement_tokens_differ"


# --------------------------------------------------------------- policy 开关
def test_category_conflict_can_be_switched_off(catalogue):
    assert audit.DEFAULT_POLICY["category_conflict_is_mismatch"] is True
    off = audit.resolve_policy({"category_conflict_is_mismatch": False})
    assert off["category_conflict_is_mismatch"] is False
    path = catalogue(_desc("垫片"))
    written = _desc("O型圈")
    _assert_old_rule_would_accept(written, _desc("垫片"))
    assert _audit(path, written, policy=off) == []
    # 默认 policy 下同一行必须报：开关确实是唯一差别。
    assert _spec_mismatch(path, written).detail["reason"] == "part_category_conflict"


def test_category_conflict_policy_rejects_non_bool():
    with pytest.raises(ValueError):
        audit.resolve_policy({"category_conflict_is_mismatch": "yes"})


def test_unknown_policy_key_still_rejected():
    # 既有校验逻辑不能被破坏。
    with pytest.raises(ValueError):
        audit.resolve_policy({"category_conflict_is_mmismatch": True})
