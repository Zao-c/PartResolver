# -*- coding: utf-8 -*-
"""Stage 3 end-to-end demo over a REAL local MCP stdio connection.

    python -B experiments/maintenance_agent/mcp_spare_parts/demo.py [--store PATH]

Runs the whole business chain and prints a report:
  1. P01 main path   : NL lookup -> BOM evidence -> synthetic stock -> PENDING draft
  2. Counter-example A: position missing / ambiguous -> evidence only, ZERO draft
  3. Counter-example B: synthetic stock insufficient -> explicit reason, ZERO draft
  4. Isolation check : read the temp store back and prove no external delivery

Everything goes through the MCP protocol (initialize / tools/list / tools/call);
nothing calls the Python functions directly.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
PROJECT = os.path.dirname(os.path.dirname(APP))
W6_ROOT = os.path.join(PROJECT, 'experiments', 'w6_finalization')

# The readback calls the product's own pre-approval verification in-process,
# so the product package has to be importable here too (same order as
# core.py: the product partresolver wins over the legacy src/ copy).
for _p in (APP, W6_ROOT, PROJECT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

P01_TEXT = '进料机构更换垫圈 495765-0000 位号 100'

# Distinct exit code: "I refused, and nothing was written."
EXIT_STORE_EXISTS = 3


class McpClient:
    """Minimal real MCP stdio client: one JSON-RPC message per line."""

    def __init__(self, python, server, store):
        env = dict(os.environ)
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONPATH'] = os.pathsep.join([APP, W6_ROOT, PROJECT])
        self.proc = subprocess.Popen(
            [python, '-B', server, '--store', store],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', env=env)
        self.next_id = 0
        self.transcript = []

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()
        self.transcript.append({'->': obj})

    def _read(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError('server closed the stream: %s'
                               % (self.proc.stderr.read() or '')[-800:])
        msg = json.loads(line)
        self.transcript.append({'<-': msg})
        return msg

    def initialize(self):
        self._send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                    'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                               'clientInfo': {'name': 'stage3-demo', 'version': '0.1'}}})
        result = self._read()['result']
        self._send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return result

    def list_tools(self):
        self._send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
        return self._read()['result']['tools']

    def call(self, name, arguments):
        self.next_id += 1
        self._send({'jsonrpc': '2.0', 'id': 100 + self.next_id, 'method': 'tools/call',
                    'params': {'name': name, 'arguments': arguments}})
        msg = self._read()
        if 'error' in msg:
            return {'__rpc_error': msg['error']}
        return msg['result'].get('structuredContent') or {}

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.terminate()


def main(argv=None):
    parser = argparse.ArgumentParser(prog='stage3-demo')
    parser.add_argument('--store', default=None)
    parser.add_argument('--json', default=None, help='write the report here')
    args = parser.parse_args(argv)

    # THE DEMO MUST NEVER OVERWRITE A STORE.
    # The acceptance caught the previous version deleting whatever --store
    # pointed at, BEFORE the MCP process even started: pointing the demo at a
    # real business database destroyed it. An explicit --store that already
    # exists is now refused outright, and the file is left byte-for-byte
    # untouched. Only the default path is created fresh, in its own temporary
    # directory.
    if args.store:
        store = os.path.abspath(args.store)
        if os.path.exists(store):
            sys.stderr.write(
                'refusing to run: --store already exists and will not be '
                'overwritten\n  path: %s\n  bytes: %d\n'
                'Pass a NEW path, or move/delete the existing file yourself.\n'
                % (store, os.path.getsize(store)))
            return EXIT_STORE_EXISTS
        parent = os.path.dirname(store)
        if parent:
            os.makedirs(parent, exist_ok=True)
    else:
        store = os.path.join(tempfile.mkdtemp(prefix='pr-stage3-'), 'stage3.sqlite')
        os.makedirs(os.path.dirname(os.path.abspath(store)), exist_ok=True)

    python = sys.executable
    server = os.path.join(HERE, 'server.py')
    client = McpClient(python, server, store)
    report = {'store': store, 'steps': []}

    init = client.initialize()
    tools = client.list_tools()
    report['protocol'] = {'protocolVersion': init['protocolVersion'],
                          'serverInfo': init['serverInfo'],
                          'tools': [t['name'] for t in tools],
                          'read_only': {t['name']: t['annotations']['readOnlyHint']
                                        for t in tools}}

    # ---------------- 1. main path ----------------
    search = client.call('search_spare_parts', {'description': P01_TEXT,
                                                'document_version': 'issue-B',
                                                'limit': 3})
    cand = (search.get('candidates') or [{}])[0]
    bom = client.call('get_bom_evidence', {'assembly_number': cand.get('assembly_number'),
                                           'document_version': 'issue-B',
                                           'part_number': cand.get('part_number')})
    stock = client.call('check_mock_inventory', {'part_number': cand.get('part_number'),
                                                 'quantity': 1})
    draft = client.call('draft_part_request', {
        'text': P01_TEXT, 'position': cand.get('bom_position'), 'quantity': 1,
        'configuration': '630451-0200', 'document_version': 'issue-B',
        'occurrence_id': cand.get('occurrence_id'),
        'evidence_id': (cand.get('evidence') or {}).get('evidence_id')})
    report['steps'].append({
        'step': 'P01 主路径',
        'query': search.get('query'),
        'decision': search.get('decision'),
        'part_number': cand.get('part_number'),
        'bom_position': cand.get('bom_position'),
        'bom_quantity': cand.get('quantity'),
        'request_quantity': 1,
        'evidence': cand.get('evidence'),
        'bom_line': (bom.get('lines') or [None])[0],
        'inventory': stock,
        'draft': {'ok': draft.get('ok'),
                  'status': (draft.get('result') or {}).get('status'),
                  'case_id': (draft.get('result') or {}).get('case_id'),
                  'thread': draft.get('thread'),
                  'request_id': ((draft.get('result') or {}).get('request') or {}).get('request_id'),
                  'external_delivery': draft.get('external_delivery')},
    })

    # ---------------- 2. counter-example A: missing position ----------------
    amb = client.call('search_spare_parts', {'description': '垫圈',
                                             'document_version': 'issue-B', 'limit': 5})
    amb_draft = client.call('draft_part_request', {
        'text': '垫圈', 'position': '', 'quantity': 1,
        'document_version': 'issue-B', 'occurrence_id': '', 'evidence_id': ''})
    report['steps'].append({
        'step': '反例A：位号缺失/多解',
        'decision': amb.get('decision'),
        'candidate_count': amb.get('candidate_count'),
        'clarification': amb.get('clarification'),
        'draft_refused': amb_draft.get('code'),
        'draft_created': bool((amb_draft.get('result') or {}).get('request')),
    })

    # ---------------- 3. counter-example B: stock insufficient ----------------
    # A REAL row whose synthetic on_hand is 0 (O-RING 90430-0335, assembly
    # 2562337-0100, position Z105). The draft must be refused on stock grounds,
    # with an explicit reason and zero writes.
    zero_ev = client.call('search_spare_parts', {'part_number': '90430-0335',
                                                 'document_version': 'issue-B',
                                                 'limit': 3})
    zero_cand = (zero_ev.get('candidates') or [{}])[0]
    zero = client.call('check_mock_inventory', {'part_number': '90430-0335',
                                                'quantity': 1})
    zero_draft = client.call('draft_part_request', {
        'text': 'O 型圈 90430-0335 位号 Z105', 'position': zero_cand.get('bom_position'),
        'quantity': 1, 'document_version': 'issue-B',
        'occurrence_id': zero_cand.get('occurrence_id'),
        'evidence_id': (zero_cand.get('evidence') or {}).get('evidence_id')})
    report['steps'].append({
        'step': '反例B：模拟库存不足',
        'part_number': zero.get('part_number'),
        'bom_position': zero_cand.get('bom_position'),
        'occurrence_id': zero_cand.get('occurrence_id'),
        'evidence_id': (zero_cand.get('evidence') or {}).get('evidence_id'),
        'inventory_status': zero.get('status'),
        'on_hand': zero.get('on_hand'),
        'synthetic': zero.get('synthetic'),
        'draft_refused': zero_draft.get('code'),
        'draft_error': zero_draft.get('error'),
        'draft_created': bool((zero_draft.get('result') or {}).get('request')),
        'external_delivery': zero_draft.get('external_delivery'),
    })

    # ---------------- 4. the central rework: evidence vs stored row ---------
    # The acceptance found that a P01 request carrying F01 evidence was still
    # drafted, and the store recorded P01. Both shapes are re-run here and must
    # now return a reason with ZERO draft.
    f01_ev = client.call('search_spare_parts', {'part_number': '2562330-0100',
                                                'document_version': 'issue-B',
                                                'limit': 3})
    f01 = (f01_ev.get('candidates') or [{}])[0]
    f01_eid = (f01.get('evidence') or {}).get('evidence_id')

    # 4a: P01 occurrence + F01 evidence id (mixed identity)
    mix = client.call('draft_part_request', {
        'text': P01_TEXT, 'position': cand.get('bom_position'), 'quantity': 1,
        'configuration': '630451-0200', 'document_version': 'issue-B',
        'occurrence_id': cand.get('occurrence_id'), 'evidence_id': f01_eid})
    # 4b: the complete F01 record submitted against a P01 request
    swap = client.call('draft_part_request', {
        'text': P01_TEXT, 'position': f01.get('bom_position'), 'quantity': 1,
        'configuration': '630451-0200', 'document_version': 'issue-B',
        'occurrence_id': f01.get('occurrence_id'), 'evidence_id': f01_eid})
    # 4c: F01 occurrence but the P01 position (row vs position disagreement)
    drift = client.call('draft_part_request', {
        'text': P01_TEXT, 'position': cand.get('bom_position'), 'quantity': 1,
        'document_version': 'issue-B',
        'occurrence_id': f01.get('occurrence_id'), 'evidence_id': f01_eid})
    report['steps'].append({
        'step': '集中反例：证据与草稿必须同一条 BOM 行',
        'p01_row': {'part': cand.get('part_number'),
                    'position': cand.get('bom_position'),
                    'occurrence': cand.get('occurrence_id'),
                    'evidence': (cand.get('evidence') or {}).get('evidence_id')},
        'f01_row': {'part': f01.get('part_number'),
                    'position': f01.get('bom_position'),
                    'occurrence': f01.get('occurrence_id'),
                    'evidence': f01_eid},
        'mixed_identity': {'refused': mix.get('code'), 'draft_created': mix.get('draft_created'),
                           'external_delivery': mix.get('external_delivery')},
        'swapped_record': {'refused': swap.get('code'), 'draft_created': swap.get('draft_created'),
                           'external_delivery': swap.get('external_delivery')},
        'row_position_drift': {'refused': drift.get('code'),
                               'draft_created': drift.get('draft_created')},
    })

    # ---------------- 5. two independent requests, two cases ---------------
    # A fixed thread used to make the second request a REVISION of the first
    # case, so the first draft failed its pre-approval check with
    # `revision_superseded_at_write`. Each independent request must now open
    # its own case and leave the earlier draft reviewable.
    second = client.call('draft_part_request', {
        'text': P01_TEXT, 'position': cand.get('bom_position'), 'quantity': 2,
        'configuration': '630451-0200', 'document_version': 'issue-B',
        'occurrence_id': cand.get('occurrence_id'),
        'evidence_id': (cand.get('evidence') or {}).get('evidence_id')})
    first_res = draft.get('result') or {}
    second_res = second.get('result') or {}
    first_req = (first_res.get('request') or {}).get('request_id')
    second_req = (second_res.get('request') or {}).get('request_id')
    report['steps'].append({
        'step': '两单隔离：独立申请各自成单',
        'first': {'case': first_res.get('case_id'), 'thread': draft.get('thread'),
                  'request': first_req, 'quantity': 1,
                  'revision': first_res.get('revision')},
        'second': {'case': second_res.get('case_id'), 'thread': second.get('thread'),
                   'request': second_req, 'quantity': 2,
                   'revision': second_res.get('revision')},
        'distinct_cases': first_res.get('case_id') != second_res.get('case_id'),
        'distinct_threads': draft.get('thread') != second.get('thread'),
        'distinct_requests': first_req != second_req,
    })

    client.close()

    # ---------------- 6. isolation readback ----------------
    report['isolation'] = _readback(store)
    report['checks'] = _checks(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json:
        with open(args.json, 'w', encoding='utf-8') as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0


def _checks(report):
    """Assert the business promises instead of leaving them to the reader."""
    steps = report['steps']
    main = steps[0]
    cx = steps[3]
    iso_pair = steps[4]
    iso = report['isolation']
    line = (iso.get('lines') or [{}])[0]
    cited = main.get('evidence') or {}
    checks = {
        # the confirmation, the stock check and the stored line are one row
        'cited_evidence_matches_stored_line':
            str(line.get('evidence_id')) == str(cited.get('evidence_id')),
        'cited_occurrence_matches_stored_line':
            str(line.get('occurrence_id')) == str(cited.get('occurrence_id')),
        'stored_part_matches_cited_part':
            str(line.get('part_number')) == str(main.get('part_number')),
        'bom_quantity_and_request_quantity_kept_apart':
            float(line.get('bom_quantity') or 0) == 4.0
            and float(line.get('request_quantity') or 0) == 1.0,
        # inventory is simulated and says so
        'inventory_is_synthetic': (main.get('inventory') or {}).get('synthetic') is True,
        # every draft stops at review and nothing left the machine
        'draft_stops_at_pending_review': bool(iso.get('request_statuses'))
            and all(s == 'DRAFT' for s in iso['request_statuses']),
        'zero_external_delivery': (iso.get('counts') or {}).get('outbox_event', 0) == 0
            and (iso.get('counts') or {}).get('dispatch_receipt', 0) == 0
            and (iso.get('counts') or {}).get('work_order', 0) == 0,
        # every counter-example refused and wrote nothing
        'ambiguous_query_zero_draft': steps[1].get('draft_created') is False,
        'insufficient_stock_zero_draft': steps[2].get('draft_created') is False,
        'mixed_identity_refused': bool(cx['mixed_identity']['refused'])
            and cx['mixed_identity']['draft_created'] is False,
        'swapped_record_refused': bool(cx['swapped_record']['refused'])
            and cx['swapped_record']['draft_created'] is False,
        'row_position_drift_refused': bool(cx['row_position_drift']['refused'])
            and cx['row_position_drift']['draft_created'] is False,
        # two independent requests => two cases, two drafts, both reviewable
        'two_independent_requests_two_cases': iso_pair.get('distinct_cases') is True,
        'two_cases_have_distinct_threads': iso_pair.get('distinct_threads') is True,
        'two_drafts_keep_their_own_quantities':
            sorted(float(l.get('request_quantity') or 0)
                   for l in (iso.get('lines') or [])) == [1.0, 2.0],
        'both_drafts_stop_at_pending_review': len(iso.get('request_statuses') or []) == 2
            and all(s == 'DRAFT' for s in iso['request_statuses']),
        'both_drafts_pass_pre_approval_check':
            all(p is None for p in (iso.get('pre_approval_problems') or [None])),
        'two_cases_two_drafts_exactly': (iso.get('counts') or {}).get('part_request', 0) == 2
            and len(iso.get('cases') or []) == 2,
    }
    return {'passed': all(checks.values()), 'checks': checks}


def _readback(store):
    """Read the temp store directly and prove what did (not) happen."""
    if not os.path.exists(store):
        return {'store_exists': False}
    conn = sqlite3.connect(store)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {}
        for t in ('part_request', 'part_request_line', 'outbox_event',
                  'dispatch_receipt', 'work_order', 'submission_review_task',
                  'revision_confirmation', 'audit_event'):
            counts[t] = (conn.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0]
                         if t in tables else 0)
        statuses = []
        if 'part_request' in tables:
            statuses = [r[0] for r in conn.execute('SELECT status FROM part_request')]
        lines = []
        if 'part_request_line' in tables:
            cur = conn.execute(
                'SELECT part_number, bom_position, bom_quantity, request_quantity, '
                'evidence_id, occurrence_id, pdf_page FROM part_request_line')
            cols = [c[0] for c in cur.description]
            lines = [dict(zip(cols, row)) for row in cur.fetchall()]
        cases = []
        if 'maintenance_case' in tables:
            cur = conn.execute(
                'SELECT case_id, thread_id, case_revision FROM maintenance_case')
            cols = [c[0] for c in cur.description]
            cases = [dict(zip(cols, row)) for row in cur.fetchall()]
        # The acceptance's check: after a SECOND draft exists, the FIRST must
        # still pass the pre-approval read-only verification. This is the
        # question a fixed thread used to fail with revision_superseded_at_write.
        pre_approval = []
        try:
            from partresolver import approval as _approval
            conn.row_factory = sqlite3.Row
            for row in conn.execute('SELECT * FROM part_request ORDER BY created_at'):
                row = dict(row)
                line_rows = [dict(r) for r in conn.execute(
                    'SELECT * FROM part_request_line WHERE request_id=?',
                    (row['request_id'],))]
                pre_approval.append(_approval.current_request_problem(
                    conn, row, line_rows))
        except Exception as exc:  # never let the demo die on a probe
            pre_approval = [{'code': 'probe_failed', 'detail': str(exc)[:200]}]
        return {'store_exists': True, 'counts': counts, 'request_statuses': statuses,
                'lines': lines, 'cases': cases,
                'pre_approval_problems': pre_approval,
                'external_delivery': counts.get('outbox_event', 0) > 0
                or counts.get('dispatch_receipt', 0) > 0}
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())