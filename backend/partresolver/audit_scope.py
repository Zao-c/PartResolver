"""Resolve one document, active version and equipment configuration.

Scope is a selection of records in an already authorized frozen database;
it is not an identity or tenant authorization mechanism.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from . import config, sources
from .audit_workbook_input import AuditInputError

SCOPE_FIELDS = ("document_id", "document_version_id", "configuration_id")


def validate_scope(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - set(SCOPE_FIELDS):
        raise AuditInputError("invalid_scope", "审查范围须包含目录、版次及配置标识")
    if any(not isinstance(value, str) or not value.strip() or len(value) > 256
           for value in raw.values()):
        raise AuditInputError("invalid_scope", "范围标识须为长度 1 至 256 的字符串")
    return dict(raw)


def available_scopes(handle, current_states):
    """List only in-force versions with a known, nonempty configuration."""
    placeholders = ", ".join("?" for _ in current_states)
    rows = handle.execute(
        "SELECT DISTINCT v.document_id, v.document_version_id, v.issue, o.configuration_id"
        " FROM source_document_version v JOIN bom_occurrence_v o"
        " ON o.document_version_id=v.document_version_id"
        " WHERE (v.superseded_by IS NULL OR v.superseded_by='')"
        " AND v.lifecycle_state IN (" + placeholders + ")"
        " AND v.document_id IS NOT NULL AND v.document_id<>''"
        " AND v.document_version_id IS NOT NULL AND v.document_version_id<>''"
        " AND o.configuration_id IS NOT NULL AND o.configuration_id<>''"
        " ORDER BY v.document_id, v.document_version_id, o.configuration_id",
        tuple(current_states))
    return [dict(row) for row in rows]


def select_scope(options, requested=None):
    requested = validate_scope(requested)
    matches = [entry for entry in options if all(entry.get(key) == value for key, value in requested.items())]
    if not matches:
        raise AuditInputError("scope_unavailable", "请选择证据库中有效的目录、当前版次及配置")
    if len(matches) != 1:
        raise AuditInputError("scope_required", "存在多个有效审查范围，请明确选择目录、版次和配置")
    return dict(matches[0])


def list_scopes(db_path, current_states):
    path = Path(db_path or config.W3_VERSIONS_DB)
    source = sources.require_path(path, "read_local", "audit_scope")
    with closing(sqlite3.connect(config.readonly_uri(path), uri=True)) as handle:
        handle.row_factory = sqlite3.Row
        return {"source_id": source["source_id"], "scopes": available_scopes(handle, current_states)}
