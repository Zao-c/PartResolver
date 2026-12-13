# -*- coding: utf-8 -*-
"""Stage 3: local MCP spare-part workflow (PR-MCP-SPARE-PARTS).

Covers the business promises, not the plumbing:
  * search is scoped to one edition and returns evidence identity
  * the BOM row the caller cites is the row the draft stores
  * inventory is synthetic and an insufficient verdict blocks the draft
  * an unbound confirmation (no occurrence/evidence id) writes nothing
"""
from __future__ import annotations

import json
import os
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


@pytest.fixture(scope='module')
def search():
    return core.search_spare_parts(description=P01_TEXT, document_version='issue-B',
                                   limit=3)


class TestSearch:
    def test_single_answer_with_evidence(self, search):
        assert search['decision'] == 'answer'
        assert search['candidate_count'] == 1
        cand = search['candidates'][0]
        assert cand['part_number'] == '495765-0000'
        assert cand['bom_position'] == '100'
        assert cand['evidence']['pdf_page'] == 481
        assert cand['evidence']['evidence_id'].startswith('EVV:')

    def test_occurrence_id_is_attached(self, search):
        # A draft must cite the row; without an occurrence id it cannot.
        assert search['candidates'][0]['occurrence_id'].startswith('OCCV:')

    def test_ambiguous_query_asks_instead_of_guessing(self):
        amb = core.search_spare_parts(description='垫圈', document_version='issue-B',
                                      limit=5)
        assert amb['decision'] == 'clarify'
        assert amb['needs_clarification'] is True
        assert amb['clarification']

    def test_unknown_version_is_refused_not_defaulted(self):
        from w6jsonrpc.core import RpcError
        with pytest.raises(RpcError):
            core.search_spare_parts(description='垫圈', document_version='issue-Q')


class TestBomEvidence:
    def test_cited_row_matches_search(self, search):
        cand = search['candidates'][0]
        bom = core.get_bom_evidence(cand['assembly_number'], 'issue-B',
                                    part_number=cand['part_number'])
        line = bom['lines'][0]
        assert line['bom_position'] == cand['bom_position']
        assert line['quantity'] == 4
        assert line['evidence_id'] == cand['evidence']['evidence_id']

    def test_complete_bom_is_not_truncated(self):
        bom = core.get_bom_evidence('1349775-0101', 'issue-B')
        assert bom['found'] is True
        assert bom['truncated'] is False
        assert len(bom['lines']) == bom['row_count_total']


class TestSyntheticInventory:
    def test_always_marked_synthetic(self):
        v = core.check_mock_inventory('495765-0000', 1)
        assert v['synthetic'] is True
        assert v['source'] == 'fixtures/mock_inventory.json'
        assert v['status'] == 'available'
        assert v['on_hand'] == 12

    def test_zero_stock_is_insufficient(self):
        v = core.check_mock_inventory('90430-0335', 1)
        assert v['status'] == 'insufficient'
        assert v['satisfies_request'] is False

    def test_unknown_part_is_unknown_not_zero(self):
        v = core.check_mock_inventory('000000-0000', 1)
        assert v['status'] == 'unknown_part'


class TestDraftGuards:
    def test_missing_evidence_writes_nothing(self, tmp_path):
        store = str(tmp_path / 'guard.sqlite')
        out = core.draft_part_request(store, text=P01_TEXT, position='100',
                                      quantity=1, document_version='issue-B',
                                      occurrence_id=None, evidence_id=None)
        assert out['ok'] is False
        assert out['code'] == 'evidence_binding_required'
        assert out['draft_created'] is False
        assert not os.path.exists(store), 'a refused draft must not create the store'

    def test_insufficient_stock_writes_nothing(self, tmp_path):
        store = str(tmp_path / 'stock.sqlite')
        out = core.draft_part_request(
            store, text='O 型圈 90430-0335 位号 Z105', position='Z105', quantity=1,
            document_version='issue-B',
            occurrence_id='OCCV:2443afafcba4030b12af',
            evidence_id='EVV:9db68133d5b7fba1d68a')
        assert out['ok'] is False
        assert out['code'] == 'mock_inventory_insufficient'
        assert out['inventory']['synthetic'] is True
        assert out['draft_created'] is False

    def test_main_path_stops_at_pending_review(self, tmp_path):
        store = str(tmp_path / 'main.sqlite')
        cand = core.search_spare_parts(description=P01_TEXT,
                                       document_version='issue-B')['candidates'][0]
        out = core.draft_part_request(
            store, text=P01_TEXT, position=cand['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=cand['occurrence_id'],
            evidence_id=cand['evidence']['evidence_id'])
        assert out['ok'] is True
        assert out['external_delivery'] is False
        result = out['result']
        assert result['status'] == 'REQUEST_DRAFTED'
        readback = result['readback']
        assert readback['request']['status'] == 'DRAFT'
        line = readback['lines'][0]
        # The stored row IS the cited row, not just the same position.
        assert line['occurrence_id'] == cand['occurrence_id']
        assert line['evidence_id'] == cand['evidence']['evidence_id']
        assert line['bom_quantity'] == 4
        assert line['request_quantity'] == 1

    def test_no_external_delivery_after_draft(self, tmp_path):
        store = str(tmp_path / 'delivery.sqlite')
        cand = core.search_spare_parts(description=P01_TEXT,
                                       document_version='issue-B')['candidates'][0]
        core.draft_part_request(
            store, text=P01_TEXT, position=cand['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=cand['occurrence_id'],
            evidence_id=cand['evidence']['evidence_id'])
        state = core.delivery_state(store)
        assert state['part_request'] == 1
        assert state['outbox_event'] == 0
        assert state['dispatch_receipt'] == 0
        assert state['work_order'] == 0