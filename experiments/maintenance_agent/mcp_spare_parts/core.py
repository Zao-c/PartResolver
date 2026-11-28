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

import json
import os
import sqlite3
import sys
import uuid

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
    # W6's candidate view carries the evidence id but NOT the occurrence id, and
    # a draft must cite the exact BOM row the engineer saw. The evidence id IS
    # the authoritative key -- one evidence row, one occurrence -- so the
    # occurrence is resolved THROUGH it rather than by matching part+position+
    # assembly and taking the first hit. Those two routes disagree whenever a
    # manual reuses a position inside an assembly, and the disagreement is
    # exactly what lets search report one row while the draft writes another.
    version = _version(document_version)
    for c in cands:
        ev = c.get('evidence') or {}
        ev_id = ev.get('evidence_id')
        occ = None
        if ev_id:
            record = _record_by_evidence(ev_id, version)
            if record:
                occ = record['occurrence_id']
                # Keep the caller-facing fields on the SAME row as the evidence.
                c['part_number'] = record['part_number']
                c['bom_position'] = record['bom_position']
                c['assembly_number'] = record['assembly_number']
                c['quantity'] = record['quantity']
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
                       confirmed_by='eng:demo', thread=None):
    """Create a PENDING-REVIEW draft bound to ONE BOM row.

    THE ONE RULE (this is the blocker the acceptance found): the engineering
    confirmation, the inventory check and the row that is actually written must
    all be the SAME BOM row of the SAME edition. The earlier version checked
    stock by occurrence, then handed only text+position to the CLI, which
    re-decided which row to write -- so a P01 request carrying F01 evidence was
    accepted and the store recorded P01. Three separate comparisons now run,
    and any disagreement returns a reason with ZERO draft:

      1. occurrence_id and evidence_id must resolve to the same record;
      2. that record must match the claimed edition and the claimed position;
      3. after the write, the stored line must still BE that record.
    """
    if not (occurrence_id and evidence_id):
        return _refuse('evidence_binding_required',
                       '草稿必须绑定所选 BOM 行与证据身份，拒绝出单')

    version = _version(document_version)

    # --- 1. the two identifiers must name the SAME row ---------------------
    by_occ = _record_by_occurrence(occurrence_id, version)
    by_ev = _record_by_evidence(evidence_id, version)
    if by_occ is None or by_ev is None:
        return _refuse('citation_not_in_claimed_version',
                       '提交的证据在声明的版次里不存在，拒绝出单',
                       occurrence_id=occurrence_id, evidence_id=evidence_id,
                       document_version_id=version)
    if str(by_occ['occurrence_id']) != str(by_ev['occurrence_id']):
        return _refuse('citation_identity_mismatch',
                       'occurrence 与 evidence 指向不同的 BOM 行，拒绝出单',
                       occurrence=by_occ['occurrence_id'],
                       evidence_occurrence=by_ev['occurrence_id'],
                       occurrence_part=by_occ['part_number'],
                       evidence_part=by_ev['part_number'])
    cited = by_occ

    # --- 2. the row must be the claimed edition and position --------------
    problems = []
    if str(cited.get('document_version_id')) != str(version):
        problems.append({'field': 'document_version_id',
                         'expected': version,
                         'found': cited.get('document_version_id')})
    if position is not None and str(cited.get('bom_position')).strip() != str(position).strip():
        problems.append({'field': 'bom_position', 'expected': position,
                         'found': cited.get('bom_position')})
    if configuration and str(cited.get('configuration_id') or '') != str(configuration):
        problems.append({'field': 'configuration_id', 'expected': configuration,
                         'found': cited.get('configuration_id')})
    if problems:
        return _refuse('citation_position_mismatch',
                       '提交的位号/配置与证据所在行不一致，拒绝出单',
                       problems=problems,
                       cited={'part_number': cited['part_number'],
                              'bom_position': cited['bom_position'],
                              'assembly_number': cited['assembly_number']})

    # --- 3. stock is checked for the CITED row's part ---------------------
    stock = check_mock_inventory(cited['part_number'], quantity)
    if stock.get('status') != 'available':
        return _refuse('mock_inventory_insufficient',
                       '模拟库存不满足本次申请（%s），保持零草稿与零外部投递'
                       % stock.get('status'),
                       part_number=cited['part_number'], inventory=stock)

    # --- one independent request, one maintenance case --------------------
    # A hard-coded thread made every call a REVISION of the same case: the
    # second request bumped the case to revision 2, and the first draft then
    # failed its pre-approval check with `revision_superseded_at_write`.
    # The thread IS the case identity here (case_by_thread looks a case up by
    # it), so a fresh one per independent request is what keeps two requests
    # two cases. Callers that genuinely continue an existing case may pass
    # `thread` explicitly; the tool never invents a shared one.
    thread = thread or _new_thread()

    # --- write through the SAME accepted adapter the workbench uses --------
    # adapters.run_request pins the graph to the submitted occurrence, refuses
    # a row it cannot prove will be confirmed, and rolls the draft back when
    # the stored line is not the submitted citation. Re-implementing that here
    # is how the two paths drifted apart in the first place.
    from workbench import adapters as _adapters
    try:
        result = _adapters.run_request(
            store, text=text, thread=thread, principal_id=principal_id,
            confirmed_by=confirmed_by, configuration=configuration or cited.get('configuration_id'),
            version=document_version, position=cited['bom_position'],
            quantity=quantity, occurrence_id=occurrence_id,
            evidence_id=evidence_id)
    except _adapters.WorkbenchRefused as exc:
        return _refuse(getattr(exc, 'code', 'refused'), str(exc),
                       detail=dict(getattr(exc, 'detail', None) or {}))

    # --- 4. the stored line must still be the cited row -------------------
    written = _stored_line(store, (result.get('request') or {}).get('request_id'))
    if written and (str(written.get('occurrence_id')) != str(occurrence_id)
                    or str(written.get('evidence_id')) != str(evidence_id)):
        _discard(store, (result.get('request') or {}).get('request_id'))
        return _refuse('server_citation_diverged',
                       '服务端写出的 BOM 行与提交的证据不一致，草稿已撤回',
                       submitted_occurrence=occurrence_id,
                       stored_occurrence=written.get('occurrence_id'),
                       stored_evidence=written.get('evidence_id'))

    return {'ok': bool(result.get('request')), 'store': store,
            'thread': thread,
            'cited': {'part_number': cited['part_number'],
                      'bom_position': cited['bom_position'],
                      'assembly_number': cited['assembly_number'],
                      'bom_quantity': cited['quantity'],
                      'occurrence_id': cited['occurrence_id'],
                      'evidence_id': cited['evidence_id'],
                      'pdf_page': cited['pdf_page']},
            'result': result, 'external_delivery': False}


def _new_thread():
    """A fresh case identity for ONE independent request.

    Mirrors the product's own id convention (`<prefix>:<uuid4 hex[:16]>`, see
    case.py) instead of inventing a second scheme. Deliberately NOT a fixed
    string: two independent requests must not share a case.
    """
    return 'THR:' + uuid.uuid4().hex[:16]


def _refuse(code, message, **extra):
    """One refusal shape: a reason, zero draft, zero external delivery."""
    payload = {'ok': False, 'code': code, 'error': message,
               'draft_created': False, 'external_delivery': False}
    payload.update(extra)
    return payload


def _record_by_occurrence(occurrence_id, version):
    from partresolver import bom as _bom
    return _bom.record_by_occurrence(occurrence_id, version)


def _record_by_evidence(evidence_id, version):
    from partresolver import bom as _bom
    return _bom.record_by_evidence(evidence_id, version)


def _stored_line(store, request_id):
    """The first stored line of a draft, read back from the database."""
    if not request_id:
        return None
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(store)
        conn.row_factory = _sqlite3.Row
        try:
            row = conn.execute(
                'SELECT occurrence_id, evidence_id, part_number, bom_position, '
                'bom_quantity, request_quantity FROM part_request_line '
                'WHERE request_id=? ORDER BY line_no LIMIT 1', (request_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def _discard(store, request_id):
    """Roll back a draft whose stored line diverged from the citation."""
    if not request_id:
        return
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(store)
        try:
            conn.execute('DELETE FROM part_request_line WHERE request_id=?', (request_id,))
            conn.execute('DELETE FROM part_request WHERE request_id=?', (request_id,))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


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