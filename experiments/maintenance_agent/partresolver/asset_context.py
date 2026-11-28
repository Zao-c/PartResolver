# -*- coding: utf-8 -*-
"""R10: Asset-level options, installation baselines, and retrofit histories.

Design goals:
  1. Synthetic asset metadata and retrofit histories live in
     fixtures/asset_bindings.synthetic.json (authorized under SYN:ASSET:BINDINGS@1)
     and can be seeded/updated inside the isolated workbench/case SQLite store.
  2. Read-only queries never mutate the SQLite store (if asset tables do not yet
     exist, read paths inspect the authorized fixture read-only without DDL).
  3. Any missing, unapproved, not-yet-effective, or conflicting retrofit blocks
     into NEEDS_EVIDENCE with explicit reasons and zero writes.
  4. A stable `fact_digest` captures the active installation + retrofit facts for
     the asset so approval and dispatch gates detect asset changes even when the
     PDF document version stays unchanged.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import bom, config, evidence, policy, relations, sources, sqlutil

ASSET_FIXTURE_PATH = config.FIXTURES / "asset_bindings.synthetic.json"

ASSET_DDL = """
CREATE TABLE IF NOT EXISTS asset_registry (
    asset_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    equipment_model TEXT NOT NULL,
    serial_number TEXT,
    base_configuration_id TEXT NOT NULL,
    base_document_version TEXT NOT NULL,
    base_option_code TEXT,
    base_part_number TEXT,
    base_assembly_number TEXT,
    base_bom_position TEXT,
    installed_source_json TEXT NOT NULL,
    synthetic INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS asset_retrofit_record (
    retrofit_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL,
    title TEXT NOT NULL,
    assembly_number TEXT NOT NULL,
    bom_position TEXT NOT NULL,
    from_option_code TEXT,
    to_option_code TEXT NOT NULL,
    from_part_number TEXT,
    target_part_number TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    status TEXT NOT NULL,
    evidence_ref TEXT,
    approved_by TEXT,
    source_kind TEXT NOT NULL,
    note TEXT,
    synthetic INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_retrofit_asset ON asset_retrofit_record(asset_id, effective_from);
-- R10 rework 2 / P1: a retrofit id is a global key and belongs to exactly one
-- asset. Enforcement lives in the database as well as the service, so no code
-- path (including ad-hoc SQL) can silently transfer an existing record.
CREATE TRIGGER IF NOT EXISTS trg_retrofit_owner_immutable
BEFORE UPDATE OF asset_id ON asset_retrofit_record
FOR EACH ROW WHEN NEW.asset_id <> OLD.asset_id
BEGIN
    SELECT RAISE(ABORT, 'retrofit_id ownership is immutable: create a new retrofit id for another asset');
END;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        raise ValueError("timezone required for asset effective timestamp: %r" % value)
    return dt


_OPTION_HEADER_RE = re.compile(
    r"^(?:[0-9]{4}[A-Z]|V[0-9]{3})(?:s*,s*(?:[0-9]{4}[A-Z]|V[0-9]{3}))*$"
)
_PART_TOKEN_RE = re.compile(r"^[0-9]{4,8}-[0-9]{4}$")
_PDF_OPTION_CACHE: Dict[tuple, Dict[str, str]] = {}


def _pdf_path_for_version(version_id: str) -> Path:
    resolved = evidence.resolve_version(version_id)
    sha = evidence.version_sha(resolved)
    candidates = [
        (config.W3_PDF_ISSUE_B, "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"),
        (config.ROOT / "data" / "private" / "tetrapak" / "raw" / "TP-A1-SPC-85603-0106.pdf",
         "5360c5c1f26c80c2ad57d800e5ceb21b5cdd2893648bd80726dc320e0eea0831"),
    ]
    for path, known_sha in candidates:
        if sha and known_sha == sha:
            return path
    raise ValueError("no PDF path registered for version %s" % resolved)


def pdf_option_parts_for_slot(
    version: Optional[str],
    assembly_number: str,
    bom_position: str,
    pdf_page: int,
) -> Dict[str, str]:
    """Read authorized original PDF BOM page to map option_code -> part_number."""
    resolved_version = evidence.resolve_version(version)
    key = (resolved_version, str(assembly_number), str(bom_position), int(pdf_page))
    if key in _PDF_OPTION_CACHE:
        return dict(_PDF_OPTION_CACHE[key])
    pdf_path = _pdf_path_for_version(resolved_version)
    sources.require_path(pdf_path, "read_local", "asset_option_verify")
    import fitz
    with fitz.open(str(pdf_path)) as doc:
        lines = [ln.strip() for ln in doc[int(pdf_page) - 1].get_text().splitlines() if ln.strip()]
    current_opts: Optional[List[str]] = None
    mapping: Dict[str, str] = {}
    target_pos = str(bom_position).strip()
    for i, ln in enumerate(lines):
        if ln == "Common Parts":
            break
        if _OPTION_HEADER_RE.match(ln):
            current_opts = [x.strip() for x in ln.split(",")]
            continue
        if current_opts and ln == target_pos and i + 1 < len(lines) and _PART_TOKEN_RE.match(lines[i + 1]):
            pn = lines[i + 1]
            for opt in current_opts:
                mapping[opt] = pn
    _PDF_OPTION_CACHE[key] = mapping
    return dict(mapping)


def verify_option_binding(
    *,
    version: Optional[str],
    configuration_id: str,
    assembly_number: str,
    bom_position: str,
    option_code: Optional[str],
    part_number: str,
) -> Dict[str, Any]:
    """Verify that option_code, part_number, assembly, position, version, and configuration
    all refer to the SAME real BOM row in the authorized manual.
    """
    resolved_version = evidence.resolve_version(version)
    cfg_check = relations.version_for_configuration(configuration_id, resolved_version)
    if not cfg_check.get("known"):
        raise ValueError(
            "configuration %s is absent from version %s" % (configuration_id, resolved_version)
        )
    rows = [
        r
        for r in bom.records_by_part(part_number, resolved_version, configuration_id)
        if str(r.get("assembly_number")) == str(assembly_number)
        and str(r.get("bom_position")) == str(bom_position)
    ]
    if len(rows) != 1:
        raise ValueError(
            "part %s at assembly %s pos %s config %s in version %s resolved %d rows (expected 1)"
            % (part_number, assembly_number, bom_position, configuration_id, resolved_version, len(rows))
        )
    row = rows[0]
    if option_code:
        # R10 rework 2 / P0: an EMPTY option map used to mean "no annotation found,
        # so skip the check". That let a plain Common-Parts row (e.g. the LID at
        # pos 020) be registered as an installed 0200S option. The original manual
        # evidence must NAME this option code at this slot; otherwise the change is
        # refused. (A genuinely common part can still be searched and ordered
        # normally -- it simply cannot carry an option code it has no evidence for.)
        opt_map = pdf_option_parts_for_slot(
            resolved_version, assembly_number, bom_position, int(row["pdf_page"])
        )
        expected_part = opt_map.get(str(option_code).strip())
        if expected_part is None:
            raise ValueError(
                "option_code %r has no original-manual annotation for assembly %s pos %s "
                "(PDF page %s, options found: %s); a row without option evidence cannot "
                "be registered as that option"
                % (option_code, assembly_number, bom_position, row["pdf_page"],
                   sorted(opt_map) or "none")
            )
        if str(expected_part) != str(part_number):
            raise ValueError(
                "option_code %s maps to %s on PDF page %s, contradicting target_part_number %s"
                % (option_code, expected_part, row["pdf_page"], part_number)
            )
    return row


def load_fixture() -> Dict[str, Any]:
    sources.require_path(ASSET_FIXTURE_PATH, "read_local", "asset_bindings")
    data = json.loads(ASSET_FIXTURE_PATH.read_text(encoding="utf-8"))
    data["_synthetic"] = True
    return data


def _has_asset_tables(conn) -> bool:
    if conn is None:
        return False
    rows = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('asset_registry', 'asset_retrofit_record')"
        ).fetchall()
    }
    return {"asset_registry", "asset_retrofit_record"} <= rows


def ensure(conn, *, seed: bool = True):
    sqlutil.require_row_factory(conn)
    conn.executescript(ASSET_DDL)
    if seed:
        seed_if_empty(conn)
    return conn


def seed_if_empty(conn) -> bool:
    sqlutil.require_row_factory(conn)
    count = conn.execute("SELECT COUNT(*) FROM asset_registry").fetchone()[0]
    if count > 0:
        return False
    fx = load_fixture()
    now = _now()
    for asset in fx.get("assets") or []:
        conn.execute(
            "INSERT INTO asset_registry ("
            " asset_id, display_name, equipment_model, serial_number,"
            " base_configuration_id, base_document_version, base_option_code,"
            " base_part_number, base_assembly_number, base_bom_position,"
            " installed_source_json, synthetic, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)",
            (
                asset["asset_id"],
                asset["display_name"],
                asset.get("equipment_model") or "A1",
                asset.get("serial_number"),
                asset["base_configuration_id"],
                asset.get("base_document_version") or "issue-B",
                asset.get("base_option_code"),
                asset.get("base_part_number"),
                asset.get("base_assembly_number"),
                asset.get("base_bom_position"),
                json.dumps(asset.get("installed_source") or {}, ensure_ascii=False),
                now,
            ),
        )
        for rf in asset.get("retrofits") or []:
            conn.execute(
                "INSERT INTO asset_retrofit_record ("
                " retrofit_id, asset_id, title, assembly_number, bom_position,"
                " from_option_code, to_option_code, from_part_number, target_part_number,"
                " effective_from, effective_to, status, evidence_ref, approved_by,"
                " source_kind, note, synthetic, created_at, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (
                    rf["retrofit_id"],
                    asset["asset_id"],
                    rf["title"],
                    rf["assembly_number"],
                    rf["bom_position"],
                    rf.get("from_option_code"),
                    rf["to_option_code"],
                    rf.get("from_part_number"),
                    rf["target_part_number"],
                    rf["effective_from"],
                    rf.get("effective_to"),
                    rf["status"],
                    rf.get("evidence_ref"),
                    rf.get("approved_by"),
                    rf.get("source_kind") or "synthetic_retrofit_record",
                    rf.get("note"),
                    now,
                    now,
                ),
            )
    conn.commit()
    return True


def _row_to_asset(row, retrofits: List[Dict[str, Any]]) -> Dict[str, Any]:
    item = dict(row)
    item["installed_source"] = json.loads(item.pop("installed_source_json") or "{}")
    item["synthetic"] = bool(item.get("synthetic", 1))
    item["retrofits"] = retrofits
    return item


def list_assets(conn=None) -> List[Dict[str, Any]]:
    if _has_asset_tables(conn):
        rows = conn.execute("SELECT * FROM asset_registry ORDER BY asset_id").fetchall()
        rf_rows = conn.execute(
            "SELECT * FROM asset_retrofit_record ORDER BY asset_id, effective_from, retrofit_id"
        ).fetchall()
        by_asset: Dict[str, List[Dict[str, Any]]] = {}
        for r in rf_rows:
            d = dict(r)
            d["synthetic"] = bool(d.get("synthetic", 1))
            by_asset.setdefault(d["asset_id"], []).append(d)
        return [_row_to_asset(r, by_asset.get(r["asset_id"], [])) for r in rows]
    fx = load_fixture()
    return list(fx.get("assets") or [])


def get_asset(conn, asset_id: str) -> Optional[Dict[str, Any]]:
    aid = str(asset_id or "").strip()
    if not aid:
        return None
    if _has_asset_tables(conn):
        row = conn.execute("SELECT * FROM asset_registry WHERE asset_id=?", (aid,)).fetchone()
        if row is None:
            return None
        rfs = [
            dict(r, synthetic=bool(r["synthetic"]))
            for r in conn.execute(
                "SELECT * FROM asset_retrofit_record WHERE asset_id=? ORDER BY effective_from, retrofit_id",
                (aid,),
            ).fetchall()
        ]
        return _row_to_asset(row, rfs)
    fx = load_fixture()
    for asset in fx.get("assets") or []:
        if asset["asset_id"] == aid:
            return dict(asset)
    return None


def match_option_rule(text: str) -> Optional[Dict[str, Any]]:
    """Whether the maintenance description asks about a multi-option assembly."""
    raw = str(text or "").strip()
    if not raw:
        return None
    upper = raw.upper()
    fx = load_fixture()
    for rule in fx.get("rules") or []:
        if any(cue.upper() in upper for cue in (rule.get("query_cues") or [])):
            return dict(rule)
    return None


def fact_digest(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_asset_context(
    conn,
    asset_id: Optional[str],
    *,
    query_text: str = "",
    version: Optional[str] = None,
    when: Optional[str] = None,
    require_asset: bool = False,
) -> Dict[str, Any]:
    """Resolve current effective asset option, BOM target, and blocking checks."""
    aid = str(asset_id or "").strip()
    matched_rule = match_option_rule(query_text)

    if not aid:
        if require_asset or matched_rule is not None:
            available = [
                {
                    "asset_id": a["asset_id"],
                    "display_name": a["display_name"],
                    "equipment_model": a.get("equipment_model"),
                }
                for a in list_assets(conn)
            ]
            return {
                "applicable": True,
                "status": "needs_evidence",
                "code": "asset_id_required",
                "message": "该维修查询涉及同型号多装机选件，必须先指定资产编号",
                "missing_fields": ["asset_id"],
                "rule": matched_rule,
                "available_assets": available,
                "synthetic": True,
            }
        return {"applicable": False, "status": "not_applicable"}

    asset = get_asset(conn, aid)
    if asset is None:
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": "unknown_asset_id",
            "message": "未知资产编号 %s，无法确认装机与改装履历" % aid,
            "asset_id": aid,
            "missing_fields": ["valid_asset_id"],
            "synthetic": True,
        }

    resolved_version = evidence.resolve_version(version or asset.get("base_document_version"))
    cfg_id = asset["base_configuration_id"]
    cfg_check = relations.version_for_configuration(cfg_id, resolved_version)
    if not cfg_check.get("known"):
        return {
            "applicable": True,
            "status": "blocked",
            "code": "asset_configuration_absent_from_version",
            "message": "资产 %s 绑定的配置 %s 不在版次 %s 内" % (aid, cfg_id, resolved_version),
            "asset_id": aid,
            "configuration_id": cfg_id,
            "document_version_id": resolved_version,
            "synthetic": True,
        }

    installed_source = asset.get("installed_source") or {}
    if not installed_source.get("doc_ref") or installed_source.get("status") != "verified":
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": "asset_installation_evidence_missing",
            "message": "资产 %s 缺少已核验的原装装机基线记录" % aid,
            "asset_id": aid,
            "missing_fields": ["installed_source"],
            "synthetic": True,
        }

    moment = _parse_iso(when) if when else datetime.now(timezone.utc)
    retrofits = list(asset.get("retrofits") or [])

    # Check any pending/incomplete/unapproved retrofit first so missing evidence
    # is surfaced explicitly rather than silently falling back to base parts.
    blocking_issues = []
    active_hits = []
    for rf in retrofits:
        st = str(rf.get("status") or "").strip().lower()
        if st in ("superseded", "revoked"):
            continue
        start = _parse_iso(rf.get("effective_from"))
        end = _parse_iso(rf.get("effective_to")) if rf.get("effective_to") else None
        if start and end and end <= start:
            blocking_issues.append(
                {
                    "code": "retrofit_invalid_window",
                    "retrofit_id": rf.get("retrofit_id"),
                    "effective_from": rf.get("effective_from"),
                    "effective_to": rf.get("effective_to"),
                    "missing": ["valid_effective_window"],
                }
            )
            continue
        if st == "pending_evidence":
            missing = []
            if not rf.get("evidence_ref"):
                missing.append("retrofit_evidence_ref")
            if not rf.get("approved_by"):
                missing.append("retrofit_approved_by")
            if start and moment < start:
                missing.append("retrofit_not_effective_yet")
            blocking_issues.append(
                {
                    "code": "retrofit_evidence_missing" if not rf.get("evidence_ref") else (
                        "retrofit_not_approved" if not rf.get("approved_by") else "retrofit_not_effective_yet"
                    ),
                    "retrofit_id": rf.get("retrofit_id"),
                    "title": rf.get("title"),
                    "effective_from": rf.get("effective_from"),
                    "missing": missing or ["retrofit_activation"],
                }
            )
            continue
        if st != "active":
            blocking_issues.append(
                {
                    "code": "retrofit_status_invalid",
                    "retrofit_id": rf.get("retrofit_id"),
                    "status": st,
                }
            )
            continue
        if not rf.get("evidence_ref"):
            blocking_issues.append(
                {
                    "code": "retrofit_evidence_missing",
                    "retrofit_id": rf.get("retrofit_id"),
                    "missing": ["retrofit_evidence_ref"],
                }
            )
            continue
        if not rf.get("approved_by"):
            blocking_issues.append(
                {
                    "code": "retrofit_not_approved",
                    "retrofit_id": rf.get("retrofit_id"),
                    "missing": ["retrofit_approved_by"],
                }
            )
            continue
        if start and start <= moment and (end is None or moment < end):
            active_hits.append(rf)
        elif start and moment < start:
            # An approved retrofit scheduled for the future is not active yet; if
            # the asset has no other active retrofit, the user shouldn't silently
            # assume the future retrofit already happened unless confirmed.
            # Wait: check whether this asset was explicitly marked pending vs future.
            blocking_issues.append(
                {
                    "code": "retrofit_not_effective_yet",
                    "retrofit_id": rf.get("retrofit_id"),
                    "effective_from": rf.get("effective_from"),
                    "evaluated_at": moment.isoformat(),
                }
            )

    if len(active_hits) > 1:
        # Check conflict using the same time-window invariant as relations.binding_at
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": "retrofit_binding_conflict",
            "message": "资产 %s 在当前时刻存在多条同时生效的改装记录，无法唯一选件" % aid,
            "asset_id": aid,
            "conflicting_retrofits": [r["retrofit_id"] for r in active_hits],
            "synthetic": True,
        }

    if blocking_issues:
        first = blocking_issues[0]
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": first["code"],
            "message": "资产 %s 存在未补证或未生效的改装记录（%s）" % (aid, first.get("retrofit_id") or ""),
            "asset_id": aid,
            "blocking_issues": blocking_issues,
            "missing_fields": first.get("missing") or [first["code"]],
            "synthetic": True,
        }

    active_rf = active_hits[0] if active_hits else None
    effective_assembly = (
        active_rf["assembly_number"] if active_rf else asset.get("base_assembly_number")
    )
    effective_position = (
        active_rf["bom_position"] if active_rf else asset.get("base_bom_position")
    )
    effective_option = (
        active_rf["to_option_code"] if active_rf else asset.get("base_option_code")
    )
    effective_part = (
        active_rf["target_part_number"] if active_rf else asset.get("base_part_number")
    )

    # Resolve the real W3 BOM occurrence for the effective part so the evidence
    # chain stays grounded in the authorized manual.
    bom_matches = bom.records_by_part(effective_part, resolved_version, cfg_id)
    if effective_assembly:
        bom_matches = [
            r for r in bom_matches if str(r.get("assembly_number")) == str(effective_assembly)
        ]
    if effective_position:
        bom_matches = [
            r for r in bom_matches if str(r.get("bom_position")) == str(effective_position)
        ]
    if len(bom_matches) != 1:
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": "asset_bom_target_unresolved",
            "message": "资产 %s 对应的装机料号 %s 在手册版次 %s 中无法唯一定位"
            % (aid, effective_part, resolved_version),
            "asset_id": aid,
            "effective_part_number": effective_part,
            "matched_rows": len(bom_matches),
            "synthetic": True,
        }
    target_row = bom_matches[0]
    try:
        verify_option_binding(
            version=resolved_version,
            configuration_id=cfg_id,
            assembly_number=effective_assembly,
            bom_position=effective_position,
            option_code=effective_option,
            part_number=effective_part,
        )
    except ValueError as exc:
        return {
            "applicable": True,
            "status": "needs_evidence",
            "code": "asset_option_part_mismatch",
            "message": "资产 %s 的选件代号 %s 与目标料号 %s 不一致：%s"
            % (aid, effective_option, effective_part, exc),
            "asset_id": aid,
            "effective_option_code": effective_option,
            "effective_part_number": effective_part,
            "synthetic": True,
        }

    # Collect sibling rows at the same assembly + position that were excluded by
    # this asset's active installation/retrofit state, so UI & trace can explain why.
    siblings = [
        r
        for r in bom.records_by_assembly(effective_assembly, resolved_version)
        if str(r.get("bom_position")) == str(effective_position)
        and str(r.get("occurrence_id")) != str(target_row.get("occurrence_id"))
    ]
    excluded = [
        {
            "part_number": s.get("part_number"),
            "occurrence_id": s.get("occurrence_id"),
            "reason": (
                "已被改装记录 %s（%s -> %s）替代"
                % (active_rf["retrofit_id"], active_rf.get("from_option_code"), effective_option)
                if active_rf and s.get("part_number") == active_rf.get("from_part_number")
                else "不匹配当前资产有效装机选件 %s" % effective_option
            ),
        }
        for s in siblings
    ]

    basis_kind = "retrofit" if active_rf else "installed_baseline"
    basis_id = active_rf["retrofit_id"] if active_rf else installed_source.get("doc_ref")
    basis_summary = (
        "改装记录 %s（%s，依据 %s，%s 生效）：由原装 %s（%s）变更为 %s（%s）"
        % (
            active_rf["retrofit_id"],
            active_rf["title"],
            active_rf["evidence_ref"],
            active_rf["effective_from"],
            active_rf.get("from_option_code") or asset.get("base_option_code"),
            active_rf.get("from_part_number") or asset.get("base_part_number"),
            effective_option,
            effective_part,
        )
        if active_rf
        else "原装装机基线（%s，%s 生效）：保持 %s 选件（%s）"
        % (
            installed_source.get("doc_ref"),
            installed_source.get("effective_from"),
            effective_option,
            effective_part,
        )
    )

    fact_payload = {
        "asset_id": aid,
        "equipment_model": asset.get("equipment_model"),
        "configuration_id": cfg_id,
        "document_version_id": resolved_version,
        "installed_doc_ref": installed_source.get("doc_ref"),
        "installed_effective_from": installed_source.get("effective_from"),
        "active_retrofit_id": active_rf["retrofit_id"] if active_rf else None,
        "active_retrofit_evidence": active_rf.get("evidence_ref") if active_rf else None,
        "active_retrofit_effective_from": active_rf.get("effective_from") if active_rf else None,
        "effective_option_code": effective_option,
        "effective_part_number": effective_part,
        "effective_assembly_number": effective_assembly,
        "effective_bom_position": effective_position,
        "occurrence_id": target_row.get("occurrence_id"),
    }

    return {
        "applicable": True,
        "status": "ok",
        "asset_id": aid,
        "display_name": asset.get("display_name"),
        "equipment_model": asset.get("equipment_model"),
        "serial_number": asset.get("serial_number"),
        "configuration_id": cfg_id,
        "document_version_id": resolved_version,
        "basis_kind": basis_kind,
        "basis_id": basis_id,
        "basis_summary": basis_summary,
        "installed_source": installed_source,
        "active_retrofit": active_rf,
        "retrofits": retrofits,
        "effective_option_code": effective_option,
        "effective_part_number": effective_part,
        "effective_assembly_number": effective_assembly,
        "effective_bom_position": effective_position,
        "target_record": target_row,
        "excluded_options": excluded,
        "rule": matched_rule,
        "fact_digest": fact_digest(fact_payload),
        "fact_payload": fact_payload,
        "evaluated_at": moment.isoformat(),
        "synthetic": True,
    }


def upsert_retrofit(
    conn,
    *,
    asset_id: str,
    retrofit_id: str,
    title: str,
    assembly_number: str = "2523930-0100",
    bom_position: str = "130",
    from_option_code: Optional[str] = None,
    to_option_code: str,
    from_part_number: Optional[str] = None,
    target_part_number: str,
    effective_from: Optional[str] = None,
    effective_to: Optional[str] = None,
    status: str = "active",
    evidence_ref: Optional[str] = None,
    approved_by: Optional[str] = None,
    note: Optional[str] = None,
    principal_id: str = "eng:demo",
) -> Dict[str, Any]:
    """Create or update a synthetic retrofit record for an asset."""
    policy.require(principal_id, "case:bind_configuration")
    ensure(conn, seed=True)
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KeyError("unknown asset_id: %s" % asset_id)
    now = _now()
    eff_from = effective_from or now
    dt_from = _parse_iso(eff_from)
    dt_to = _parse_iso(effective_to) if effective_to else None
    if dt_to is not None and dt_to <= dt_from:
        raise ValueError(
            "invalid effective window: effective_to (%s) must be strictly after effective_from (%s)"
            % (effective_to, eff_from)
        )

    # R10 rework 2 / P1: retrofit_id is a GLOBAL key, so the row it names belongs to
    # exactly one asset. Claiming another asset's id must be refused BEFORE anything
    # is written (the old code moved asset_id, silently stripping the original owner
    # of its effective fact -- and even superseded the caller's own records first).
    existing = conn.execute(
        "SELECT retrofit_id, asset_id FROM asset_retrofit_record WHERE retrofit_id=?",
        (retrofit_id,),
    ).fetchone()
    if existing is not None and str(existing["asset_id"]) != str(asset_id):
        raise ValueError(
            "retrofit_id %s already belongs to asset %s; refusing to move it to asset %s "
            "(use a new retrofit id for a new asset)"
            % (retrofit_id, existing["asset_id"], asset_id)
        )

    # Verify the target BOM row AND option-code <-> part-number consistency BEFORE any write.
    verify_option_binding(
        version=asset.get("base_document_version") or "issue-B",
        configuration_id=asset["base_configuration_id"],
        assembly_number=assembly_number,
        bom_position=bom_position,
        option_code=to_option_code,
        part_number=target_part_number,
    )

    if status == "active":
        if not evidence_ref:
            raise ValueError("active retrofit requires evidence_ref")
        if not approved_by:
            raise ValueError("active retrofit requires approved_by")
        policy.require(approved_by, "check:approve")
        # Supersede previously active retrofits on the same assembly+position
        # only AFTER all validation passes.
        conn.execute(
            "UPDATE asset_retrofit_record SET status='superseded', effective_to=?, updated_at=? "
            "WHERE asset_id=? AND assembly_number=? AND bom_position=? AND status='active' AND retrofit_id!=?",
            (eff_from, now, asset_id, assembly_number, bom_position, retrofit_id),
        )

    if existing is not None:
        # Ownership is immutable: asset_id is deliberately NOT in the SET list.
        conn.execute(
            "UPDATE asset_retrofit_record SET title=?, assembly_number=?, bom_position=?,"
            " from_option_code=?, to_option_code=?, from_part_number=?, target_part_number=?,"
            " effective_from=?, effective_to=?, status=?, evidence_ref=?, approved_by=?,"
            " note=?, updated_at=? WHERE retrofit_id=? AND asset_id=?",
            (
                title,
                assembly_number,
                bom_position,
                from_option_code,
                to_option_code,
                from_part_number,
                target_part_number,
                eff_from,
                effective_to,
                status,
                evidence_ref,
                approved_by,
                note,
                now,
                retrofit_id,
                asset_id,
            ),
        )
    else:
        conn.execute(
            "INSERT INTO asset_retrofit_record ("
            " retrofit_id, asset_id, title, assembly_number, bom_position,"
            " from_option_code, to_option_code, from_part_number, target_part_number,"
            " effective_from, effective_to, status, evidence_ref, approved_by,"
            " source_kind, note, synthetic, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,1,?,?)",
            (
                retrofit_id,
                asset_id,
                title,
                assembly_number,
                bom_position,
                from_option_code,
                to_option_code,
                from_part_number,
                target_part_number,
                eff_from,
                effective_to,
                status,
                evidence_ref,
                approved_by,
                "synthetic_retrofit_record",
                note,
                now,
                now,
            ),
        )
    conn.commit()
    return resolve_asset_context(conn, asset_id)


def update_installed_baseline(
    conn,
    *,
    asset_id: str,
    option_code: str,
    part_number: str,
    assembly_number: str = "2523930-0100",
    bom_position: str = "130",
    doc_ref: str,
    note: Optional[str] = None,
    principal_id: str = "eng:demo",
) -> Dict[str, Any]:
    """Update an asset's installed baseline directly (for approval-invalidation tests)."""
    policy.require(principal_id, "case:bind_configuration")
    ensure(conn, seed=True)
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KeyError("unknown asset_id: %s" % asset_id)
    verify_option_binding(
        version=asset.get("base_document_version") or "issue-B",
        configuration_id=asset["base_configuration_id"],
        assembly_number=assembly_number,
        bom_position=bom_position,
        option_code=option_code,
        part_number=part_number,
    )
    now = _now()
    src = {
        "source_id": "SYN:ASSET:BINDINGS@1",
        "doc_ref": doc_ref,
        "effective_from": now,
        "status": "verified",
        "note": note or ("装机基线变更为 %s (%s)" % (option_code, part_number)),
    }
    conn.execute(
        "UPDATE asset_registry SET base_option_code=?, base_part_number=?,"
        " base_assembly_number=?, base_bom_position=?, installed_source_json=?, updated_at=?"
        " WHERE asset_id=?",
        (
            option_code,
            part_number,
            assembly_number,
            bom_position,
            json.dumps(src, ensure_ascii=False),
            now,
            asset_id,
        ),
    )
    conn.commit()
    return resolve_asset_context(conn, asset_id)
