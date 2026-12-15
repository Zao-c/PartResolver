# -*- coding: utf-8 -*-
"""Case / Observation: the business object behind a maintenance request.

Design notes that matter for the acceptance criteria
----------------------------------------------------
1. A Case owns MANY observations, and observations are APPEND-ONLY revisions.
   "Another process records a new observation revision on the same case" only
   makes sense if revisions never overwrite each other.

2. The authoritative configuration/version is decided by the SERVICE, not by the
   caller. request() accepts what the technician said; binding is resolved and
   stored here.

3. Case status is derived from evidence, never set by hand. The rules live in
   policy.py and call retrieve.evidence_verdict(), so the case cannot claim
   "ready" while the gate says the evidence is not citable.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .config import LEGACY_APP_DIR
from .sqlutil import table_exists

STATES = (
    "CASE_CREATED",
    "EVIDENCE_GATHERING",
    "PART_CANDIDATES",
    "ENGINEERING_CHECK",
    "NEEDS_EVIDENCE",
    "HUMAN_REVIEW",
    "REVIEW_PENDING",
)

CASE_DDL = _SCHEMA = """
CREATE TABLE IF NOT EXISTS maintenance_case (
    case_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    requested_configuration TEXT,
    bound_configuration TEXT,
    requested_version TEXT,
    bound_version TEXT,
    status TEXT NOT NULL,
    case_revision INTEGER NOT NULL DEFAULT 1,
    owner_principal TEXT,
    thread_id TEXT,
    case_origin TEXT,
    pending_configuration TEXT,
    pending_version TEXT,
    asset_id TEXT,
    bound_asset_digest TEXT,
    synthetic INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS observation (
    observation_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    reporter_principal TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    text_raw TEXT NOT NULL,
    parsed_json TEXT,
    missing_fields TEXT,
    status TEXT,
    reasons TEXT,
    check_json TEXT,
    tool_calls TEXT,
    evidence_gate TEXT,
    asset_context_json TEXT,
    synthetic INTEGER NOT NULL DEFAULT 1,
    UNIQUE (case_id, revision)
);
CREATE TABLE IF NOT EXISTS engineering_check (
    check_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    case_revision INTEGER NOT NULL,
    rule_version TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reasons TEXT,
    evidence_digest TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_trace (
    trace_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    step TEXT NOT NULL,
    tool TEXT,
    arguments TEXT,
    ok INTEGER,
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_case ON observation(case_id, revision);
CREATE INDEX IF NOT EXISTS idx_trace_case ON tool_trace(case_id);
-- Review findings REL-01 / REL-03: the audit home page sorts by
-- (updated_at DESC, case_id) and resume looks a case up by thread_id then
-- created_at. Without these the planner answers with "USE TEMP B-TREE FOR
-- ORDER BY" once the table grows past a few thousand rows.
CREATE INDEX IF NOT EXISTS idx_case_updated_id ON maintenance_case(updated_at DESC, case_id);
CREATE INDEX IF NOT EXISTS idx_case_thread_created ON maintenance_case(thread_id, created_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return "%s:%s" % (prefix, uuid.uuid4().hex[:16])


class NotACaseStore(RuntimeError):
    """The target exists but is not a PartResolver case database."""


CASE_TABLES = frozenset({"maintenance_case", "observation", "engineering_check",
                         "tool_trace"})

# The document import tables share the same SQLite file (State.store_path).
# A store created by document_import first therefore legitimately lacks the
# case tables; it must be accepted here so _connect() can add them, instead of
# being rejected as a foreign database (SEC-01: "import a PDF, then create a
# case" returned HTTP 500 forever on a fresh install).
DOCUMENT_TABLES = frozenset({"document_import", "document_import_version",
                            "document_parse_job"})

# Column probes for the document-only shape. A store that has the tables but
# not these columns is some other application's file, not ours.
_DOCUMENT_COLUMN_PROBES = (
    "SELECT document_id, owner, title FROM document_import LIMIT 0",
    "SELECT job_id, version_id, status FROM document_parse_job LIMIT 0",
)


# Public alias so other modules can create the case tables on a bare connection
# without reaching into a private name.
_CASE_DDL = CASE_DDL


def store_path(path=None):
    return (Path(path) if path else LEGACY_APP_DIR / ".runtime" / "cases.sqlite").resolve()


def validate_store_path(path):
    p = store_path(path)
    if not p.exists() or (p.is_file() and p.stat().st_size == 0):
        return
    try:
        with closing(open_store_readonly(p)) as probe:
            existing = {r[0] for r in probe.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            # A store must CONTAIN the case tables. It may also contain later
            # tables (requests, audit); requiring an exact set broke every R04
            # store.
            if CASE_TABLES <= existing:
                probe.execute("SELECT case_id, thread_id, case_revision FROM maintenance_case LIMIT 0")
                probe.execute("SELECT case_id, revision, status FROM observation LIMIT 0")
                return
            # A store built by document_import first is still OUR file: the two
            # modules share State.store_path. Accept it only when the document
            # shape is exactly ours, then let _connect() add CASE_DDL in a
            # transaction. Anything else stays a foreign database.
            if DOCUMENT_TABLES <= existing:
                for sql in _DOCUMENT_COLUMN_PROBES:
                    probe.execute(sql)
                return
    except sqlite3.Error as exc:
        raise NotACaseStore(f"invalid case database: {p}") from exc
    raise NotACaseStore(f"not an R03 case database: {p}")


def _connect(path=None):
    p = store_path(path)
    validate_store_path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(maintenance_case)")}
    obs_columns = {r[1] for r in conn.execute("PRAGMA table_info(observation)")}
    with conn:
        for field in ("pending_configuration", "pending_version", "case_origin",
                      "asset_id", "bound_asset_digest"):
            if field not in columns:
                conn.execute(f"ALTER TABLE maintenance_case ADD COLUMN {field} TEXT")
        if "asset_context_json" not in obs_columns:
            conn.execute("ALTER TABLE observation ADD COLUMN asset_context_json TEXT")
    return conn


def open_store(path=None):
    return _connect(path)


def open_store_readonly(path):
    """Open an existing store WITHOUT creating tables or files.

    Refusal paths use this so a rejected resume leaves the database untouched.
    """
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(str(p))
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ------------------------------------------------------------------ cases
def create_case(conn, requested_configuration=None, requested_version=None,
                owner_principal=None, thread_id=None, case_id=None, case_origin=None,
                asset_id=None):
    cid = case_id or _new_id("CASE")
    stamp = _now()
    conn.execute(
        "INSERT INTO maintenance_case (case_id, created_at, updated_at,"
        " requested_configuration, requested_version, status, case_revision,"
        " owner_principal, thread_id, case_origin, asset_id, synthetic) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
        (cid, stamp, stamp, requested_configuration, requested_version,
         "CASE_CREATED", 0, owner_principal, thread_id, case_origin or uuid.uuid4().hex,
         asset_id),
    )
    conn.commit()
    return cid


def case_by_thread(conn, thread_id):
    if not thread_id:
        return None
    row = conn.execute("SELECT * FROM maintenance_case WHERE thread_id=? "
                       "ORDER BY created_at LIMIT 1", (thread_id,)).fetchone()
    return dict(row) if row else None


def requested_context(row):
    """An outstanding claim is the requested scope, distinct from the trusted binding."""
    row = row or {}
    return {
        "configuration": row.get("pending_configuration") or row.get("bound_configuration") or row.get("requested_configuration"),
        "version": row.get("pending_version") or row.get("bound_version") or row.get("requested_version"),
        "asset_id": row.get("asset_id"),
    }


def recent_threads(path):
    """Return up to two existing threads for implicit CLI selection."""
    path = store_path(path)
    validate_store_path(path)
    if not path.exists() or path.stat().st_size == 0:
        return []
    with closing(open_store_readonly(path)) as conn:
        if not table_exists(conn, "maintenance_case"):
            return []
        return [row["thread_id"] for row in conn.execute(
            "SELECT thread_id FROM maintenance_case WHERE thread_id IS NOT NULL"
            " ORDER BY updated_at DESC LIMIT 2")]


def thread_context(path, thread_id):
    """Read one case and its latest text without creating a store."""
    path = store_path(path)
    if not thread_id or not path.exists() or path.stat().st_size == 0:
        return None
    with closing(open_store_readonly(path)) as conn:
        if not table_exists(conn, "maintenance_case"):
            validate_store_path(path)
            return None
        conn.execute("BEGIN")
        row = case_by_thread(conn, thread_id)
        if row is None:
            return None
        latest = conn.execute(
            "SELECT text_raw FROM observation WHERE case_id=? ORDER BY revision DESC LIMIT 1",
            (row["case_id"],)).fetchone()
        return dict(requested_context(row), text=latest["text_raw"] if latest else "")


def claim_origin(conn, case_id, origin):
    """Bind a legacy Case to a fresh checkpoint once."""
    conn.execute("UPDATE maintenance_case SET case_origin=? WHERE case_id=? AND case_origin IS NULL",
                 (origin, case_id))
    conn.commit()
    return get_case(conn, case_id)["case_origin"] == origin


def set_pending_binding(conn, case_id, requested_configuration=None, requested_version=None, *, revision=None):
    """Record an unverified claim without promoting it to the trusted binding."""
    conn.execute("UPDATE maintenance_case SET pending_configuration=COALESCE(?, pending_configuration),"
                 " pending_version=COALESCE(?, pending_version),"
                 " updated_at=? WHERE case_id=? AND (? IS NULL OR case_revision=?)",
                 (requested_configuration, requested_version, _now(), case_id, revision, revision))
    conn.commit()
    return get_case(conn, case_id)


def set_binding(conn, case_id, bound_configuration=None, bound_version=None,
                asset_id=None, bound_asset_digest=None, *, revision=None):
    conn.execute("UPDATE maintenance_case SET bound_configuration=COALESCE(?, bound_configuration),"
                 " bound_version=COALESCE(?, bound_version),"
                 " pending_configuration=CASE WHEN ? IS NOT NULL THEN NULL ELSE pending_configuration END,"
                 " pending_version=CASE WHEN ? IS NOT NULL THEN NULL ELSE pending_version END,"
                 " asset_id=COALESCE(?, asset_id),"
                 " bound_asset_digest=COALESCE(?, bound_asset_digest),"
                 " updated_at=? WHERE case_id=? "
                 "AND (? IS NULL OR case_revision=?)",
                 (bound_configuration, bound_version, bound_configuration, bound_version,
                  asset_id, bound_asset_digest, _now(), case_id, revision, revision))
    conn.commit()
    return get_case(conn, case_id)


def get_case(conn, case_id):
    row = conn.execute("SELECT * FROM maintenance_case WHERE case_id=?",
                       (case_id,)).fetchone()
    return dict(row) if row else None


def set_status(conn, case_id, status, **fields):
    if status not in STATES:
        raise ValueError("unknown state: %s" % status)
    sets = ["status=?", "updated_at=?"]
    args = [status, _now()]
    for key, value in fields.items():
        if key not in ("bound_configuration", "bound_version", "case_revision"):
            raise ValueError("cannot set field %s" % key)
        sets.append("%s=?" % key)
        args.append(value)
    args.append(case_id)
    conn.execute("UPDATE maintenance_case SET %s WHERE case_id=?" % ", ".join(sets),
                 tuple(args))
    conn.commit()
    return get_case(conn, case_id)


# ------------------------------------------------------------- observations
class RevisionConflict(RuntimeError):
    """Two submissions tried to claim the same revision.

    The UNIQUE(case_id, revision) constraint is the arbiter: the loser is TOLD it
    lost instead of silently overwriting a sibling's observation.
    """


def add_observation(conn, case_id, reporter_principal, text_raw, source_kind="technician_text",
                    parsed=None, missing_fields=None, expected_revision=None):
    """Append a new revision with compare-and-set semantics.

    Revisions are never overwritten. If two submissions race for the same
    revision, exactly one wins and the other gets RevisionConflict.
    """
    row = conn.execute("SELECT MAX(revision) AS r FROM observation WHERE case_id=?",
                       (case_id,)).fetchone()
    current = row["r"] or 0
    revision = int(expected_revision) if expected_revision else current + 1
    if revision <= current:
        raise RevisionConflict(
            "revision %s already taken (current %s)" % (revision, current))
    observation_id = _new_id("OBS")
    try:
        conn.execute(
            "INSERT INTO observation (observation_id, case_id, revision, observed_at,"
            " reporter_principal, source_kind, text_raw, parsed_json, missing_fields,"
            " status, synthetic) VALUES (?,?,?,?,?,?,?,?,?,'EVIDENCE_GATHERING',1)",
            (observation_id, case_id, revision, _now(), reporter_principal, source_kind,
             text_raw, json.dumps(parsed or {}, ensure_ascii=False),
             json.dumps(missing_fields or [], ensure_ascii=False)),
        )
    except sqlite3.IntegrityError:
        conn.rollback()
        raise RevisionConflict("revision %s already exists" % revision)
    conn.execute("UPDATE maintenance_case SET case_revision=?, status='EVIDENCE_GATHERING', updated_at=? "
                 "WHERE case_id=?", (revision, _now(), case_id))
    conn.commit()
    return {"observation_id": observation_id, "revision": revision}


def update_revision(conn, case_id, revision, status=None, reasons=None, check=None,
                    tool_calls=None, evidence_gate=None, asset_context=None, parsed=None):
    """Write the outcome onto THIS revision only.

    The first version left old check/candidates in the graph state, so a failed
    revision still displayed the previous revision's passed check.
    """
    sets = []
    args = []
    if status is not None:
        sets.append("status=?")
        args.append(status)
    if reasons is not None:
        sets.append("reasons=?")
        args.append(json.dumps(reasons, ensure_ascii=False))
    if check is not None:
        sets.append("check_json=?")
        args.append(json.dumps(check, ensure_ascii=False))
    if tool_calls is not None:
        sets.append("tool_calls=?")
        args.append(json.dumps(tool_calls, ensure_ascii=False))
    if evidence_gate is not None:
        sets.append("evidence_gate=?")
        args.append(json.dumps(evidence_gate, ensure_ascii=False))
    if asset_context is not None:
        sets.append("asset_context_json=?")
        args.append(json.dumps(asset_context, ensure_ascii=False))
    if parsed is not None:
        sets.append("parsed_json=?")
        args.append(json.dumps(parsed, ensure_ascii=False))
    if not sets:
        return
    args.extend([case_id, revision])
    conn.execute("UPDATE observation SET %s WHERE case_id=? AND revision=?"
                 % ", ".join(sets), tuple(args))
    if status is not None:
        # Only the CURRENT revision may drive the case summary. A slow revision
        # finishing after a newer one must not roll the case back.
        conn.execute("UPDATE maintenance_case SET status=?, updated_at=? WHERE case_id=? AND case_revision=?",
                     (status, _now(), case_id, revision))
    conn.commit()
    return revision


def observations(conn, case_id):
    rows = conn.execute(
        "SELECT * FROM observation WHERE case_id=? ORDER BY revision", (case_id,)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["parsed"] = json.loads(item.pop("parsed_json") or "{}")
        item["missing_fields"] = json.loads(item.pop("missing_fields") or "[]")
        item["reasons"] = json.loads(item.pop("reasons") or "[]")
        item["check"] = json.loads(item.pop("check_json") or "null")
        item["tool_calls"] = json.loads(item.pop("tool_calls") or "[]")
        item["evidence_gate"] = json.loads(item.pop("evidence_gate") or "null")
        item["asset_context"] = json.loads(item.pop("asset_context_json", None) or "null")
        out.append(item)
    return out


def latest_observation(conn, case_id):
    rows = observations(conn, case_id)
    return rows[-1] if rows else None


# ------------------------------------------------------------------ checks
def record_check(conn, case_id, case_revision, verdict, reasons, evidence_digest=None,
                 rule_version="r03-1"):
    check_id = _new_id("CHK")
    conn.execute(
        "INSERT INTO engineering_check (check_id, case_id, case_revision, rule_version,"
        " verdict, reasons, evidence_digest, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (check_id, case_id, case_revision, rule_version, verdict,
         json.dumps(reasons, ensure_ascii=False), evidence_digest, _now()),
    )
    conn.commit()
    return check_id


def checks(conn, case_id):
    rows = conn.execute(
        "SELECT * FROM engineering_check WHERE case_id=? ORDER BY created_at", (case_id,)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item.pop("reasons") or "[]")
        out.append(item)
    return out


# ------------------------------------------------------------------- trace
def record_trace(conn, case_id, step, tool=None, arguments=None, ok=None, payload=None):
    # created_at has one-second resolution; two steps in the same second would
    # order arbitrarily. seq makes the trace order deterministic.
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM tool_trace WHERE case_id=?",
                       (case_id,)).fetchone()
    conn.execute(
        "INSERT INTO tool_trace (trace_id, case_id, seq, step, tool, arguments, ok, payload,"
        " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (_new_id("TRACE"), case_id, (row["s"] or 0) + 1, step, tool,
         json.dumps(arguments, ensure_ascii=False) if arguments is not None else None,
         None if ok is None else int(bool(ok)),
         json.dumps(payload, ensure_ascii=False) if payload is not None else None,
         _now()),
    )
    conn.commit()


def trace(conn, case_id):
    rows = conn.execute(
        "SELECT * FROM tool_trace WHERE case_id=? ORDER BY seq, trace_id", (case_id,)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["arguments"] = json.loads(item["arguments"]) if item["arguments"] else None
        item["payload"] = json.loads(item["payload"]) if item["payload"] else None
        item["ok"] = None if item["ok"] is None else bool(item["ok"])
        out.append(item)
    return out
