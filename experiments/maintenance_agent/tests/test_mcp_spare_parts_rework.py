# -*- coding: utf-8 -*-
"""Stage 3 CENTRAL REWORK: one BOM row, and a demo that never overwrites a store.

The acceptance found two merge blockers. Each test below fails on the previous
commit and passes now:

  B1  a P01 request carrying F01 evidence was still drafted (the CLI re-decided
      the row from free text). The confirmation, the inventory check and the
      stored line must all be the SAME row of the SAME edition.
  B2  demo.py deleted whatever --store pointed at. An existing path is now
      refused and left byte-identical.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(APP))
W6_ROOT = os.path.join(PROJECT, 'experiments', 'w6_finalization')
for _p in (APP, W6_ROOT, PROJECT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp_spare_parts import core  # noqa: E402

P01_TEXT = '进料机构更换垫圈 495765-0000 位号 100'


def _p01():
    return core.search_spare_parts(description=P01_TEXT,
                                   document_version='issue-B')['candidates'][0]


def _f01():
    return core.search_spare_parts(part_number='2562330-0100',
                                   document_version='issue-B')['candidates'][0]


def _count(store, table):
    if not os.path.exists(store):
        return 0
    conn = sqlite3.connect(store)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return (conn.execute('SELECT COUNT(*) FROM %s' % table).fetchone()[0]
                if table in tables else 0)
    finally:
        conn.close()


class TestOneRowBinding:
    """B1: confirmation + inventory + stored line are the same BOM row."""

    def test_mixed_identity_is_refused(self, tmp_path):
        store = str(tmp_path / 'mixed.sqlite')
        p01, f01 = _p01(), _f01()
        out = core.draft_part_request(
            store, text=P01_TEXT, position=p01['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=p01['occurrence_id'],
            evidence_id=f01['evidence']['evidence_id'])
        assert out['ok'] is False
        assert out['code'] == 'citation_identity_mismatch'
        assert out['draft_created'] is False
        assert out['external_delivery'] is False
        assert _count(store, 'part_request') == 0

    def test_full_foreign_record_is_refused(self, tmp_path):
        store = str(tmp_path / 'swap.sqlite')
        f01 = _f01()
        out = core.draft_part_request(
            store, text=P01_TEXT, position=f01['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=f01['occurrence_id'],
            evidence_id=f01['evidence']['evidence_id'])
        assert out['ok'] is False
        assert out['draft_created'] is False
        assert out['external_delivery'] is False
        assert _count(store, 'part_request') == 0

    def test_row_position_drift_is_refused(self, tmp_path):
        store = str(tmp_path / 'drift.sqlite')
        p01, f01 = _p01(), _f01()
        out = core.draft_part_request(
            store, text=P01_TEXT, position=p01['bom_position'], quantity=1,
            document_version='issue-B',
            occurrence_id=f01['occurrence_id'],
            evidence_id=f01['evidence']['evidence_id'])
        assert out['ok'] is False
        assert out['code'] == 'citation_position_mismatch'
        assert _count(store, 'part_request') == 0

    def test_missing_evidence_writes_nothing(self, tmp_path):
        store = str(tmp_path / 'unbound.sqlite')
        out = core.draft_part_request(store, text=P01_TEXT, position='100',
                                      quantity=1, document_version='issue-B',
                                      occurrence_id=None, evidence_id=None)
        assert out['code'] == 'evidence_binding_required'
        assert _count(store, 'part_request') == 0

    def test_main_path_stores_the_cited_row(self, tmp_path):
        store = str(tmp_path / 'main.sqlite')
        p01 = _p01()
        out = core.draft_part_request(
            store, text=P01_TEXT, position=p01['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=p01['occurrence_id'],
            evidence_id=p01['evidence']['evidence_id'])
        assert out['ok'] is True, out
        line = core._stored_line(store, (out['result'].get('request') or {}).get('request_id'))
        # The stored line IS the citation -- not merely the same position.
        assert line['occurrence_id'] == p01['occurrence_id']
        assert line['evidence_id'] == p01['evidence']['evidence_id']
        assert line['part_number'] == p01['part_number']
        assert line['bom_position'] == p01['bom_position']
        assert float(line['bom_quantity']) == 4.0
        assert float(line['request_quantity']) == 1.0
        assert out['external_delivery'] is False

    def test_search_occurrence_matches_its_evidence(self):
        # Search and draft must share one identity, so the occurrence search
        # reports has to BE the row its evidence id names.
        for cand in core.search_spare_parts(description='垫圈',
                                            document_version='issue-B',
                                            limit=5)['candidates']:
            ev_id = (cand.get('evidence') or {}).get('evidence_id')
            if not ev_id:
                continue
            record = core._record_by_evidence(ev_id, core._version('issue-B'))
            assert record is not None
            assert cand['occurrence_id'] == record['occurrence_id']
            assert cand['part_number'] == record['part_number']


class TestDemoStoreGuard:
    """B2: an existing --store is refused and preserved byte-for-byte."""

    def test_existing_store_is_refused_and_preserved(self, tmp_path):
        demo = os.path.join(APP, 'mcp_spare_parts', 'demo.py')
        store = str(tmp_path / 'existing.sqlite')
        payload = b'MARKER-DO-NOT-DELETE' + os.urandom(48)
        with open(store, 'wb') as fh:
            fh.write(payload)
        before = hashlib.sha256(open(store, 'rb').read()).hexdigest()
        proc = subprocess.run(
            [sys.executable, '-B', demo, '--store', store],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=180)
        after = hashlib.sha256(open(store, 'rb').read()).hexdigest()
        assert proc.returncode == 3, proc.stderr[-400:]
        assert os.path.exists(store)
        assert before == after, 'the demo modified an existing store'
        assert 'already exists' in (proc.stderr or '')
        assert proc.stdout.strip() == '', 'refused run must not emit a report'

    def test_default_store_is_created_fresh(self, tmp_path):
        # No --store: the demo makes its own temporary store and must still run.
        demo = os.path.join(APP, 'mcp_spare_parts', 'demo.py')
        out_json = str(tmp_path / 'report.json')
        proc = subprocess.run(
            [sys.executable, '-B', demo, '--json', out_json],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=300)
        assert proc.returncode == 0, (proc.stderr or '')[-600:]
        report = json.load(open(out_json, encoding='utf-8'))
        assert report['checks']['passed'] is True
        # The demo now submits TWO independent requests (1 and 2 units), so the
        # store holds two drafts in two cases -- and still nothing delivered.
        assert report['isolation']['counts']['part_request'] == 2
        assert len(report['isolation']['cases']) == 2
        assert report['isolation']['counts']['outbox_event'] == 0
        assert report['isolation']['counts']['dispatch_receipt'] == 0