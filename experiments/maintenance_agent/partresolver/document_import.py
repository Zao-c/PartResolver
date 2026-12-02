"""Local document imports, owned by the current demo engineer."""
import hashlib
import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import bom_page, case, sources

MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 100
MAX_ROWS = 10000
SCHEMA = """
CREATE TABLE IF NOT EXISTS document_import (
    document_id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL,
    UNIQUE (owner, title)
);
CREATE TABLE IF NOT EXISTS document_import_version (
    version_id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES document_import(document_id),
    edition TEXT NOT NULL, sha256 TEXT NOT NULL, pdf BLOB NOT NULL, page_count INTEGER NOT NULL,
    filename TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (document_id, edition), UNIQUE (document_id, sha256)
);
CREATE TABLE IF NOT EXISTS document_parse_job (
    job_id TEXT PRIMARY KEY, version_id TEXT NOT NULL UNIQUE REFERENCES document_import_version(version_id),
    status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
    attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
    error_code TEXT, result_json TEXT
);
"""
METADATA = """
SELECT d.document_id, d.title, v.version_id, v.edition, v.sha256, v.page_count, v.filename,
       v.created_at, j.job_id, j.status, j.attempts, j.updated_at, j.error_code
FROM document_import d
JOIN document_import_version v USING(document_id)
JOIN document_parse_job j USING(version_id)
"""


class Problem(ValueError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _available(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='document_import' AND type='table'").fetchone()


def _validated_pdf(content):
    if not content.startswith(b"%PDF-"):
        raise Problem("invalid_pdf", "请选择不超过 20 MiB 的 PDF 文件")
    import fitz
    try:
        with fitz.open(stream=content, filetype="pdf") as doc:
            if doc.needs_pass:
                raise Problem("pdf_encrypted", "无法导入需要密码的 PDF")
            if not 0 < doc.page_count <= MAX_PAGES:
                raise Problem("pdf_page_limit", "本地导入支持 1 至 100 页")
            return doc.page_count
    except (fitz.FileDataError, RuntimeError) as exc:
        raise Problem("invalid_pdf", "该文件无法作为 PDF 打开") from exc


class Imports:
    def __init__(self, store):
        self.store = Path(store)
        self.lock = threading.Lock()
        self.worker = None

    @contextmanager
    def _write(self):
        self.store.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.store, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn

    @contextmanager
    def _read(self):
        if not self.store.is_file():
            yield None
            return
        with closing(case.open_store_readonly(self.store)) as conn:
            yield conn if _available(conn) else None

    def list(self, owner, search, offset):
        with self._read() as conn:
            if conn is None:
                return {"items": [], "total": 0}
            where = " WHERE d.owner=? AND instr(lower(d.title), lower(?)) > 0" if search else " WHERE d.owner=?"
            params = (owner, search) if search else (owner,)
            total = conn.execute("SELECT count(*) FROM (" + METADATA + where + ")", params).fetchone()[0]
            items = conn.execute(METADATA + where + " ORDER BY v.created_at DESC, v.version_id LIMIT 25 OFFSET ?",
                                 (*params, offset))
            return {"items": [dict(item) for item in items], "total": total}

    def import_pdf(self, owner, filename, title, edition, content):
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1][:128]
        title, edition = title.strip(), edition.strip()
        if not filename.lower().endswith(".pdf") or not title or len(title) > 100:
            raise Problem("invalid_document", "请填写文档标题并选择 PDF")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", edition):
            raise Problem("invalid_edition", "版次须使用不超过 32 个字母、数字、短横或点")
        if not isinstance(content, bytes) or not 0 < len(content) <= MAX_BYTES:
            raise Problem("invalid_pdf", "请选择不超过 20 MiB 的 PDF 文件")
        sha = hashlib.sha256(content).hexdigest()
        registry = sources.load_registry()
        if any(item.get("kind") == "industrial_manual_pdf" and item.get("sha256") == sha
               for item in registry.get("entries", [])):
            raise Problem("controlled_source", "该文件已登记为受控手册，请使用授权单页入口", 403)
        count = _validated_pdf(content)
        with self._write() as conn:
            document = conn.execute("SELECT document_id FROM document_import WHERE owner=? AND title=?",
                                    (owner, title)).fetchone()
            if document:
                doc_id = document["document_id"]
                previous = conn.execute(METADATA + " WHERE d.document_id=? AND v.sha256=?",
                                        (doc_id, sha)).fetchone()
                if previous:
                    return {**dict(previous), "duplicate": True}
                if conn.execute("SELECT 1 FROM document_import_version WHERE document_id=? AND edition=?",
                                (doc_id, edition)).fetchone():
                    raise Problem("edition_conflict", "该版次已有不同内容，请填写新版本号", 409)
            else:
                doc_id = uuid4().hex
                conn.execute("INSERT INTO document_import VALUES (?,?,?)", (doc_id, owner, title))
            now, version, job = _now(), uuid4().hex, uuid4().hex
            conn.execute("INSERT INTO document_import_version VALUES (?,?,?,?,?,?,?,?)",
                         (version, doc_id, edition, sha, content, count, filename, now))
            conn.execute("INSERT INTO document_parse_job (job_id,version_id,status,updated_at) VALUES (?,?,'queued',?)",
                         (job, version, now))
            result = dict(conn.execute(METADATA + " WHERE v.version_id=?", (version,)).fetchone())
        self.launch()
        return {**result, "duplicate": False}

    def _record(self, conn, owner, where, params):
        row = conn.execute(METADATA + " WHERE d.owner=? AND " + where, (owner, *params)).fetchone() if conn else None
        if row is None:
            raise Problem("document_unavailable", "当前身份没有这份资料", 404)
        return dict(row)

    def version(self, owner, document, version):
        with self._read() as conn:
            result = self._record(conn, owner, "d.document_id=? AND v.version_id=?", (document, version))
            recorded = conn.execute("SELECT result_json FROM document_parse_job WHERE job_id=?", (result["job_id"],)).fetchone()[0]
            versions = conn.execute(METADATA + " WHERE d.document_id=? ORDER BY v.created_at DESC", (document,))
            return {**result, "versions": [dict(item) for item in versions],
                    "result": json.loads(recorded) if recorded else None}

    def job(self, owner, job):
        with self._read() as conn:
            return self._record(conn, owner, "j.job_id=?", (job,))

    def pdf(self, owner, document, version):
        with self._read() as conn:
            entry = self._record(conn, owner, "d.document_id=? AND v.version_id=?", (document, version))
            content = conn.execute("SELECT pdf FROM document_import_version WHERE version_id=?", (version,)).fetchone()[0]
            if hashlib.sha256(content).hexdigest() != entry["sha256"]:
                raise Problem("source_changed", "资料校验失败，无法预览", 409)
            return content

    def retry(self, owner, job):
        # Verify ownership without opening or initializing the store on a refusal.
        self.job(owner, job)
        with self._write() as conn:
            conn.execute("UPDATE document_parse_job SET status='queued', error_code=NULL, result_json=NULL,"
                         " updated_at=? WHERE job_id=? AND status='failed'", (_now(), job))
        self.launch()
        return self.job(owner, job)

    def recover(self):
        with self._read() as conn:
            if conn is None:
                return
            pending = conn.execute("SELECT 1 FROM document_parse_job WHERE status IN ('running','queued')").fetchone()
        if pending:
            with self._write() as conn:
                conn.execute("UPDATE document_parse_job SET status='failed', error_code='interrupted',"
                             " updated_at=? WHERE status='running'", (_now(),))
            self.launch()

    def launch(self):
        with self.lock:
            if self.worker is None:
                self.worker = threading.Thread(target=self._run, daemon=True)
                self.worker.start()

    def _run(self):
        try:
            while True:
                with self.lock:
                    with self._write() as conn:
                        job = conn.execute("SELECT job_id FROM document_parse_job WHERE status='queued'"
                                           " ORDER BY updated_at, job_id LIMIT 1").fetchone()
                        if job is None:
                            self.worker = None
                            return
                        job_id = job["job_id"]
                        conn.execute("UPDATE document_parse_job SET status='running', attempts=attempts+1,"
                                     " updated_at=? WHERE job_id=?", (_now(), job_id))
                self._parse(job_id)
        finally:
            with self.lock:
                if self.worker is threading.current_thread():
                    self.worker = None

    def _parse(self, job):
        result, error = None, None
        try:
            with self._read() as conn:
                row = conn.execute("SELECT v.pdf, v.sha256 FROM document_import_version v"
                                   " JOIN document_parse_job j USING(version_id) WHERE j.job_id=?", (job,)).fetchone()
            result, error = parse_pdf(row["pdf"], row["sha256"])
        except Problem as exc:
            error = exc.code
        except Exception:
            error = "parse_error"
        with self._write() as conn:
            conn.execute("UPDATE document_parse_job SET status=?, error_code=?, result_json=?, updated_at=?"
                         " WHERE job_id=?", ("failed" if error else "succeeded", error,
                         json.dumps(result, ensure_ascii=False) if result else None, _now(), job))


def parse_pdf(content, sha):
    import fitz
    if hashlib.sha256(content).hexdigest() != sha:
        raise Problem("source_changed", "资料校验失败", 409)
    pages, rows = [], []
    with fitz.open(stream=content, filetype="pdf") as doc:
        for page, sheet in enumerate(doc, start=1):
            # Column bands are defined in the PDF's unrotated text coordinates.
            parsed = bom_page.extract_sheet(sheet, page)
            pages.append({"page": page, "status": parsed["status"], "rows": parsed.get("candidate_count", 0),
                          "rotation": sheet.rotation, "width": sheet.cropbox.width,
                          "height": sheet.cropbox.height})
            for ordinal, item in enumerate(parsed["lines"], start=1):
                rows.append({**item, "row_id": "%s:%d:%d" % (sha[:16], page, ordinal),
                             "pdf_sha256": sha})
                if len(rows) > MAX_ROWS:
                    raise Problem("row_limit", "候选行超过本地导入上限")
    error = None if rows else ("no_text_layer" if all(page["status"] == "no_text_layer" for page in pages)
                               else "no_bom_candidates")
    return {"pages": pages, "rows": rows}, error
