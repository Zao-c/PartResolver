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
import pytest

from partresolver import config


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
