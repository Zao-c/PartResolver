# -*- coding: utf-8 -*-
"""HTTP-facing entry point for POST /api/audit/excel-bom.

Design rule (same as adapters.py, deliberately)
----------------------------------------------
This module adds NO business rule. Every decision about whether a part exists,
which issue is current and what the BOM quantity is still lives in
partresolver.cross_doc_audit, which read the frozen library. What this file adds
is only the transport shape:

    body  (JSON mapping or None) + upload bytes
      -> {ok: True, result: {...}}  or  a WorkbenchRefused it raises

It is a pure function on purpose. server.py is not touched by this module:
the coordinator wires it in, and an acceptance probe can call it directly with
a fake store. Nothing here opens a socket, writes a file, or approves anything.

Two input forms, one code path
------------------------------
    {"path": "backend/evaluation/fixtures/p2_procurement_audit.xlsx"}
    upload_bytes=<the .xlsx bytes>          (multipart handled by the caller)

The path form is confined to the repository: a body may not name a file
outside the checkout, and a symlink escape is refused after resolution. The
upload form is size-capped before a workbook parser ever sees the bytes.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]

from partresolver import audit_scope, config, sources, synthetic_catalogue  # noqa: E402
from partresolver import cross_doc_audit as audit  # noqa: E402
from runtime import observability  # noqa: E402
from .adapters import WorkbenchRefused  # noqa: E402

ALLOWED_SUFFIXES = (".xlsx", ".xlsm")
# An audit only READS the frozen catalogue, so the caller needs the read
# authority, not the technician's case-creation rights.
DEFAULT_PRINCIPAL = "auditor:demo"
REQUIRED_PERMISSION = "case:read"


def _repo_root():
    return Path(config.repo_root()).resolve()


def _resolve_workbook_path(raw):
    """Repository-confined path lookup for the 'path' input form.

    The body is untrusted. A path is resolved first and checked after, so
    '..' and symlinks cannot walk out of the checkout.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise WorkbenchRefused("missing_workbook", "请提供 xlsx 文件路径或直接上传文件")
    candidate = Path(raw.strip())
    if not candidate.is_absolute():
        candidate = _repo_root() / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise WorkbenchRefused("workbook_not_found", "料表文件不存在")
    root = _repo_root()
    if resolved != root and root not in resolved.parents:
        raise WorkbenchRefused("path_escape", "料表路径必须位于仓库内")
    if not resolved.is_file():
        raise WorkbenchRefused("workbook_not_found", "料表路径须指向文件")
    if resolved.suffix.lower() not in ALLOWED_SUFFIXES:
        raise WorkbenchRefused("workbook_format", "仅支持 .xlsx/.xlsm，收到 %r" % resolved.suffix)
    return resolved


def _resolve_db_path(raw):
    """A request may point at ANOTHER evidence library only inside the checkout.

    The audit is only as trustworthy as the library it read, so a client cannot
    retarget it at an arbitrary sqlite file (or at a path that is not a sqlite
    file at all). Everything is still opened read-only by the audit module.
    """
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise WorkbenchRefused("bad_db_path", "db_path 必须是字符串")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = _repo_root() / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise WorkbenchRefused("db_not_found", "证据库不存在")
    root = _repo_root()
    if root not in resolved.parents:
        raise WorkbenchRefused("path_escape", "证据库必须位于仓库内")
    if not resolved.is_file():
        raise WorkbenchRefused("db_not_found", "证据库路径须指向文件")
    return resolved


def _policy_from_body(body):
    """Browser audits use the server-owned policy; CLI evaluations may inject rules."""
    raw = (body or {}).get("policy")
    if raw is None or (isinstance(raw, dict) and not raw):
        return None
    if not isinstance(raw, dict):
        raise WorkbenchRefused("bad_policy", "policy 必须是对象")
    raise WorkbenchRefused("policy_managed", "审表规则由服务端统一管理，请使用默认策略")


def _principal_of(store, body):
    """Resolve the caller the way adapters does: the server decides, not the client."""
    principal_id = (body or {}).get("principal") or DEFAULT_PRINCIPAL
    from . import adapters
    adapters.require_permission(principal_id, REQUIRED_PERMISSION)
    return principal_id


def _audit_scope(db_path):
    """Report the effective evidence source using logical identifiers only."""
    return {
        "catalogue": "registered_override" if db_path is not None else "w3_versions",
        "readonly": True,
    }


def synthetic_mode():
    return os.environ.get("PR_AUDIT_CATALOGUE", "").strip().lower() == "synthetic"


def configured_catalogue():
    return config.SYNTHETIC_AUDIT_DB if synthetic_mode() else config.W3_VERSIONS_DB


def _synthetic_source(path):
    entry = sources.require_path(path, "read_local", "synthetic_audit")
    sources.require_path(path, "public_demo", "synthetic_audit")
    if entry.get("synthetic") is not True:
        raise sources.SourceNotAuthorized("expected a synthetic source")
    return entry


def _demo_workbook(scope, path):
    if not synthetic_mode():
        raise WorkbenchRefused("demo_mode_required", "请启用合成审表模式")
    try:
        options = audit_scope.list_scopes(path, audit.DEFAULT_POLICY["current_lifecycle_states"])["scopes"]
        selected = audit_scope.select_scope(options, scope)
    except audit.AuditInputError as exc:
        raise WorkbenchRefused(exc.code, str(exc)) from exc
    device = synthetic_catalogue.device_for(selected["document_id"])
    if device is None:
        raise WorkbenchRefused("scope_unavailable", "请选择合成目录")
    workbook = config.SYNTHETIC_AUDIT_DIR / synthetic_catalogue.workbook_name(device[0])
    _synthetic_source(workbook)
    if not workbook.is_file():
        raise WorkbenchRefused("demo_unavailable", "请先生成合成采购样本", status=503)
    return workbook


def handle_demo_pdf(store, version):
    """Serve an original manual after registry and content-digest checks."""
    _principal_of(store, None)
    if not synthetic_mode():
        raise WorkbenchRefused("demo_mode_required", "请启用合成审表模式", status=403)
    names = {synthetic_catalogue.version_id(item[0], issue): synthetic_catalogue.pdf_name(item[0], issue)
             for item in synthetic_catalogue.DEVICES for issue in synthetic_catalogue.ISSUES}
    if version not in names:
        raise WorkbenchRefused("document_unavailable", "请选择合成文档", status=404)
    database = configured_catalogue()
    path = config.SYNTHETIC_AUDIT_DIR / names[version]
    try:
        _synthetic_source(database)
        _synthetic_source(path)
        with closing(sqlite3.connect(config.readonly_uri(database), uri=True)) as handle:
            row = handle.execute("SELECT source_sha256, source_filename FROM source_document_version"
                                 " WHERE document_version_id=?", (version,)).fetchone()
        if row is None or row[1] != names[version]:
            raise WorkbenchRefused("document_unavailable", "文档登记待核对", status=404)
        if path.stat().st_size > 20 * 1024 * 1024:
            raise WorkbenchRefused("document_unavailable", "文档超出预览预算", status=409)
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != row[0]:
            raise WorkbenchRefused("source_changed", "文档摘要校验失败", status=409)
    except sources.SourceNotAuthorized as exc:
        raise WorkbenchRefused("source_not_authorized", "当前合成资料未授权读取", status=403) from exc
    except (OSError, sqlite3.Error) as exc:
        raise WorkbenchRefused("demo_unavailable", "请检查合成资料配置", status=503) from exc
    return content


def handle_audit_scopes(store, body=None):
    """Discover only eligible scopes in the configured, authorized evidence DB."""
    _principal_of(store, body)
    database = configured_catalogue()
    if not Path(database).is_file():
        raise WorkbenchRefused("catalogue_unavailable", "审表需要已登记的 BOM 证据库，请配置授权资料后重试", status=503)
    try:
        if synthetic_mode():
            _synthetic_source(database)
        result = audit_scope.list_scopes(database, audit.DEFAULT_POLICY["current_lifecycle_states"])
        if synthetic_mode():
            result["synthetic"] = True
            for entry in result["scopes"]:
                device = synthetic_catalogue.device_for(entry["document_id"])
                if device is not None:
                    entry["demo_rows"] = device[3]
    except sources.SourceNotAuthorized:
        raise WorkbenchRefused("source_not_authorized", "当前证据库未授权读取", status=403)
    except (OSError, sqlite3.Error) as exc:
        raise WorkbenchRefused("catalogue_unavailable", "请检查证据库结构与配置", status=503) from exc
    return {"ok": True, "result": result}


def handle_excel_bom_audit(store, body, upload_bytes=None):
    """POST /api/audit/excel-bom -> {"ok": True, "result": {...}}.

    store        : the workbench store path (may be absent in a probe).
    body         : the parsed JSON body, or None.
    upload_bytes : raw .xlsx bytes when the caller uploaded a file.
    """
    if body is not None and not isinstance(body, dict):
        raise WorkbenchRefused("bad_json", "请求体必须是 JSON 对象")
    body = body or {}
    principal = _principal_of(store, body)
    policy = _policy_from_body(body)
    if synthetic_mode() and body.get("db_path") not in (None, ""):
        raise WorkbenchRefused("catalogue_managed", "合成模式使用固定证据库")
    db_path = _resolve_db_path(body.get("db_path"))
    effective_db = Path(db_path or configured_catalogue())
    if not effective_db.is_file():
        raise WorkbenchRefused("catalogue_unavailable", "请配置或生成审表证据库", status=503)
    try:
        if synthetic_mode():
            _synthetic_source(effective_db)
    except sources.SourceNotAuthorized as exc:
        raise WorkbenchRefused("source_not_authorized", "当前证据库未授权读取", status=403) from exc
    with observability.request("POST", "/api/audit/excel-bom") as ledger:
        ledger.record["principal"] = principal
        ledger.record["audit_kind"] = "excel_bom"
        if upload_bytes is not None:
            limit = int(audit.DEFAULT_POLICY["max_upload_bytes"])
            size = len(upload_bytes or b"")
            if size == 0:
                raise WorkbenchRefused("empty_upload", "上传内容为空")
            if size > limit:
                raise WorkbenchRefused("upload_size", "料表最大支持 %d MiB"
                                       % (limit // (1024 * 1024)))
            source = bytes(upload_bytes)
            workbook_label = (body.get("filename") or "<uploaded>")
        else:
            if synthetic_mode() and body.get("demo") is not True:
                raise WorkbenchRefused("upload_required", "请上传采购文件或使用合成演示样本")
            try:
                source = (_demo_workbook(body.get("scope"), effective_db) if body.get("demo") is True
                          else _resolve_workbook_path(body.get("path")))
            except sources.SourceNotAuthorized as exc:
                raise WorkbenchRefused("source_not_authorized", "当前采购样本未授权读取", status=403) from exc
            except (OSError, sqlite3.Error) as exc:
                raise WorkbenchRefused("demo_unavailable", "请检查合成资料配置", status=503) from exc
            workbook_label = Path(source).name
        try:
            with observability.stage("retrieval_ms"):
                report = audit.audit_workbook(source, db_path=effective_db, policy=policy, scope=body.get("scope"))
        except sources.SourceNotAuthorized:
            raise WorkbenchRefused("source_not_authorized", "当前证据库未授权读取", status=403)
        except audit.AuditInputError as exc:
            raise WorkbenchRefused(exc.code, str(exc))
        except (OSError, ValueError) as exc:
            raise WorkbenchRefused("audit_failed", "料表审查失败，请核对文件与证据库配置") from exc
        payload = report.to_dict()
        payload["workbook"]["name"] = workbook_label
        ledger.record["rows_scanned"] = report.rows_scanned
        ledger.record["issue_count"] = len(report.issues)
        ledger.status = 200
        # The ledger closes when this block exits, so the id has to be captured
        # here; it is what lets an operator join this answer to its telemetry row.
        request_id = ledger.record["request_id"]
        latency_ms = round(ledger.elapsed_ms(), 3)
    result = {
        "workbook": payload["workbook"],
        "summary": payload["summary"],
        "issues": payload["issues"],
        "review_queue": report.to_review_queue(),
        "diagnostics": payload["diagnostics"],
        "coverage": payload["coverage"],
        "policy": payload["policy"],
        "scope": {**_audit_scope(db_path), **payload["scope"],
                  **({"catalogue": "synthetic", "synthetic": True} if synthetic_mode() else {})},
        "principal": principal,
        "request_id": request_id,
        "latency_ms": latency_ms,
        "readonly": True,
        "applies_changes": False,
    }
    return {"ok": True, "result": result}


def parse_multipart_workbook(raw_body, content_type, *, include_scope=False):
    """Minimal multipart reader for the upload form -> (filename, bytes).

    Kept here instead of in server.py so the coordinator can wire the route
    without touching the handler's parsing. Refuses anything it does not
    understand rather than guessing: a mis-parsed workbook would audit the
    wrong bytes and still look successful.
    """
    from email.parser import BytesParser
    from email import policy as mime_policy

    if not raw_body:
        raise WorkbenchRefused("empty_upload", "上传内容为空")
    ctype = (content_type or "").strip()
    if not ctype.lower().startswith("multipart/form-data;"):
        raise WorkbenchRefused("invalid_multipart", "请以 multipart/form-data 上传料表")
    message = BytesParser(policy=mime_policy.default).parsebytes(
        ("Content-Type: " + ctype + "\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii")
        + bytes(raw_body))
    filename, content = None, None
    scope = None
    seen_scope = False
    for part in message.iter_parts():
        name = part.get_param("name", header="Content-Disposition")
        if name == "file":
            if filename is not None:
                raise WorkbenchRefused("invalid_multipart", "每次审表须上传一个文件")
            filename = part.get_filename()
            content = part.get_payload(decode=True)
        elif name == "scope" and include_scope:
            if seen_scope:
                raise WorkbenchRefused("invalid_scope", "每次审表须选择一个范围")
            seen_scope = True
            raw_scope = part.get_payload(decode=True) or b""
            if len(raw_scope) > 4096:
                raise WorkbenchRefused("invalid_scope", "范围参数超出长度限制")
            try:
                scope = audit_scope.validate_scope(json.loads(raw_scope.decode("utf-8")))
            except (ValueError, UnicodeDecodeError) as exc:
                raise WorkbenchRefused("invalid_scope", "请提供有效审查范围") from exc
    if not filename or content is None:
        raise WorkbenchRefused("invalid_multipart", "上传字段缺少 file")
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise WorkbenchRefused("workbook_format", "仅支持 .xlsx/.xlsm，收到 %r" % suffix)
    return (filename, content, scope) if include_scope else (filename, content)
