# -*- coding: utf-8 -*-
"""R09 browser workbench: one command, loopback only, its own SQLite store.

Design constraints that come straight from the task book
-------------------------------------------------------
1. "从一个命令启动本机服务，默认监听回环地址并使用独立 SQLite."
   -> argparse defaults to 127.0.0.1 and a store under experiments/pr_maintenance_r09.
      Binding 0.0.0.0 is possible only by explicitly asking for it, and prints a
      warning, because a LAN-reachable demo would expose synthetic business data.

2. "浏览器的流程动作调用现有 Case、需求单、审批、提报和对账."
   -> every write goes through adapters.py, which calls the accepted modules.
      This server adds NO business rule.

3. The browser is untrusted. It may POST {"principal_id": "eng:demo"} while the
   user is a technician. The role is therefore resolved server-side; a forged
   confirmation or a cross-role approval is refused with its real reason.

Standard library only: this host has no Flask, and adding a web dependency to a
demo that already runs on a frozen interpreter is a gratuitous risk.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import traceback
from email import policy as mime_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from uuid import UUID

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
# APP_DIR (backend/) is a real installed package root now, so only the
# repository root still needs to be reachable -- that is where experiments/
# lives, and experiments/ is deliberately not part of the package.
if str(APP_DIR.parent) not in sys.path:
    sys.path.insert(0, str(APP_DIR.parent))

from workbench import adapters, audit_api, p3_api, product_audit  # noqa: E402
from partresolver import config as pr_config  # noqa: E402
from partresolver import document_import  # noqa: E402
from runtime import model_routing, observability  # noqa: E402

STATIC_DIR = HERE / "static"
DEFAULT_STORE = APP_DIR.parent / "experiments" / "pr_maintenance_r09" / "workbench" / "workbench.sqlite"

# Every JSON POST is read through _body(), so one ceiling covers the whole API
# surface. 2 MiB is far above any real request the workbench sends and far below
# anything that would exhaust the process on a loopback demo host.
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


# Refusals about EVIDENCE (not identity) are answered 200 with ok=false: the call
# was authorised and processed, and the business answer is "this citation does
# not belong here". Permission problems stay 403 so the UI can distinguish
# "you may not" from "this evidence is wrong".
CITATION_CODES = {
    "citation_version_conflict", "citation_not_in_claimed_version",
    "citation_identity_mismatch", "citation_not_approved_by_this_revision",
    "server_citation_diverged", "server_version_diverged",
    "occurrence_not_found", "citation_without_case",
    # A row that does not belong to the submitted evidence is an EVIDENCE
    # answer too: the call was authorised and processed, and the business
    # conclusion is "this citation is not the row you selected".
    "citation_row_mismatch", "citation_position_mismatch",
    "citation_not_approved_by_this_revision", "asset_option_mismatch",
}


def refusal_response(exc):
    """Map a WorkbenchRefused onto (status, body) for both HTTP and direct calls."""
    detail = dict(getattr(exc, "detail", None) or {})
    if exc.code in CITATION_CODES:
        return 200, {"ok": False, "code": exc.code, "error": str(exc),
                     "result": {"status": "REFUSED",
                                "reasons": [dict({"code": exc.code,
                                                  "message": str(exc)}, **detail)]}}
    payload = {"ok": False, "code": exc.code, "error": str(exc)}
    if detail:
        payload["detail"] = detail
    explicit = getattr(exc, "status", None)
    if isinstance(explicit, int) and 400 <= explicit <= 599:
        return explicit, payload
    return (403 if exc.code == "not_authorised" else 400), payload


def _json_default(obj):
    if isinstance(obj, (set, tuple)):
        return list(obj)
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


# Access logs must never carry the technician free text that a search URL
# puts on the query string, so the whole query is replaced, not trimmed.
_REDACT_QUERY = re.compile(r'\?[^\s"]+')


RUNTIME_PUBLIC = "public"
RUNTIME_AUTHORIZED = "authorized"


def runtime_mode():
    """Which readiness contract this process owes the operator.

    public: the synthetic demo. It must start on a machine that never received
    the W3 material, because the browser workbench only needs its own store.
    authorized: the retained-evidence mode, where a missing W3 directory is a
    real NOT_READY and not a degraded demo.
    """
    mode = (os.environ.get("PR_RUNTIME_MODE") or RUNTIME_PUBLIC).strip().lower()
    return RUNTIME_AUTHORIZED if mode == RUNTIME_AUTHORIZED else RUNTIME_PUBLIC


def readiness_checks(mode, store_path):
    """Read-only probes: existence and permission only, never create, never open.

    Two modes, two contracts:
    * public -- a missing business store is NOT a failure. The demo creates it
      on first use, so readiness means "the directory it will live in is
      usable". W3 material is irrelevant in this mode, hence a machine without
      it still answers 200.
    * authorized -- the retained evidence is the product. A missing store or a
      missing W3 directory/database is a real NOT_READY (503).

    Every finding is reported by LABEL. A probe that names D:\\... in a
    response body tells an untrusted browser where this machine keeps its
    files, which is exactly what the ready contract must not disclose.
    """
    store = Path(store_path)
    parent = store.parent
    parent_ok = parent.is_dir()
    checks = [{"check": "store_parent", "ok": parent_ok,
               "detail": "业务库目录可用" if parent_ok else "业务库目录不存在"}]

    exists = store.is_file()
    readable = exists and os.access(str(store), os.R_OK)
    if exists:
        checks.append({"check": "store_readable", "ok": readable,
                       "detail": "业务库可读" if readable else "业务库不可读"})
    elif mode == RUNTIME_AUTHORIZED:
        checks.append({"check": "store_readable", "ok": False,
                       "detail": "业务库缺失，授权模式要求已存在的业务库"})
    else:
        # Public mode owns its store and would create it on first write. Probing
        # that permission keeps this endpoint read-only.
        creatable = parent_ok and os.access(str(parent), os.W_OK)
        checks.append({"check": "store_creatable", "ok": creatable,
                       "detail": "业务库将在首次使用时创建" if creatable
                       else "业务库目录不可写"})

    if mode == RUNTIME_AUTHORIZED:
        directory_ok = pr_config.W3_DATA.is_dir()
        checks.append({"check": "w3_data_dir", "ok": directory_ok,
                       "detail": "W3 受控目录可用" if directory_ok else "W3 受控目录缺失"})
        db_path = pr_config.W3_VERSIONS_DB
        db_ok = db_path.is_file() and os.access(str(db_path), os.R_OK)
        checks.append({"check": "w3_versions_db", "ok": db_ok,
                       "detail": "W3 版本库可读" if db_ok else "W3 版本库缺失或不可读"})
    return checks


class State:
    """Per-process server state. The store path is fixed at boot."""

    def __init__(self, store_path, frontend_dir=None, chatbi_role="technician"):
        self.store_path = Path(store_path)
        self.frontend_dir = Path(frontend_dir).resolve() if frontend_dir else None
        self.lock = threading.Lock()
        self.requests = 0
        self.imports = document_import.Imports(store_path)
        self.chatbi_role = chatbi_role


class Handler(BaseHTTPRequestHandler):
    server_version = "PartResolverWorkbench/1.0"
    protocol_version = "HTTP/1.1"

    # -------------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):
        # fmt % args is the raw request line, and a search URL carries the
        # technician free text after "?". Replace the entire query string so
        # the access log keeps method, path, status and request id only.
        message = _REDACT_QUERY.sub("?[redacted]", fmt % args)
        sys.stderr.write("[workbench] %s - %s\n" % (self.address_string(), message))

    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            raw = json.dumps(body, ensure_ascii=False, default=_json_default).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        # A local demo still gets no-store: the audit view must always be fresh.
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        ledger = observability.current()
        if ledger is not None:
            record = ledger.record
            self.send_header("X-PR-Request-ID", record["request_id"])
            self.send_header("X-Route-Tier", record["route_tier"])
            self.send_header("X-Route-Model", record["model"] or "none")
            if record["usage_complete"]:
                self.send_header("X-Prompt-Tokens", str(record["prompt_tokens"]))
                self.send_header("X-Completion-Tokens", str(record["completion_tokens"]))
                self.send_header("X-Estimated-Cost-USD", "%.8f" % record["estimated_cost_usd"])
            durations = [(key[:-3], record[key]) for key in observability.STAGES]
            durations.append(("backend", ledger.elapsed_ms()))
            self.send_header("Server-Timing", ", ".join(
                "%s;dur=%.3f" % (name, duration) for name, duration in durations))
        if content_type == "application/pdf":
            self.send_header("Content-Disposition", 'inline; filename="document.pdf"')
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        # HTTP/1.1 keeps the socket alive unless the response says otherwise.
        # Paths that set close_connection (uploads, P3, retries) must announce
        # it, or a reusing client sends request #2 into a closed pipe and sees
        # BrokenPipeError/RemoteDisconnected instead of an HTTP answer.
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status, code, message, **detail):
        payload = {"ok": False, "code": code, "error": message}
        if detail:
            payload["detail"] = detail
        self._send(status, payload)

    def _internal_error(self):
        """500 body that names a request id instead of leaking str(exc)."""
        ledger = observability.current()
        record = ledger.record if ledger is not None else {}
        request_id = record.get("request_id") or "-"
        return self._send(500, {
            "ok": False, "code": "internal_error",
            "error": "服务内部错误，请凭请求号联系排查",
            "request_id": request_id,
        })

    # Refusals about EVIDENCE (not identity) are answered 200 with ok=false: the
    # call was authorised and processed, and the business answer is "this citation
    # does not belong here". Permission problems stay 403 so the UI can still
    # distinguish "you may not" from "this evidence is wrong".
    def _refusal_response(self, exc):
        # Delegates to the module-level function: callers (including the
        # acceptance probe) construct a minimal handler object, so the refusal
        # mapping must not depend on instance state beyond _send().
        return refusal_response(exc)

    def _body(self, max_bytes=None):
        """Read a JSON request body under one explicit ceiling.

        Every JSON POST shares this reader, so the ceiling belongs here rather
        than at each call site: an endpoint that forgets its own limit still
        cannot be handed a gigabyte. A malformed or negative Content-Length is
        the caller's mistake (400); a well-formed body above the ceiling is
        refused as too large (413).
        """
        limit = MAX_JSON_BODY_BYTES if max_bytes is None else min(max_bytes, MAX_JSON_BODY_BYTES)
        raw_length = self.headers.get("Content-Length") or ""
        if isinstance(raw_length, bytes):
            raw_length = raw_length.decode("latin-1", "replace")
        if not raw_length.isascii() or not raw_length.isdigit():
            raise adapters.WorkbenchRefused(
                "invalid_length", "请提供有效的 Content-Length", status=400)
        length = int(raw_length)
        if length < 0:
            raise adapters.WorkbenchRefused(
                "invalid_length", "请提供有效的 Content-Length", status=400)
        if length > limit:
            # The unread body stays on the socket; close so it is not parsed
            # as the next request.
            self.close_connection = True
            raise adapters.WorkbenchRefused(
                "body_too_large", "请求体超出 %d 字节限制" % limit, status=413)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise adapters.WorkbenchRefused("bad_json", "请求体不是合法 JSON: %s" % exc)
        if not isinstance(data, dict):
            raise adapters.WorkbenchRefused("bad_json", "请求体必须是 JSON 对象")
        return data

    def _document_upload(self, query):
        principal = self._document_role(query, "check:approve")
        ctype = self.headers.get("Content-Type", "")
        length = self.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdigit() or len(length) > 9:
            raise document_import.Problem("invalid_body_length", "上传须提供有效的请求长度", 411)
        size = int(length)
        if not 0 < size <= document_import.MAX_BYTES + 65536:
            self.close_connection = True
            raise document_import.Problem("upload_size", "上传请求最大支持 20 MiB 的 PDF", 413)
        if (not ctype.isascii() or not ctype.lower().startswith("multipart/form-data;")
                or "\n" in ctype or "\r" in ctype):
            self.close_connection = True
            raise document_import.Problem("invalid_multipart", "请选择 PDF 并通过上传表单提交", 415)
        raw = self.rfile.read(size)
        body = BytesParser(policy=mime_policy.default).parsebytes(
            ("Content-Type: " + ctype + "\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii") + raw)
        parts = {}
        for item in body.iter_parts():
            key = item.get_param("name", header="Content-Disposition")
            if key not in ("file", "title", "edition") or key in parts:
                raise document_import.Problem("invalid_multipart", "上传字段不正确")
            parts[key] = item
        if set(parts) != {"file", "title", "edition"} or not parts["file"].get_filename():
            raise document_import.Problem("invalid_multipart", "需要文件、标题和版次")
        try:
            title = parts["title"].get_payload(decode=True).decode("utf-8", errors="strict")
            edition = parts["edition"].get_payload(decode=True).decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise document_import.Problem("invalid_multipart", "上传字段须为 UTF-8") from exc
        item = self.server.state.imports.import_pdf(
            principal, parts["file"].get_filename(), title, edition, parts["file"].get_payload(decode=True))
        return self._send(200 if item["duplicate"] else 202, {"ok": True, "result": item})

    def _audit_local_access(self):
        if (self.server.server_address[0] not in p3_api.LOOPBACK_HOSTS
                or self.client_address[0] not in p3_api.LOOPBACK_HOSTS
                or not p3_api.local_host_header(self.headers.get("Host", ""))
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            raise adapters.WorkbenchRefused("local_only", "跨文档审查仅接受本机请求", status=403)

    def _audit_upload(self):
        """Excel cross-document audit: JSON path OR multipart upload.

        An audit is a READ. It never writes an order, an approval or a work
        order, so it asks for case:read -- not check:approve. The distinction
        matters: a technician who may look at a BOM should be able to check a
        purchase list against it, but must not thereby gain the right to
        approve anything.

        Only loopback and same-origin callers are accepted, because the body
        may name a workbook path inside the repository.
        """
        self._audit_local_access()
        ctype = (self.headers.get("Content-Type") or "").strip()
        raw = b""
        length = self.headers.get("Content-Length") or ""
        if not length.isascii() or not length.isdigit() or len(length) > 9:
            raise adapters.WorkbenchRefused("invalid_body_length", "审查请求须提供有效的请求长度")
        size = int(length)
        limit = int(audit_api.audit.DEFAULT_POLICY["max_upload_bytes"])
        if not 0 < size <= limit + 65536:
            self.close_connection = True
            raise adapters.WorkbenchRefused("upload_size", "审查请求超出大小上限")
        raw = self.rfile.read(size)
        if ctype.lower().startswith("multipart/form-data;"):
            filename, content, scope = audit_api.parse_multipart_workbook(raw, ctype, include_scope=True)
            # _audit_upload already carries the transport shape, so the envelope
            # returned by audit_api goes straight back to the browser unchanged.
            envelope = audit_api.handle_excel_bom_audit(
                self.server.state.store_path, {"scope": scope}, upload_bytes=content)
            envelope["result"]["workbook"]["name"] = filename
        else:
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeDecodeError) as exc:
                raise adapters.WorkbenchRefused("bad_json", "请求体不是合法 JSON: %s" % exc)
            if not isinstance(body, dict):
                raise adapters.WorkbenchRefused("bad_json", "请求体必须是 JSON 对象")
            envelope = audit_api.handle_excel_bom_audit(self.server.state.store_path, body)
        return self._send(200, envelope)

    def _document_role(self, query, permission="case:observe"):
        principal = query.get("principal")
        if self.server.server_address[0] not in ("127.0.0.1", "::1"):
            raise document_import.Problem("local_only", "文档导入仅在本机演示中开放", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise document_import.Problem("same_origin_required", "请从本站打开文档", 403)
        adapters.require_permission(principal, permission)
        return principal

    def _document_get(self, path, query):
        principal = self._document_role(query)
        service = self.server.state.imports
        if path == "/api/product/documents":
            offset = query.get("offset", "0")
            if not offset.isascii() or not offset.isdigit() or len(offset) > 6:
                raise document_import.Problem("invalid_offset", "分页参数不正确")
            result = service.list(principal, query.get("q", "")[:100], int(offset))
        elif path.startswith("/api/product/parse-jobs/"):
            result = service.job(principal, path.split("/")[-1])
        else:
            tail = path.removeprefix("/api/product/documents/").split("/")
            if len(tail) not in (3, 4) or tail[1] != "versions" or (len(tail) == 4 and tail[3] != "pdf"):
                raise document_import.Problem("not_found", "找不到该文档接口", 404)
            document, _, version = tail[:3]
            if len(tail) == 4:
                return self._send(200, service.pdf(principal, document, version), "application/pdf")
            result = service.version(principal, document, version)
        return self._send(200, {"ok": True, "result": result})

    # ----------------------------------------------------------------- routes
    _OBSERVED_PATHS = frozenset({
        "/api/search", "/api/bom", "/api/row", "/api/drawing",
        "/api/leader-preview", "/api/page", "/api/evidence", "/api/case",
        "/api/product/case", "/api/product/catalogue", "/api/product/bom",
        "/api/product/drawing-check", "/api/inventory-risk", "/api/work-order-impact",
        "/api/engineering-change",
    }) | p3_api.PATHS
    # /api/audit/excel-bom is deliberately NOT listed above: audit_api opens its
    # own ledger (it records rows scanned and findings per request), so adding
    # the path here would emit two telemetry rows for one audit.

    def _observe(self, method, handler):
        path = urlparse(self.path).path
        if path not in self._OBSERVED_PATHS:
            return handler()
        with observability.request(method, path):
            return handler()

    def send_response(self, code, message=None):
        ledger = observability.current()
        if ledger is not None:
            ledger.status = code
        super().send_response(code, message)

    def do_GET(self):
        return self._observe("GET", self._do_GET)

    def _do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if path.startswith("/api/"):
                return self._api_get(path, query)
            if self.server.state.frontend_dir:
                if path in ("/legacy", "/legacy/"):
                    return self._static("index.html")
                if path in ("/inventory-risk.html", "/work-order-impact.html", "/analytics.css"):
                    return self._static(path[1:])
                frontend = self.server.state.frontend_dir
                relative = path.lstrip("/")
                if not relative or not Path(relative).suffix:
                    relative = "index.html"
                return self._static(relative, frontend)
            if path == "/" or path == "/index.html":
                return self._static("index.html")
            return self._static(path.lstrip("/"))
        except adapters.WorkbenchRefused as exc:
            return self._send(*refusal_response(exc))
        except document_import.Problem as exc:
            return self._error(exc.status, exc.code, str(exc))
        except FileNotFoundError:
            return self._error(404, "not_found", "没有这个资源: %s" % path)
        except Exception:  # noqa: BLE001 - surfaced to the operator
            # The operator gets the traceback on stderr; the client gets a
            # request id. str(exc) can name a local path, and this demo must
            # not hand a filesystem layout to the browser.
            traceback.print_exc()
            return self._internal_error()

    def do_POST(self):
        return self._observe("POST", self._do_POST)

    def _do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/product/documents":
                self.close_connection = True
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                return self._document_upload(query)
            if path.startswith("/api/product/parse-jobs/") and path.endswith("/retry"):
                self.close_connection = True
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                principal = self._document_role(query, "check:approve")
                result = self.server.state.imports.retry(principal, path.split("/")[-2])
                return self._send(202, {"ok": True, "result": result})
            if path == "/api/audit/excel-bom":
                self.close_connection = True
                return self._audit_upload()
            if path in p3_api.PATHS:
                self.close_connection = True
                return self._p3_post(path)
            body = self._body()
            return self._api_post(path, body)
        except adapters.WorkbenchRefused as exc:
            return self._send(*refusal_response(exc))
        except document_import.Problem as exc:
            return self._error(exc.status, exc.code, str(exc))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return self._internal_error()

    def _p3_post(self, path):
        if (self.server.server_address[0] not in p3_api.LOOPBACK_HOSTS
                or self.client_address[0] not in p3_api.LOOPBACK_HOSTS
                or not p3_api.local_host_header(self.headers.get("Host", ""))
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            return self._error(403, "local_only", "P3 演示接口仅接受本机请求")
        if self.headers.get_content_type() != "application/json":
            return self._error(415, "unsupported_media_type", "请求体须为 application/json")
        length = self.headers.get("Content-Length", "")
        if (not length.isascii() or not length.isdigit() or len(length) > 5
                or self.headers.get("Transfer-Encoding") is not None):
            return self._error(400, "invalid_length", "请提供有效的 Content-Length")
        body = self._body(max_bytes=16_384)
        return self._send(*p3_api.answer(path, body, self.server.state.chatbi_role))

    # ------------------------------------------------------------- static files
    def _static(self, relative, root=STATIC_DIR):
        target = (root / relative).resolve()
        if root.resolve() not in target.parents:
            raise adapters.WorkbenchRefused("bad_path", "路径越界")
        if not target.is_file():
            raise FileNotFoundError(relative)
        ctype = "application/javascript" if target.suffix in (".js", ".mjs") else (
            mimetypes.guess_type(str(target))[0] or "application/octet-stream")
        if ctype.startswith("text/") or ctype == "application/javascript":
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # --------------------------------------------------------------- GET /api
    def _api_get(self, path, query):
        store = self.server.state.store_path
        principal = query.get("principal", "tech:demo")

        if (path == "/api/product/documents" or path.startswith("/api/product/documents/")
                or path.startswith("/api/product/parse-jobs/")):
            return self._document_get(path, query)

        if path == "/api/audit/demo-document":
            self._audit_local_access()
            return self._send(200, audit_api.handle_demo_pdf(store, query.get("version")), "application/pdf")

        if path == "/api/audit/scopes":
            self._audit_local_access()
            return self._send(200, audit_api.handle_audit_scopes(store))

        if path == "/api/health":
            # Liveness only: is this process up and answering. Stays 200 even
            # when the W3 material is missing, because a missing directory is
            # not a dead process.
            return self._send(200, {
                "ok": True, "store": "business_store",
                "store_exists": store.is_file(),
                "python": sys.version.split()[0],
            })

        if path == "/api/ready":
            # Readiness: can this process do its job in the mode it started in.
            # Read-only -- probing never creates a store, a directory or a table,
            # so a NOT_READY answer cannot repair itself behind the caller.
            mode = runtime_mode()
            checks = readiness_checks(mode, store)
            reasons = [c["detail"] for c in checks if not c["ok"]]
            payload = {"ok": not reasons, "mode": mode, "checks": checks,
                       "capabilities": {"catalogue_file_available": (
                           pr_config.W3_VERSIONS_DB.is_file()
                           and os.access(str(pr_config.W3_VERSIONS_DB), os.R_OK)),
                           "audit_catalogue_file_available": (
                               Path(audit_api.configured_catalogue()).is_file()
                               and os.access(str(audit_api.configured_catalogue()), os.R_OK))}}
            if reasons:
                payload["reasons"] = reasons
                return self._send(503, payload)
            return self._send(200, payload)

        if path == "/api/identity":
            # Every id the demo knows, with the permissions the SERVICE grants.
            known = []
            for pid in ("tech:demo", "eng:demo", "auditor:demo"):
                known.append(adapters.resolve_principal(pid))
            return self._send(200, {
                "ok": True,
                "principals": known,
                "current": adapters.resolve_principal(principal),
            })

        if path == "/api/assets":
            return self._send(200, {"ok": True, "result": adapters.list_assets(store, principal)})

        if path == "/api/product/catalogue":
            return self._send(200, {"ok": True, "result": adapters.product_catalogue(
                query.get("version"), query.get("configuration"), query.get("principal"))})

        if path == "/api/product/assembly-links":
            return self._send(200, {"ok": True, "result": adapters.product_assembly_links(
                query.get("version"), query.get("configuration"), principal)})

        if path == "/api/product/drawing-check":
            return self._send(200, {"ok": True, "result": adapters.product_drawing_check(
                query.get("assemblies"), query.get("version"), query.get("configuration"), principal)})

        if path == "/api/product/bom":
            return self._send(200, {"ok": True, "result": adapters.product_bom(
                query.get("assembly"), query.get("version"), query.get("configuration"),
                query.get("principal"))})

        if path == "/api/product/overview":
            return self._send(200, {"ok": True, "result": adapters.product_overview(
                store, query.get("version"), query.get("principal"))})

        if path == "/api/product/audit":
            return self._send(200, {"ok": True, "result": product_audit.catalogue(
                store, query.get("principal"), query.get("reference"), query.get("page"))})

        if path.startswith("/api/product/audit/"):
            detail = product_audit.detail(store, query.get("principal"),
                                          unquote(path.removeprefix("/api/product/audit/")))
            if not detail["found"]:
                return self._error(404, "case_not_found", "没有找到这条维修审计记录")
            return self._send(200, {"ok": True, "result": detail})

        if path == "/api/product/requests":
            return self._send(200, {"ok": True, "result": adapters.product_request_queue(
                store, query.get("status"), query.get("page"), query.get("principal"))})

        if path.startswith("/api/product/requests/"):
            return self._send(200, {"ok": True, "result": adapters.product_request(
                store, unquote(path.removeprefix("/api/product/requests/")), query.get("principal"))})

        if path.startswith("/api/product/work-orders/"):
            return self._send(200, {"ok": True, "result": adapters.product_work_order(
                store, unquote(path.removeprefix("/api/product/work-orders/")), query.get("principal"))})

        if path == "/api/inventory-risk":
            return self._send(200, {"ok": True, "result": adapters.ask_inventory_risk(
                query.get("question", ""), query.get("principal"))})

        if path == "/api/work-order-impact":
            return self._send(200, {"ok": True, "result": adapters.find_work_order_impact(
                store, query.get("part_number"), query.get("version"), query.get("principal"))})

        if path == "/api/engineering-change":
            return self._send(200, {"ok": True, "result": adapters.compare_engineering_change(
                store, query.get("assembly"), query.get("position"), query.get("principal"))})

        if path == "/api/asset":
            return self._send(200, {"ok": True, "result": adapters.resolve_asset(
                store, query.get("asset_id", ""), query.get("text", ""),
                query.get("version"), principal)})

        if path == "/api/search":
            return self._send(200, {"ok": True, "result": adapters.search_candidates(
                query.get("text", ""), query.get("configuration"),
                query.get("version"), principal,
                asset_id=query.get("asset_id"), store_path=store)})

        if path == "/api/bom":
            return self._send(200, {"ok": True, "result": adapters.bom_rows(
                query.get("assembly", ""), query.get("version"),
                query.get("configuration"), principal)})

        if path == "/api/drawing":
            return self._send(200, {"ok": True, "result": adapters.drawing_page(
                query.get("assembly", ""), query.get("version"), principal,
                occurrence_id=query.get("occurrence"))})

        if path == "/api/leader-preview":
            # PR-DRAWING-WORKBENCH: candidate leader overlay for the BOM row the
            # browser has selected. Read-only; the occurrence must already be
            # bound, and every refusal comes back as a reason plus zero overlay.
            return self._send(200, {"ok": True, "result": adapters.leader_preview(
                query.get("occurrence", ""), query.get("version"), principal,
                require_demo_permission=True)})

        if path == "/api/evidence":
            return self._send(200, {"ok": True, "result": adapters.occurrence_evidence(
                query.get("occurrence", ""), query.get("version"), principal)})

        if path == "/api/page":
            # Real catalogue page, rendered as PNG. Gated by public_demo.
            return self._send(200, {"ok": True, "result": adapters.render_page(
                query.get("version"), query.get("page"),
                int(query.get("dpi") or 150), principal)})

        if path == "/api/row":
            # Resolve the BOM row a position names, BEFORE any confirmation is
            # written. Read-only; refuses ambiguity instead of guessing.
            return self._send(200, {"ok": True, "result": adapters.resolve_row(
                version=query.get("version"),
                assembly_number=query.get("assembly", ""),
                position=query.get("position", ""),
                configuration=query.get("configuration"),
                principal_id=principal)})

        if path == "/api/case-state":
            return self._send(200, {"ok": True, "result": adapters.case_state(
                store, query.get("case_id", ""), principal)})

        if path == "/api/workorder":
            return self._send(200, {"ok": True, "result": adapters.work_order_chain(
                store, query.get("work_order_id", ""), principal)})

        if path == "/api/overview":
            return self._send(200, {"ok": True, "result": adapters.workflow_overview(store)})

        if path == "/api/request":
            return self._send(200, {"ok": True, "result": adapters.read_request(
                store, query.get("request_id", ""), principal)})

        if path == "/api/trace":
            return self._send(200, {"ok": True, "result": adapters.trace_chain(
                store, query.get("case_id", ""), query.get("request_id"), principal)})

        if path == "/api/reconcile":
            return self._send(200, {"ok": True, "result": adapters.reconcile(store, principal)})

        raise adapters.WorkbenchRefused("not_found", "没有这个接口: %s" % path)

    # -------------------------------------------------------------- POST /api
    def _api_post(self, path, body):
        store = self.server.state.store_path
        principal = body.get("principal_id") or "tech:demo"
        # Refusals are business answers, not crashes. They are converted HERE (not
        # only in do_POST) because callers such as the acceptance probe invoke
        # _api_post directly and expect to inspect the answer.
        try:
            if path == "/api/product/request-action":
                action = body.get("action")
                if action not in adapters.REQUEST_ACTIONS:
                    raise adapters.WorkbenchRefused(
                        "invalid_request_action", "请选择审批、提报、撤回或驳回",
                        allowed=sorted(adapters.REQUEST_ACTIONS))
                operation = None
                if action == "submit":
                    try:
                        operation = str(UUID(str(body.get("operation_id"))))
                    except ValueError as exc:
                        raise adapters.WorkbenchRefused("operation_required", "缺少有效的提报操作编号") from exc
                with self.server.state.lock:
                    result = adapters.product_request_action(store, body.get("request_id"),
                                                             body.get("principal_id"), action, operation,
                                                             body.get("reason"))
                return self._send(200, {"ok": True, "result": result})

            if path in ("/api/case", "/api/product/case"):
                if path == "/api/product/case":
                    principal = body.get("principal_id")
                    adapters.require_permission(principal, "check:approve")
                    if body.get("confirmed_by") != principal:
                        raise adapters.WorkbenchRefused(
                            "not_authorised", "申请必须由当前工程师本人确认")
                    try:
                        operation = str(UUID(str(body.get("operation_id"))))
                    except ValueError as exc:
                        raise adapters.WorkbenchRefused("operation_required", "缺少有效的申请操作编号") from exc
                    body = dict(body, thread="PR1-" + operation, operation_id=operation)
                # Model inference is outside the store lock. Only a new, unconfirmed
                # observation can request a model intent, after permission checks.
                routed_intent = None
                if body.get("text") and not body.get("confirmed_by"):
                    adapters.require_permission(principal, "case:observe")
                    routed_intent = model_routing.lookup_intent(
                        body["text"], contextual=bool(body.get("asset_id")))
                with self.server.state.lock:
                    result = adapters.replay_product_request(store, body) if path == "/api/product/case" else None
                    if result is None:
                        result = adapters.run_request(
                            store,
                            text=body.get("text") or "",
                            thread=body.get("thread") or "WORKBENCH",
                            principal_id=principal,
                            confirmed_by=body.get("confirmed_by"),
                            configuration=body.get("configuration"),
                            version=body.get("version"),
                            position=body.get("position"),
                            quantity=body.get("quantity"),
                            operation_id=body.get("operation_id"),
                            # Verify the browser's evidence against the claimed
                            # edition and this revision's engineering check.
                            occurrence_id=body.get("occurrence_id"),
                            evidence_id=body.get("evidence_id"),
                            document_version_id=body.get("document_version_id"),
                            asset_id=body.get("asset_id"),
                            routed_intent=routed_intent,
                            supersedes_request_id=body.get("supersedes_request_id"),
                        )
                return self._send(200, {"ok": True, "result": result})

            if path == "/api/asset/retrofit":
                with self.server.state.lock:
                    result = adapters.update_asset_retrofit(store, body, principal)
                return self._send(200, {"ok": True, "result": result})

            if path == "/api/approve":
                with self.server.state.lock:
                    result = adapters.approve(store, body.get("request_id"),
                                              principal, body.get("version"))
                return self._send(200, {"ok": True, "result": result})

            if path == "/api/submit":
                with self.server.state.lock:
                    result = adapters.submit(
                        store, body.get("request_id"), principal,
                        body.get("version"), body.get("operation_id"),
                        bool(body.get("simulate_lost_reply")))
                return self._send(200, {"ok": True, "result": result})

            raise adapters.WorkbenchRefused("not_found", "没有这个接口: %s" % path)
        except adapters.WorkbenchRefused as exc:
            return self._send(*refusal_response(exc))


def build_server(store_path=None, host="127.0.0.1", port=8765, frontend_dir=None, *,
                 chatbi_role="technician"):
    if frontend_dir and host not in ("127.0.0.1", "localhost"):
        raise ValueError("新版演示工作台只允许监听回环地址")
    if frontend_dir and not (Path(frontend_dir) / "index.html").is_file():
        raise ValueError("找不到前端产物，请先运行 npm run build")
    if chatbi_role not in p3_api.CHATBI_ROLES:
        raise ValueError("ChatBI 角色必须由服务启动配置指定")
    state = State(store_path or DEFAULT_STORE, frontend_dir, chatbi_role)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.state = state
    state.imports.recover()
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="workbench", description="PartResolver R09 浏览器查件工作台（本地模拟）")
    parser.add_argument("--store", default=None,
                        help="业务库路径；默认 %s" % DEFAULT_STORE)
    parser.add_argument("--host", default="127.0.0.1", help="默认只监听回环地址")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--frontend", type=Path, help="新版前端构建目录，例如 frontend/dist")
    parser.add_argument("--allow-non-loopback", action="store_true",
                        help="显式允许绑定非回环地址（局域网暴露本机模拟数据，风险自负）")
    parser.add_argument("--chatbi-role", choices=p3_api.CHATBI_ROLES, default="technician",
                        help="P3 本机合成库的固定查询角色")
    args = parser.parse_args(argv)

    # This server carries simulated business data and accepts writes, so a
    # non-loopback bind is a deliberate act, never a side effect of typing an
    # address. Without the flag it refuses to start rather than warning and
    # continuing, because a warning on stderr is invisible in a background job.
    if args.host not in LOOPBACK_HOSTS and not args.allow_non_loopback:
        print("拒绝启动：服务含模拟业务数据并接受写操作，只应监听回环地址。"
              "如确需绑定 %s，请显式加 --allow-non-loopback。" % args.host,
              file=sys.stderr)
        return 2
    if args.host not in LOOPBACK_HOSTS:
        print("警告：已按 --allow-non-loopback 绑定 %s，局域网可访问本服务。"
              % args.host, file=sys.stderr)

    try:
        httpd = build_server(args.store, args.host, args.port, args.frontend,
                             chatbi_role=args.chatbi_role)
    except ValueError as exc:
        parser.error(str(exc))
    url = "http://%s:%d/" % (args.host, args.port)
    print("PartResolver R09 工作台已启动")
    print("  地址：%s" % url)
    print("  业务库：%s" % httpd.state.store_path)
    print("  停止：Ctrl+C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
