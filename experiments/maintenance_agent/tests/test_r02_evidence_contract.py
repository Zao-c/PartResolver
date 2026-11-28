"""Regression probes for the shared evidence decision used by both search paths."""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from partresolver import bom, evidence, retrieve


OPTIONS = {"document_version": "issue-B", "configuration": "630451-0200"}
QUERIES = {
    "search": "495765-0000 Pos 100",
    "assembly_bom": "1349775-0101 的 BOM 清单 Pos 100",
}


def lookup(entry):
    return retrieve.search(QUERIES[entry], **OPTIONS)


def with_changed_record(entry, field, value):
    if entry == "search":
        real = bom.record_by_occurrence

        def change(*args, **kwargs):
            return dict(real(*args, **kwargs), **{field: value})

        with patch.object(bom, "record_by_occurrence", side_effect=change):
            return lookup(entry)

    real = evidence.full_bom

    def change(*args, **kwargs):
        original = real(*args, **kwargs)
        rows = [dict(row, **{field: value}) if row["bom_pos"] == "100" else row
                for row in original["lines"]]
        return dict(original, lines=rows)

    with patch.object(evidence, "full_bom", side_effect=change):
        return lookup(entry)


def assert_blocked(result, entry, status):
    assert result["status"] == status
    assert result["decision"] == "clarify"
    assert result["candidates"] == []
    gate = next(step for step in result["trace"] if step["step"] == "evidence_gate")
    assert gate["entry"] == entry
    assert gate["answerable"] is False


@pytest.mark.parametrize("entry", QUERIES)
@pytest.mark.parametrize("field,value,status", [
    ("occurrence_id", None, "evidence_missing"),
    ("document_version_id", None, "evidence_missing"),
    ("document_version_id", evidence.V2003, "evidence_version_conflict"),
])
def test_both_entries_require_occurrence_and_correct_version(entry, field, value, status):
    assert_blocked(with_changed_record(entry, field, value), entry, status)


@pytest.mark.parametrize("entry", QUERIES)
def test_both_entries_require_authoritative_version_sha(entry):
    with patch.object(evidence, "version_sha", return_value=None):
        assert_blocked(lookup(entry), entry, "evidence_unbound")


@pytest.mark.parametrize("entry", QUERIES)
def test_both_entries_accept_the_complete_bound_occurrence(entry):
    result = lookup(entry)
    assert result["decision"] == "answer"
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["occurrence_id"] == "OCCV:14a9a04489879fe06e0d"
    assert candidate["evidence_id"] == "EVV:062a85ca63e33785ed8c"
    assert candidate["quantity"] == 4
    assert candidate["evidence_completeness"]["complete"]
    assert candidate["version_binding"]["bound"]
