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

P01_TEXT = '进料机构更换垫圈 495765-0000 位号 100'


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

    store = args.store or os.path.join(
        tempfile.mkdtemp(prefix='pr-stage3-'), 'stage3.sqlite')
    os.makedirs(os.path.dirname(os.path.abspath(store)), exist_ok=True)
    if os.path.exists(store):
        os.remove(store)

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

    client.close()

    # ---------------- 4. isolation readback ----------------
    report['isolation'] = _readback(store)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json:
        with open(args.json, 'w', encoding='utf-8') as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0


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
        return {'store_exists': True, 'counts': counts, 'request_statuses': statuses,
                'lines': lines,
                'external_delivery': counts.get('outbox_event', 0) > 0
                or counts.get('dispatch_receipt', 0) > 0}
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())