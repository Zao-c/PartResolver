# -*- coding: utf-8 -*-
"""Shared pytest wiring for the backend suite.

The suite has two tiers, and the split is deliberate rather than cosmetic:

* public tests build everything they need from fixtures committed to this
  repository, so a clean clone with no licensed corpus runs them green;
* ``authorized_data`` tests read the licensed Tetra Pak W3 corpus, which is
  never committed (``experiments/*`` and ``data/private/`` are ignored).

``pytest -m "not authorized_data"`` is the public tier and is what CI runs.

Selecting the authorized tier on a machine without the corpus fails the run
loudly (non-zero exit) instead of skipping. A silently skipped licensed test is
indistinguishable from a passing one, and that is exactly how the W3 regressions
drifted out of the default CI gate in the first place.
"""
import sqlite3
from contextlib import closing

import pytest

from partresolver import config, sources


def missing_corpus():
    """Return the licensed assets that are absent on this machine."""
    required = {
        "w3_versions.sqlite": config.W3_VERSIONS_DB,
        "TP-A1-SPC-85603-0106-issue-B.pdf": config.W3_PDF_ISSUE_B,
    }
    return [name for name, path in required.items() if not path.is_file()]


def pytest_collection_finish(session):
    """Fail - do not skip - when authorized tests are selected without the corpus.

    This runs after ``-m`` deselection, so the public tier (which deselects every
    authorized test) is never affected. Only a run that genuinely asks for the
    licensed tier on an unlicensed machine aborts.
    """
    absent = missing_corpus()
    if not absent:
        return
    selected = [item for item in session.items
                if item.get_closest_marker("authorized_data") is not None]
    if not selected:
        return
    pytest.exit(
        "authorized_data tests selected but the licensed W3 corpus is missing "
        "(missing: %s). %d test(s) cannot run here, e.g. %s. "
        'Run the public tier instead: -m "not authorized_data".'
        % (", ".join(absent), len(selected), selected[0].nodeid),
        returncode=1,
    )


@pytest.fixture
def audit_catalogue(tmp_path, monkeypatch):
    path = tmp_path / "catalogue.sqlite"
    monkeypatch.setattr(sources.ActiveRegistry, "_override", {"entries": [{
        "source_id": "SYN:TEST-CATALOGUE",
        "path": str(path),
        "permissions": {"read_local": "authorized"},
    }]})
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE source_document_version (
                document_version_id, document_id, issue, lifecycle_state, superseded_by,
                source_filename, page_count, source_bytes
            );
            INSERT INTO source_document_version VALUES
                ('version-2', 'catalogue', 'B', 'active', NULL, 'catalogue.pdf', 1, 1000);
            CREATE TABLE bom_occurrence_v (
                occurrence_id, part_number, part_number_raw, description, assembly_number,
                bom_pos, quantity, unit, pdf_page, printed_page, document_version_id, configuration_id
            );
            INSERT INTO bom_occurrence_v VALUES
                ('line-1', '1234567890', '1234567890', 'Washer', 'A100',
                 '10', 2, 'pc', 1, '1', 'version-2', 'base');
            CREATE TABLE bom_evidence_v (
                occurrence_id, document_version_id, evidence_id, pdf_sha256,
                text_raw, evidence_kind, printed_page, row_ordinal
            );
        """)
    return path
