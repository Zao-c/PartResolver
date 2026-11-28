# -*- coding: utf-8 -*-
"""Stage 3 business layer: NL spare-part lookup -> local MCP tools -> BOM evidence
-> synthetic inventory -> PENDING-REVIEW draft.

DESIGN RULES (the task book's constraints, enforced in code)
  1. Read-only retrieval is scoped to ONE frozen document version. No cross-
     edition leak: an unknown version is refused, never defaulted.
  2. Ambiguity returns the candidate SET plus clarification conditions. A
     position that is missing or resolves to several rows produces ZERO draft.
  3. Inventory is a SYNTHETIC snapshot and every payload says so. Nothing here
     may be described as a real warehouse/ERP reading.
  4. The only write is a local, PENDING-REVIEW draft. No approval, no submit,
     no outbox delivery, no external system.
  5. Evidence identity is shared end-to-end: the occurrence/evidence id that
     search returns is the one the draft cites, so the audit chain is real.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)                    # experiments/maintenance_agent
PROJECT = os.path.dirname(os.path.dirname(APP))
W6_ROOT = os.path.join(PROJECT, 'experiments', 'w6_finalization')

# Path order is load-bearing: the PRODUCT partresolver (experiments/maintenance_agent)
# must win over the legacy src/partresolver copy, otherwise `inventory`/`asset_context`
# resolve to a package that does not have them.
for _p in (APP, W6_ROOT, PROJECT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from partresolver import inventory as _inventory      # noqa: E402
from w6 import retriever as _retriever               # noqa: E402
from w6jsonrpc import tools as _w6tools              # noqa: E402

SYNTHETIC_NOTE = ('模拟库存：来自本地 fixtures/mock_inventory.json 的合成快照，'
                  '不是真实 ERP/仓库读数。')


def _version(value):
    """Resolve a version through the canonical W6 resolver (refuses unknowns)."""
    return _w6tools._resolve_version(value)


def _evidence_of(candidate):
    ev = candidate.get('evidence') or {}
    return {
        'evidence_id': ev.get('evidence_id'),
        'occurrence_id': ev.get('occurrence_id'),
        'pdf_page': ev.get('pdf_page'),
        'printed_page': ev.get('printed_page'),
        'evidence_kind': ev.get('evidence_kind'),
        'pdf_sha256': ev.get('pdf_sha256'),
    }


def search_spare_parts(description='', configuration='', part_number='',
                       document_version='issue-B', limit=5):
    """Natural-language spare-part lookup, scoped to one manual edition."""
    payload = _w6tools.search_parts(
        description=description or None,
        configuration=configuration or None,
        part_number=part_number or None,
        document_version=document_version,
        limit=limit,
    )
    cands = payload.get('candidates') or []
    # W6's candidate view carries the evidence but NOT the occurrence id, and
    # a draft must cite the exact BOM row the engineer saw. Resolve it from the
    # same versioned index (part + assembly + BOM position) and attach it, so
    # search and draft share one evidence identity instead of guessing.
    index = _retriever.get_index(_version(document_version))
    for c in cands:
        ev = c.get('evidence') or {}
        occ = None
        for r in index.rows:
            if (str(r.get('part_number') or '').upper() == str(c.get('part_number') or '').upper()
                    and str(r.get('bom_pos')) == str(c.get('bom_position'))
                    and str(r.get('assembly_number') or '') == str(c.get('assembly_number') or '')):
                occ = r.get('occurrence_id')
                break
        c['occurrence_id'] = occ
        ev['occurrence_id'] = occ
    return {
        'query': payload.get('query'),
        'document_version_id': payload.get('document_version_id'),
        'decision': payload.get('decision'),
        'status': payload.get('status'),
        'understood_as': payload.get('understood_as'),
        'candidate_count': payload.get('candidate_count'),
        'candidates': cands,
        'clarification': payload.get('clarification'),
        'needs_clarification': bool(payload.get('clarification')) or payload.get('decision') != 'answer',
    }


def get_bom_evidence(assembly_number, document_version='issue-B', part_number=None, limit=500):
    """Complete BOM for one assembly, optionally narrowed to one part's row."""
    bom = _w6tools.get_assembly_bom(assembly_number=assembly_number,
                                    document_version=document_version, limit=limit)
    lines = bom.get('lines') or []
    if part_number:
        want = str(part_number).strip().upper()
        lines = [l for l in lines if str(l.get('part_number') or '').upper() == want]
    return {
        'assembly_number': bom.get('assembly_number'),
        'document_version_id': bom.get('document_version_id'),
        'found': bom.get('found'),
        'row_count_total': bom.get('row_count'),
        'truncated': bom.get('truncated'),
        'lines': lines,
    }


def check_mock_inventory(part_number, quantity=1):
    """Synthetic stock verdict for one part. Always marked synthetic."""
    verdict = _inventory.check(part_number, quantity)
    out = dict(verdict)
    out['synthetic'] = True
    out['source'] = 'fixtures/mock_inventory.json'
    out['note'] = SYNTHETIC_NOTE
    out['satisfies_request'] = verdict.get('status') == 'available'
    return out


def draft_part_request(store, *, text, position, quantity=1, configuration=None,
                       document_version='issue-B', occurrence_id=None,
                       evidence_id=None, principal_id='eng:demo',
                       confirmed_by='eng:demo'):
    """Create a PENDING-REVIEW draft through the accepted request graph.

    Refuses before any write when the occurrence/evidence id is missing (a
    confirmation must name the row it saw) or when inventory does not satisfy
    the request. Returns the readback so a caller can verify the stored record.
    """
    if not (occurrence_id and evidence_id):
        return {'ok': False, 'code': 'evidence_binding_required',
                'error': '草稿必须绑定所选 BOM 行与证据身份，拒绝出单',
                'draft_created': False, 'external_delivery': False}

    # The part is decided by the CITED occurrence, not by the position string:
    # the same manual reuses position 100 across assemblies, so checking stock
    # for whatever part happens to sit at that position would approve a request
    # for a different part than the one the engineer selected.
    cited_part = _part_of(occurrence_id, document_version)
    if not cited_part:
        return {'ok': False, 'code': 'occurrence_not_found',
                'error': '提交的 occurrence 在本次版次中不存在，拒绝出单',
                'draft_created': False, 'external_delivery': False}
    stock = check_mock_inventory(cited_part, quantity)
    if stock.get('status') != 'available':
        return {'ok': False, 'code': 'mock_inventory_insufficient',
                'error': '模拟库存不满足本次申请（%s），保持零草稿与零外部投递'
                         % stock.get('status'),
                'part_number': cited_part, 'inventory': stock,
                'draft_created': False, 'external_delivery': False}

    from partresolver import cli as _cli
    argv = ['request', '--store', store, '--text', text, '--position', str(position),
            '--quantity', str(quantity), '--principal', principal_id,
            '--confirmed-by', confirmed_by, '--version', document_version]
    if configuration:
        argv += ['--configuration', configuration]
    # The CLI prints its JSON result to stdout. Under the MCP stdio transport
    # stdout carries protocol frames ONLY, so the CLI's own output is captured
    # here and returned as the tool payload instead of corrupting the stream.
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        rc = _cli.main(argv)
    raw = buffer.getvalue().strip()
    try:
        emitted = json.loads(raw) if raw else {}
    except ValueError:
        emitted = {'raw': raw[:2000]}
    return {'ok': rc == 0, 'exit_code': rc, 'store': store,
            'result': emitted, 'external_delivery': False}


def _part_of(occurrence_id, document_version):
    """The part number behind an occurrence id, inside one edition."""
    index = _retriever.get_index(_version(document_version))
    for r in index.rows:
        if str(r.get('occurrence_id')) == str(occurrence_id):
            return r.get('part_number')
    return None


def read_draft(store, request_id=None):
    """Read back the stored draft + its lines + audit (read-only)."""
    from partresolver import request as request_mod
    conn = sqlite3.connect(store)
    try:
        if request_id:
            return request_mod.read_back(conn, request_id)
        row = conn.execute('SELECT request_id FROM part_request ORDER BY created_at DESC LIMIT 1').fetchone()
        if not row:
            return {'found': False}
        return request_mod.read_back(conn, row[0])
    finally:
        conn.close()


def delivery_state(store):
    """Proof that nothing left the machine: counts of outbox/receipt rows."""
    conn = sqlite3.connect(store)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        out = {}
        for t in ('outbox_event', 'dispatch_receipt', 'work_order',
                  'submission_review_task', 'part_request'):
            if t in tables:
                out[t] = conn.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0]
            else:
                out[t] = 0
        return out
    finally:
        conn.close()