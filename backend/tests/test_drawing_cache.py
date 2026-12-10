"""Exercise comparison memoization through the verified drawing locator."""
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

import fitz
import pytest

from partresolver import evidence
from partresolver.drawing_cache import CacheStats, DrawingCache, SheetMatchKey


def test_lru_retains_recent_key_and_evicts_oldest():
    cache = DrawingCache(capacity=2)
    a = SheetMatchKey("a" * 64, 1, 2, (1, 2))
    b = replace(a, other_page=3)
    c = replace(a, other_page=4)
    cache.put(a, True)
    cache.put(b, False)
    assert cache.get(a) is True
    cache.put(c, True)
    assert cache.get(b) is None
    assert cache.get(c) is True
    assert cache.stats() == CacheStats(memory_hits=2, disk_hits=0, misses=1)


def test_sqlite_reopen_negative_results_and_key_isolation(tmp_path):
    path = tmp_path / "drawing.sqlite"
    key = SheetMatchKey("a" * 64, 1, 2, (1, 2, "engine-a"))
    DrawingCache(sqlite_path=path).put(key, False)

    reopened = DrawingCache(sqlite_path=path)
    assert reopened.get(key) is False
    assert reopened.get(key) is False
    for different in (
        replace(key, pdf_sha256="b" * 64),
        replace(key, first_page=3),
        replace(key, other_page=3),
        replace(key, first_page=2, other_page=1),
        replace(key, parameters=(2, 2, "engine-a")),
        replace(key, parameters=(1, 3, "engine-a")),
        replace(key, parameters=(1, 2, "engine-b")),
    ):
        assert reopened.get(different) is None
    assert reopened.stats() == CacheStats(memory_hits=1, disk_hits=1, misses=7)


def _pdf(change_second_page=False):
    with fitz.open() as doc:
        for index in range(2):
            page = doc.new_page()
            page.insert_text((30, 40), "Drawing file: 123456-1_1_AE.hpgl")
            if index and change_second_page:
                page.draw_line((30, 50), (50, 80))
        doc.new_page().insert_text((30, 40), "Part number")
        return doc.tobytes()


def test_locator_invalidates_replaced_pdf_and_verifies_before_cache(tmp_path, monkeypatch):
    pdf_path = tmp_path / "drawing.pdf"
    snapshots = [_pdf(), _pdf(change_second_page=True)]
    digests = [sha256(snapshot).hexdigest() for snapshot in snapshots]
    pdf_path.write_bytes(snapshots[0])
    meta = [{"assembly_number": "test", "drawing_reference": "123456-1_1_AE", "pdf_page": 3}]
    cache = DrawingCache()
    monkeypatch.setattr(evidence.sources, "require_path", lambda *args: None)
    monkeypatch.setattr(evidence, "bom_page_metadata", lambda *args: meta)
    monkeypatch.setattr(evidence, "version_sha", lambda *args: digests[0])
    monkeypatch.setattr(evidence, "drawing_match_cache", lambda: cache)

    with patch.object(evidence, "_sheet_matches", wraps=evidence._sheet_matches) as compare:
        first = evidence.locate_drawing_page("test", pdf_path=pdf_path)
        assert first["drawing_pdf_page"] == 1
        assert evidence.locate_drawing_page("test", pdf_path=pdf_path) == first
        assert compare.call_count == 1

        pdf_path.write_bytes(snapshots[1])
        refused = evidence.locate_drawing_page("test", pdf_path=pdf_path)
        assert not refused["found"]
        assert cache.stats() == CacheStats(memory_hits=1, disk_hits=0, misses=1)
        assert compare.call_count == 1

        monkeypatch.setattr(evidence, "version_sha", lambda *args: digests[1])
        changed = evidence.locate_drawing_page("test", pdf_path=pdf_path)
        assert changed["disambiguation"]["kind"] == "different_sheets"
        assert not changed["found"]
        assert evidence.locate_drawing_page("test", pdf_path=pdf_path) == changed
        assert compare.call_count == 2
        assert cache.stats() == CacheStats(memory_hits=2, disk_hits=0, misses=2)


def test_compare_failure_is_retried(tmp_path):
    snapshot = _pdf()
    digest = sha256(snapshot).hexdigest()
    cache = DrawingCache(sqlite_path=tmp_path / "drawing.sqlite")
    with fitz.open(stream=snapshot, filetype="pdf") as doc:
        with patch.object(evidence, "_sheet_matches", side_effect=[ValueError("bad page"), True]) as compare:
            with pytest.raises(ValueError, match="bad page"):
                evidence._verified_sheet_matches(doc, 1, 2, digest, cache)
            assert evidence._verified_sheet_matches(doc, 1, 2, digest, cache) is True
            assert evidence._verified_sheet_matches(doc, 1, 2, digest, cache) is True
            assert compare.call_count == 2
