# -*- coding: utf-8 -*-
"""Stage 3 CASE ISOLATION: one independent request, one maintenance case.

The acceptance found that a hard-coded thread made every call a REVISION of
the same case, so creating a second draft made the first fail its pre-approval
verification with `revision_superseded_at_write`.

These tests pin the behaviour that fixes it:
  * two independent requests produce two cases, two threads, two drafts
  * both drafts keep their OWN quantity (1 and 2), both stay DRAFT
  * after the second draft exists, the FIRST still passes pre-approval
  * nothing is delivered (outbox / receipt / work order stay zero)
"""
from __future__ import annotations

import os
import sqlite3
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
from partresolver import approval as approval_mod  # noqa: E402

P01_TEXT = '进料机构更换垫圈 495765-0000 位号 100'


def _cand():
    return core.search_spare_parts(description=P01_TEXT,
                                   document_version='issue-B')['candidates'][0]


def _draft(store, cand, quantity):
    return core.draft_part_request(
        store, text=P01_TEXT, position=cand['bom_position'], quantity=quantity,
        configuration='630451-0200', document_version='issue-B',
        occurrence_id=cand['occurrence_id'],
        evidence_id=cand['evidence']['evidence_id'])


def _pre_approval(store, request_id):
    """The product's own pre-approval read-only verification."""
    conn = sqlite3.connect(store)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute('SELECT * FROM part_request WHERE request_id=?',
                                (request_id,)).fetchone())
        lines = [dict(r) for r in conn.execute(
            'SELECT * FROM part_request_line WHERE request_id=?', (request_id,))]
        return approval_mod.current_request_problem(conn, row, lines)
    finally:
        conn.close()


def _rows(store, sql):
    conn = sqlite3.connect(store)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


class TestIndependentRequests:
    def test_each_request_gets_its_own_thread_and_case(self, tmp_path):
        store = str(tmp_path / 'iso.sqlite')
        cand = _cand()
        first = _draft(store, cand, 1)
        second = _draft(store, cand, 2)
        assert first['ok'] is True, first
        assert second['ok'] is True, second
        assert first['thread'] != second['thread']
        assert first['result']['case_id'] != second['result']['case_id']
        assert (first['result']['request']['request_id']
                != second['result']['request']['request_id'])
        # Neither is a revision of the other: both start at revision 1.
        assert first['result']['revision'] == 1
        assert second['result']['revision'] == 1

    def test_two_cases_two_drafts_in_the_store(self, tmp_path):
        store = str(tmp_path / 'two.sqlite')
        cand = _cand()
        _draft(store, cand, 1)
        _draft(store, cand, 2)
        cases = _rows(store, 'SELECT case_id, thread_id FROM maintenance_case')
        drafts = _rows(store, 'SELECT status FROM part_request')
        lines = _rows(store, 'SELECT request_quantity FROM part_request_line')
        assert len(cases) == 2
        assert len({c[1] for c in cases}) == 2, 'two cases must not share a thread'
        assert len(drafts) == 2
        assert all(d[0] == 'DRAFT' for d in drafts)
        assert sorted(float(l[0]) for l in lines) == [1.0, 2.0]

    def test_first_draft_still_passes_pre_approval_after_the_second(self, tmp_path):
        # This is the acceptance's exact scenario, and the one a fixed thread
        # broke: the second write bumped the case revision and the first draft
        # returned revision_superseded_at_write.
        store = str(tmp_path / 'pre.sqlite')
        cand = _cand()
        first = _draft(store, cand, 1)
        assert _pre_approval(store, first['result']['request']['request_id']) is None
        second = _draft(store, cand, 2)
        first_id = first['result']['request']['request_id']
        second_id = second['result']['request']['request_id']
        assert _pre_approval(store, first_id) is None, 'the first draft was invalidated'
        assert _pre_approval(store, second_id) is None

    def test_no_delivery_tables_are_written(self, tmp_path):
        store = str(tmp_path / 'deliver.sqlite')
        cand = _cand()
        _draft(store, cand, 1)
        _draft(store, cand, 2)
        for table in ('outbox_event', 'dispatch_receipt', 'work_order',
                      'submission_review_task'):
            assert len(_rows(store, 'SELECT * FROM %s' % table)) == 0, table

    def test_explicit_thread_continues_one_case(self, tmp_path):
        # The isolation must not remove the ability to CONTINUE a case on
        # purpose: passing the same thread is how a caller says 'same case'.
        store = str(tmp_path / 'cont.sqlite')
        cand = _cand()
        first = _draft(store, cand, 1)
        thread = first['thread']
        second = core.draft_part_request(
            store, text=P01_TEXT, position=cand['bom_position'], quantity=1,
            configuration='630451-0200', document_version='issue-B',
            occurrence_id=cand['occurrence_id'],
            evidence_id=cand['evidence']['evidence_id'], thread=thread)
        assert second['thread'] == thread
        assert second['result']['case_id'] == first['result']['case_id']
        assert len(_rows(store, 'SELECT * FROM maintenance_case')) == 1

    def test_thread_ids_are_unique_across_many_requests(self):
        # A fixed string was the defect; make sure the generator cannot collide
        # by construction.
        ids = {core._new_thread() for _ in range(200)}
        assert len(ids) == 200
        assert all(t.startswith('THR:') for t in ids)