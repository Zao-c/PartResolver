# -*- coding: utf-8 -*-
"""Self-check: the one command that answers "is this machine ready?".

Design rule: a check is either PASS, FAIL or UNVERIFIED. UNVERIFIED is used for
things this machine genuinely cannot prove (no PostgreSQL, no network). It is
never quietly upgraded to PASS -- that is how an environment claim turns into a
false statement in a report.
"""
from __future__ import annotations

import importlib
import shutil
import socket
import sqlite3

from . import config, sources

PASS = "PASS"
FAIL = "FAIL"
UNVERIFIED = "UNVERIFIED"


def _check(name, status, detail, **extra):
    row = {"check": name, "status": status, "detail": detail}
    row.update(extra)
    return row


def check_python():
    import sys
    ver = sys.version_info
    if ver < (3, 9):
        return _check("python_version", FAIL, "Python >= 3.9 required, found %s" % (ver,))
    return _check("python_version", PASS, "Python %d.%d.%d at %s" % (ver[0], ver[1], ver[2], sys.executable),
                  interpreter=sys.executable)


def check_assets():
    rows = []
    registry = sources.load_registry()
    # R01-A: hashing a file IS reading it. Gate first, or a denied PDF still gets
    # opened for a checksum. The acceptance probe caught exactly this.
    try:
        sources.require_path(config.W3_PDF_ISSUE_B, "read_local", "selfcheck_sha256")
    except sources.SourceNotAuthorized as exc:
        rows.append(_check("issue_b_pdf_sha256", FAIL,
                           "denied by the source gate: %s" % str(exc)[:80]))
    else:
        in_match = sources.check_integrity(registry, "DOC:TP-A1-SPC-85603-0106:issue-B")
        status = PASS if in_match.get("match") else FAIL
        rows.append(_check("issue_b_pdf_sha256", status,
                           "registry hash matches file" if in_match.get("match") else str(in_match),
                           expected="a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0",
                           actual=in_match.get("actual")))
    rows.append(_check("w3_versions_db_present", PASS if config.W3_VERSIONS_DB.is_file() else FAIL,
                       str(config.W3_VERSIONS_DB)))
    rows.append(_check("d003_catalogue_present", PASS if config.D003_DB.is_file() else FAIL,
                       str(config.D003_DB)))
    p2003 = config.ROOT / "data/private/tetrapak/raw/TP-A1-SPC-85603-0106.pdf"
    rows.append(_check("2003_pdf_present", PASS if p2003.is_file() else UNVERIFIED, str(p2003)))
    return rows


def check_readonly_open():
    try:
        # R01-A: a denied database must fail the check, not silently open it.
        conn = sqlite3.connect(config.guarded_uri(config.W3_VERSIONS_DB), uri=True)
        try:
            n = conn.execute("SELECT COUNT(*) FROM source_document_version").fetchone()[0]
        finally:
            conn.close()
        if n != 2:
            return _check("w3_readonly_open", FAIL, "expected 2 document versions, found %d" % n)
        return _check("w3_readonly_open", PASS, "opened immutable, %d versions" % n, versions=n)
    except sources.SourceNotAuthorized as exc:
        return _check("w3_readonly_open", FAIL,
                      "denied by the source gate: %s" % str(exc)[:80])
    except Exception as exc:  # pragma: no cover - defensive
        return _check("w3_readonly_open", FAIL, repr(exc))


def check_wal_side_files():
    """A read must not leave -wal / -shm files next to a frozen database."""
    strays = []
    for suffix in ("-wal", "-shm", "-journal"):
        p = config.W3_VERSIONS_DB.with_name(config.W3_VERSIONS_DB.name + suffix)
        if p.exists():
            strays.append(str(p))
    if strays:
        return _check("no_wal_side_files", FAIL, "side files exist: %s" % strays)
    return _check("no_wal_side_files", PASS, "no -wal/-shm/-journal beside w3_versions.sqlite")


def check_optional_deps():
    names = ["langgraph", "langgraph.checkpoint.sqlite", "fitz", "psycopg", "pytest"]
    rows = []
    for name in names:
        try:
            mod = importlib.import_module(name)
            rows.append(_check("dep:" + name, PASS, getattr(mod, "__version__", "imported")))
        except Exception:
            level = UNVERIFIED if name in ("psycopg", "pytest") else FAIL
            rows.append(_check("dep:" + name, level, "not importable on this interpreter"))
    return rows


def check_postgres():
    host, port = "127.0.0.1", 5432
    sock = socket.socket()
    sock.settimeout(0.5)
    try:
        sock.connect((host, port))
        return _check("postgres_reachable", PASS, "%s:%d accepted a TCP connection" % (host, port))
    except OSError:
        return _check("postgres_reachable", UNVERIFIED,
                      "no server on %s:%d; PostgreSQL-backed Case/persistence is OUT OF SCOPE for R01" % (host, port))
    finally:
        sock.close()


def check_cli():
    exe = shutil.which("psql")
    if exe:
        return _check("psql_cli", PASS, exe)
    return _check("psql_cli", UNVERIFIED, "psql not on PATH")


def check_authorization(registry=None):
    reg = registry or sources.load_registry()
    rows = []
    for item in reg.get("entries") or []:
        if item.get("kind") == "authorization_gap":
            rows.append(_check("auth:" + item["source_id"], UNVERIFIED,
                               "authorization gap recorded; scenario stays BLOCKED"))
    pending = [it["source_id"] for it in reg.get("entries") or []
               if (it.get("permissions") or {}).get("model_processing") in ("pending", "denied")]
    rows.append(_check("model_processing_policy", PASS if pending else UNVERIFIED,
                       "%d sources are NOT cleared for remote model processing" % len(pending),
                       blocked_for_model=pending))
    return rows



def check_r02_modules():
    """P2-2: doctor used to check only R01 pieces; retrieval was unverified."""
    rows = []
    try:
        from . import relations
        confs = relations.configurations("issue-B")
        rows.append(_check("r02:relations", PASS if confs else FAIL,
                           "configurations in issue-B: %s" % confs))
    except Exception as exc:
        rows.append(_check("r02:relations", FAIL, repr(exc)))
    try:
        from . import retrieve
        got = retrieve.search("495765-0000", "issue-B", configuration="630451-0200")
        ok = got["status"] == "answer" and got["candidates"]
        rows.append(_check("r02:retrieve", PASS if ok else FAIL,
                           "probe query status=%s candidates=%d"
                           % (got["status"], len(got["candidates"]))))
    except Exception as exc:
        rows.append(_check("r02:retrieve", FAIL, repr(exc)))
    try:
        from . import replay
        got = replay.replay_occurrence("495765-0000", "issue-B")
        ok = got["status"] == "ok" and got["all_checks_passed"]
        rows.append(_check("r02:replay", PASS if ok else FAIL,
                           "replay status=%s checks=%s"
                           % (got["status"], got.get("checks"))))
    except Exception as exc:
        rows.append(_check("r02:replay", FAIL, repr(exc)))
    return rows


def check_read_gate():
    """R01-A: every registered source must have a consistent gate verdict."""
    from . import sources
    try:
        rows = sources.gate_report()
    except Exception as exc:
        return [_check("read_gate", FAIL, repr(exc))]
    bad = [r for r in rows if not r["consistent"]]
    return [_check("read_gate", PASS if not bad else FAIL,
                   "%d sources, %d inconsistent" % (len(rows), len(bad)),
                   inconsistent=[r["source_id"] for r in bad])]


def run_all() -> dict:
    registry = sources.load_registry()
    checks = []
    checks.append(check_python())
    checks.extend(check_assets())
    checks.append(check_readonly_open())
    checks.append(check_wal_side_files())
    checks.extend(check_optional_deps())
    checks.append(check_postgres())
    checks.append(check_cli())
    checks.extend(check_authorization(registry))
    checks.extend(check_read_gate())
    checks.extend(check_r02_modules())

    counts = {PASS: 0, FAIL: 0, UNVERIFIED: 0}
    for row in checks:
        counts[row["status"]] += 1
    return {
        "app": "partresolver-maintenance-agent",
        "version": "0.1.0-r01",
        "round": "R01",
        "checks": checks,
        "summary": counts,
        "verdict": "READY" if counts[FAIL] == 0 else "NOT_READY",
        "environment": config.describe(),
    }