# -*- coding: utf-8 -*-
"""PartResolver spare-parts MCP server (stdio, JSON-RPC 2.0).

    python -B experiments/maintenance_agent/mcp_spare_parts/server.py --store <path>

PROTOCOL
    Reuses `w6jsonrpc.core` (the accepted hand-written MCP layer) so the
    transport, framing and error codes are the ones already regression-tested.
    This module only supplies the STAGE 3 tool set.

STDOUT DISCIPLINE
    stdout carries protocol frames only. Every diagnostic goes to stderr; the
    draft tool additionally captures the CLI's own stdout (see core.py).

WRITE BOUNDARY
    Three tools are read-only. `draft_part_request` writes ONE local, PENDING-
    REVIEW draft; it never approves, never submits and never reaches an
    outbox/external system.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
PROJECT = os.path.dirname(APP)
W6_ROOT = os.path.join(APP, 'compat')
# backend/ is an installed package root now; compat/ and the repository root
# still have to be reachable for the w6 shims and experiments/.
for _p in (W6_ROOT, PROJECT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from w6jsonrpc.core import McpServer, Tool  # noqa: E402
from mcp_spare_parts import core as impl   # noqa: E402

SERVER_NAME = 'partresolver-spare-parts'
INSTRUCTIONS = (
    'PartResolver spare-part workflow over a FROZEN manual edition. '
    'search_spare_parts -> get_bom_evidence -> check_mock_inventory -> '
    'draft_part_request. Every answer carries evidence_id, pdf_page and '
    'pdf_sha256. Inventory is a SYNTHETIC snapshot, never a real ERP reading. '
    'The only write is a local PENDING-REVIEW draft: no approval, no submit, '
    'no external delivery.'
)

VERSION_SCHEMA = {
    'type': 'string',
    'description': "Document version: '2003', 'issue-B', or a DV: id. Defaults to issue-B.",
}


def build_tools(store):
    def _search(description='', configuration='', part_number='',
                document_version='issue-B', limit=5):
        return impl.search_spare_parts(description=description,
                                       configuration=configuration,
                                       part_number=part_number,
                                       document_version=document_version,
                                       limit=limit)

    def _bom(assembly_number, document_version='issue-B', part_number=None, limit=500):
        return impl.get_bom_evidence(assembly_number, document_version,
                                     part_number, limit)

    def _stock(part_number, quantity=1):
        return impl.check_mock_inventory(part_number, quantity)

    def _draft(text, position, quantity=1, configuration=None,
               document_version='issue-B', occurrence_id=None,
               evidence_id=None, principal_id='eng:demo',
               confirmed_by='eng:demo', thread=None):
        return impl.draft_part_request(
            store, text=text, position=position, quantity=quantity,
            configuration=configuration, document_version=document_version,
            occurrence_id=occurrence_id, evidence_id=evidence_id,
            principal_id=principal_id, confirmed_by=confirmed_by,
            thread=thread)

    return [
        Tool(
            name='search_spare_parts',
            title='Search spare parts (NL)',
            description=(
                'Find candidate spare parts from a natural-language maintenance '
                'description (Chinese or mixed Chinese/English), a configuration or '
                'an exact part number. Returns a ranked candidate set scoped to ONE '
                'manual edition, each candidate carrying evidence_id / pdf_page / '
                'pdf_sha256. Ambiguous queries return ALL matches plus clarification '
                'conditions instead of guessing one.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'description': {'type': 'string'},
                    'configuration': {'type': 'string'},
                    'part_number': {'type': 'string'},
                    'document_version': VERSION_SCHEMA,
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 5},
                },
                'additionalProperties': False,
            },
            handler=_search,
        ),
        Tool(
            name='get_bom_evidence',
            title='Get BOM line evidence',
            description=(
                'Return the COMPLETE bill of materials for one assembly inside one '
                'manual edition, optionally narrowed to one part. Every line carries '
                'BOM position, quantity and evidence id so the cited row can be '
                'verified against the source PDF page.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'assembly_number': {'type': 'string'},
                    'document_version': VERSION_SCHEMA,
                    'part_number': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 2000, 'default': 500},
                },
                'required': ['assembly_number'],
                'additionalProperties': False,
            },
            handler=_bom,
        ),
        Tool(
            name='check_mock_inventory',
            title='Check SYNTHETIC inventory',
            description=(
                'Return an availability verdict from the SIMULATED inventory '
                'snapshot (fixtures/mock_inventory.json). The payload always sets '
                'synthetic=true and must never be reported as a real warehouse or '
                'ERP reading. A part absent from the snapshot is "unknown", not zero.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'part_number': {'type': 'string'},
                    'quantity': {'type': 'number', 'minimum': 0, 'default': 1},
                },
                'required': ['part_number'],
                'additionalProperties': False,
            },
            handler=_stock,
        ),
        Tool(
            name='draft_part_request',
            title='Draft a PENDING-REVIEW part request',
            description=(
                'Create ONE local part-request draft that stops at PENDING REVIEW. '
                'Each independent call opens its OWN maintenance case (fresh thread), '
                'so a later request never turns an earlier draft into a superseded '
                'revision. Pass `thread` only to continue an existing case. '
                'Requires the occurrence_id AND evidence_id of the BOM row the caller '
                'actually saw; a position alone is refused. Refuses when the synthetic '
                'inventory does not satisfy the quantity. Never approves, never '
                'submits, never delivers externally.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'text': {'type': 'string', 'description': 'The maintenance request sentence.'},
                    'position': {'type': 'string', 'description': 'BOM position, e.g. 100.'},
                    'quantity': {'type': 'number', 'minimum': 1, 'default': 1},
                    'configuration': {'type': 'string'},
                    'document_version': VERSION_SCHEMA,
                    'occurrence_id': {'type': 'string'},
                    'evidence_id': {'type': 'string'},
                    'principal_id': {'type': 'string', 'default': 'eng:demo'},
                    'confirmed_by': {'type': 'string', 'default': 'eng:demo'},
                    'thread': {'type': 'string',
                               'description': ('Optional case identity when CONTINUING an'
                                               ' existing case. Omit for an independent'
                                               ' request: each call then gets its own'
                                               ' maintenance case, so one draft cannot'
                                               ' supersede another.')},
                },
                'required': ['text', 'position', 'occurrence_id', 'evidence_id'],
                'additionalProperties': False,
            },
            handler=_draft,
            read_only=False,
            annotations={'destructiveHint': False, 'idempotentHint': False},
        ),
    ]


def build_server(store):
    server = McpServer(build_tools(store), name=SERVER_NAME)
    original = server._initialize

    def _initialize(params):
        result = original(params)
        result['serverInfo']['title'] = 'PartResolver spare-part workflow (stage 3)'
        result['instructions'] = INSTRUCTIONS
        return result

    server._initialize = _initialize
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog='partresolver-mcp')
    parser.add_argument('--store', default=None,
                        help='SQLite business store used by draft_part_request')
    args = parser.parse_args(argv)
    store = args.store or os.path.join(PROJECT, '.artifacts',
                                       'pr-mcp-spare-parts', 'store.sqlite')
    os.makedirs(os.path.dirname(os.path.abspath(store)), exist_ok=True)
    build_server(store).serve_stdio()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())