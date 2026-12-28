# -*- coding: utf-8 -*-
"""Authorization gate + synthetic fixtures.

Every read the application performs is checked against
fixtures/source_registry.synthetic.json FIRST. The default is deny: an unknown
source, or a permission that is not explicitly "authorized", refuses the read.
That is a deliberate inversion of the usual convenience default, because the
project has already been burned by unfiled material reaching a report.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import config

_ALLOWED = ("authorized",)

REGISTRY_PATH = config.FIXTURES / "source_registry.synthetic.json"
LOCAL_CATALOGUES = config.ROOT / "data/private/local_catalogues.json"


class SourceNotAuthorized(PermissionError):
    """Raised when a read is attempted on a source that is not authorised."""


def load_registry(path=None) -> dict:
    p = Path(path) if path else REGISTRY_PATH
    if not p.is_file():
        raise FileNotFoundError("source registry missing: %s" % p)
    registry = json.loads(p.read_text(encoding="utf-8-sig"))
    if p == REGISTRY_PATH:
        for item in registry["entries"]:
            if item.get("kind") == "industrial_manual_pdf":
                item["path"] = config.manual_path(item["path"]).relative_to(config.ROOT).as_posix()
        if (os.environ.get("PR_RUNTIME_MODE","").strip().lower() == "authorized"
                and LOCAL_CATALOGUES.is_file()):
            entries = registry["entries"]
            for item in json.loads(LOCAL_CATALOGUES.read_text(encoding="utf-8-sig"))["entries"]:
                local_path = (config.ROOT / item["path"]).resolve()
                if (item.get("kind") != "industrial_manual_pdf"
                        or not item.get("catalogue_version") or not item.get("sha256")
                        or not local_path.is_relative_to(config.ROOT / "data/private")
                        or local_path.suffix.lower() != ".pdf"
                        or any(e["source_id"] == item["source_id"]
                               or e.get("catalogue_version") == item["catalogue_version"]
                               or e.get("sha256") == item["sha256"]
                               or (config.ROOT / (e.get("path") or "")).resolve() == local_path
                               for e in entries)):
                    raise SourceNotAuthorized("invalid or duplicate local catalogue")
                # Local opt-in can never grant redistribution, demo or model access.
                permissions = {k:item.get("permissions",{}).get(k,"denied")
                               for k in ("read_local","index")}
                entries.append(dict(item, permissions=dict(permissions, public_demo="denied",
                                    redistribution="denied",model_processing="denied")))
    return registry


def entry(registry: dict, source_id: str) -> dict:
    for item in registry.get("entries") or []:
        if item.get("source_id") == source_id:
            return item
    raise SourceNotAuthorized("source not registered: %s" % source_id)


def require(registry: dict, source_id: str, permission: str = "read_local") -> dict:
    """Return the registry entry or raise. Deny-by-default."""
    item = entry(registry, source_id)
    state = (item.get("permissions") or {}).get(permission)
    if state not in _ALLOWED:
        raise SourceNotAuthorized(
            "%s lacks %s permission (state=%s)" % (source_id, permission, state)
        )
    return item


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_integrity(registry: dict, source_id: str) -> dict:
    """Compare the on-disk hash with the registry hash, when one is pinned."""
    item = entry(registry, source_id)
    pinned = item.get("sha256")
    if not pinned:
        return {"source_id": source_id, "pinned": False, "match": None}
    path = config.ROOT / item["path"]
    if not path.is_file():
        return {"source_id": source_id, "pinned": True, "match": False, "reason": "file missing"}
    actual = sha256_file(path)
    return {"source_id": source_id, "pinned": True, "match": actual == pinned, "actual": actual}


def _load_knowledge_ungated() -> list:
    """Parse the knowledge file WITHOUT a file-level gate (per-entry gate is used)."""
    path = config.FIXTURES / "knowledge_synthetic.jsonl"
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            row = json.loads(line)
            row["synthetic"] = True  # never trust the file to remember
            rows.append(row)
    return rows


def load_knowledge(path=None) -> list:
    """All knowledge entries this caller is actually allowed to see.

    R01-A: a denied entry is FILTERED OUT here rather than raising, so a caller
    can enumerate what it may use; asking for a specific denied entry still
    raises through knowledge_for().
    """
    registry = ActiveRegistry.get()
    visible = []
    for row in _load_knowledge_ungated():
        try:
            require(registry, knowledge_source_id(row["knowledge_id"]), "read_local")
            visible.append(row)
        except SourceNotAuthorized:
            continue
    return visible


def knowledge_source_id(knowledge_id: str) -> str:
    """Map a knowledge entry to its own registry source (R01-A: per-entry, not shared)."""
    suffix = str(knowledge_id).rsplit("-", 1)[-1]          # WASHER@1 / SIGN@1
    family = "WASHER" if "WASHER" in suffix else ("SIGN" if "SIGN" in suffix else None)
    if family is None:
        return "SYN:KNOWLEDGE:" + str(knowledge_id)
    return "SYN:KNOWLEDGE:%s@1" % family


def knowledge_for(registry: dict, knowledge_id: str) -> dict:
    """R01-A: authorise THIS entry, then load only THIS entry.

    The earlier version gated on a shared file source, so denying one entry still
    returned it through the shared load. Each entry is now its own source.
    """
    source_id = knowledge_source_id(knowledge_id)
    require(registry, source_id, "read_local")
    for row in _load_knowledge_ungated():
        if row["knowledge_id"] == knowledge_id:
            return row
    raise KeyError("unknown knowledge entry: %s" % knowledge_id)


def load_inventory(path=None) -> dict:
    path = Path(path) if path else config.FIXTURES / "mock_inventory.json"
    require_path(path, "read_local", "load_inventory")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["_synthetic"] = True
    return data


def authorized_sources(registry: dict) -> list:
    out = []
    for item in registry.get("entries") or []:
        perms = item.get("permissions") or {}
        out.append({
            "source_id": item.get("source_id"),
            "kind": item.get("kind"),
            "synthetic": item.get("synthetic"),
            "read_local": perms.get("read_local"),
            "public_demo": perms.get("public_demo"),
        })
    return out

# --------------------------------------------------------------- R01-A
# The gate used to be decorative: sources.require() existed, but no read path
# called it. grep -n "sources\." evidence.py returned zero hits. These helpers
# make every read path go through ONE decision point.

class ActiveRegistry:
    """Registry access that can be swapped in memory (tests, review probes).

    The review proved the gate was bypassable by patching load_registry; that is
    now the *supported* way to simulate a denial, and require_path must honour it.
    """

    _override = None

    @classmethod
    def get(cls) -> dict:
        return cls._override if cls._override is not None else load_registry()

    @classmethod
    def set(cls, registry):
        cls._override = registry

    @classmethod
    def clear(cls):
        cls._override = None


def source_id_for_path(path, registry=None) -> str:
    """Map a concrete file to the registry entry that governs it.

    Unknown paths are NOT silently allowed: they map to None and require_path
    raises. That is the whole point of deny-by-default.
    """
    p = Path(path).resolve()
    registry = ActiveRegistry.get() if registry is None else registry
    for item in registry.get("entries") or []:
        raw = item.get("path")
        if not raw:
            continue
        candidate = (config.ROOT / raw).resolve()
        if candidate == p:
            return item["source_id"]
    return None


def model_processing_status(source_id=None, registry_path=None, *, path=None):
    """Resolve model permission from the same registry and path identity as local reads."""
    try:
        registry = ActiveRegistry.get() if registry_path is None else load_registry(registry_path)
        if path is not None:
            source_id = source_id_for_path(path, registry)
        if not isinstance(source_id, str) or not source_id:
            return "unknown"
        status = entry(registry, source_id).get("permissions", {}).get("model_processing")
        return status if isinstance(status, str) and status else "unknown"
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        # An unreadable registry or invalid path cannot establish outbound permission.
        return "unknown"


def require_path(path, permission: str = "read_local", purpose: str = "read") -> dict:
    """The single read gate: resolve path -> source id -> permission -> raise or return.

    Called BEFORE any database or PDF handle is opened, so a denied source
    produces zero I/O. Tests assert that by counting readonly_uri() calls.
    """
    registry = ActiveRegistry.get()
    source_id = source_id_for_path(path, registry)
    if source_id is None:
        raise SourceNotAuthorized(
            "unregistered source path: %s (purpose=%s)" % (Path(path), purpose)
        )
    return require(registry, source_id, permission)


def gate_report() -> list:
    """For run.py gate: does the gate's verdict match what can actually be read?"""
    rows = []
    registry = ActiveRegistry.get()
    for item in registry.get("entries") or []:
        raw = item.get("path")
        state = (item.get("permissions") or {}).get("read_local")
        allowed = state in _ALLOWED
        exists = bool(raw) and (config.ROOT / raw).is_file()
        readable = False
        reason = None
        if raw and exists:
            try:
                require_path(config.ROOT / raw, "read_local", "gate_report")
                readable = True
            except SourceNotAuthorized as exc:
                reason = str(exc)
        rows.append({
            "source_id": item.get("source_id"),
            "path": raw,
            "permission": state,
            "gate_allows": allowed,
            "file_exists": exists,
            "read_entry_opens": readable,
            "consistent": allowed == readable,
            "reason": reason,
        })
    return rows
