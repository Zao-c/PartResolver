# -*- coding: utf-8 -*-
"""Resolved paths and runtime switches for the maintenance agent.

Every path is resolved against the repository root, never against the process
CWD. R01 runs from several places (repo root, the app dir, a sandbox); a
relative path would silently read the wrong database.

Read-only discipline: the W3 version database is opened through readonly_uri()
so a read cannot create WAL/SHM side files next to a frozen asset. Phase 1
recorded a real incident where a "read-only" run appended a trace row to a
protected SQLite file; immutable=1 is the cheapest structural defence.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Resolve product and retained data paths from the repository root.
APP_DIR = Path(__file__).resolve().parents[1]
ROOT = APP_DIR.parent
LEGACY_APP_DIR = ROOT / "experiments" / "maintenance_agent"

# --- legacy, FROZEN assets. Never written by this application. -------------
W3_DATA = ROOT / "experiments" / "w3_document_versioning" / "data"
W3_VERSIONS_DB = W3_DATA / "w3_versions.sqlite"
# The ignored local map holds local identifiers and paths, never permissions or checksums.
_PRIVATE_MAP = ROOT / "data/private/w3_paths.json"
PRIVATE_PATHS = json.loads(_PRIVATE_MAP.read_text(encoding="utf-8")) if _PRIVATE_MAP.is_file() else {}
W3_DOCUMENT_ID = PRIVATE_PATHS.get("document_id", "DOC-W3")


def manual_path(alias: str) -> Path:
    relative = Path(PRIVATE_PATHS.get(alias, alias))
    path = ROOT / relative
    if relative.anchor or ".." in relative.parts or not path.resolve().is_relative_to(ROOT):
        raise ValueError("Manual path outside repository")
    return path


W3_PDF_ISSUE_B = manual_path("data/private/manuals/DOC-W3-issue-B.pdf")
W3_PDF_2003 = manual_path("data/private/manuals/DOC-W3-2003.pdf")
W6_ROOT = APP_DIR / "compat"
D003_DB = ROOT / "experiments" / "d_003" / "artifacts" / "d003_joint.sqlite"

# --- this round own artefacts. New files only. ----------------------------
ROUND_DIR = ROOT / "experiments" / "pr_maintenance_r01"
EVIDENCE_DIR = ROUND_DIR / "evidence"

# --- business fixtures shipped with this application ----------------------
FIXTURES = APP_DIR / "fixtures"
SYNTHETIC_AUDIT_DIR = ROOT / ".artifacts" / "synthetic-audit-v1"
SYNTHETIC_AUDIT_DB = SYNTHETIC_AUDIT_DIR / "catalogue.sqlite"


def repo_root() -> Path:
    return ROOT


def readonly_uri(path) -> str:
    """SQLite URI that cannot write, cannot create WAL, cannot be repaired.

    immutable=1 tells SQLite the file cannot change underneath us, so it skips
    locking and the WAL probe entirely. That is what keeps a read from
    touching the frozen directory.
    """
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError("database not found: %s" % p)
    return p.as_uri() + "?mode=ro&immutable=1"


def env_flag(name: str, default: str = "0") -> str:
    return os.environ.get(name, default)


def guarded_uri(path) -> str:
    """Authorise, THEN build the URI. Order matters.

    R01-A was exactly this: the permission helpers existed but no read path used
    them. Every module that opens a database or a PDF now calls this instead of
    readonly_uri() directly, so a denial happens *before* any file handle exists.

    sources imports config, so the import lives inside the function to avoid a
    cycle.
    """
    from . import sources
    sources.require_path(path, "read_local", "sqlite_open")
    return readonly_uri(path)


def _py():
    return sys.version_info[:3]


def describe() -> dict:
    """Machine-readable environment facts, consumed by doctor/selfcheck."""
    return {
        "repo_root": str(ROOT),
        "app_dir": str(APP_DIR),
        "round_dir": str(ROUND_DIR),
        "w3_versions_db": {"path": str(W3_VERSIONS_DB), "exists": W3_VERSIONS_DB.is_file()},
        "w3_pdf_issue_b": {"path": str(W3_PDF_ISSUE_B), "exists": W3_PDF_ISSUE_B.is_file()},
        "w6_root": {"path": str(W6_ROOT), "exists": W6_ROOT.is_dir()},
        "d003_db": {"path": str(D003_DB), "exists": D003_DB.is_file()},
        "fixtures_dir": {"path": str(FIXTURES), "exists": FIXTURES.is_dir()},
        "python": {"version": "%d.%d.%d" % _py(), "executable": sys.executable},
    }