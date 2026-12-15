"""Transport contracts for the two local P3 services."""
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from partresolver import sources
from partresolver.sources import SourceNotAuthorized
from runtime import observability

CHATBI = "/api/chatbi/query"
EQUIPMENT_RAG = "/api/rag/ask"
PATHS = frozenset({CHATBI, EQUIPMENT_RAG})
CHATBI_ROLES = ("technician", "engineer", "auditor")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOG = logging.getLogger(__name__)


def local_host_header(value):
    try:
        return urlsplit("//" + value).hostname in LOOPBACK_HOSTS
    except ValueError:
        return False


def answer(path, body, chatbi_role):
    question = body.get("question")
    allowed_keys = {"question", "dry_run"} if path == CHATBI else {"question"}
    if set(body) - allowed_keys or not isinstance(question, str) or not 0 < len(question.strip()) <= 2000:
        fields = "question 和可选布尔值 dry_run" if path == CHATBI else "question"
        return 400, {"ok": False, "code": "invalid_question",
                     "error": f"请求字段为 {fields}，question 须为长度 1 到 2000 的字符串"}
    dry_run = body.get("dry_run", False)
    if type(dry_run) is not bool:
        return 400, {"ok": False, "code": "invalid_dry_run", "error": "dry_run 须为布尔值"}
    try:
        if path == CHATBI:
            from partresolver.chatbi import ChatBI
            from partresolver.chatbi_data import create_demo_snapshot

            # The small synthetic snapshot is published before opening a read handle.
            # Its lifetime is the request, so it cannot be stale or shared with a writer.
            with TemporaryDirectory(prefix="partresolver-p3-") as directory:
                with observability.stage("retrieval_ms"):
                    snapshot = create_demo_snapshot(Path(directory) / "demo.sqlite")
                seed = sources.entry(sources.ActiveRegistry.get(), "SYN:CHATBI:P3@1")
                status = (seed.get("permissions") or {}).get("model_processing")
                result = ChatBI(snapshot, source_status=status).query(question, role=chatbi_role, dry_run=dry_run)
        else:
            from partresolver.grounded_rag import ask

            with observability.stage("retrieval_ms"):
                result = ask(question)
    except ModuleNotFoundError as exc:
        if exc.name not in {"sqlglot", "fitz", "pymupdf", "openpyxl"}:
            raise
        return 503, {"ok": False, "code": "dependency_missing",
                     "error": "请在项目根目录运行 python -m pip install -e . 安装运行依赖"}
    except SourceNotAuthorized:
        _LOG.warning("P3 source denied by the local registry")
        return 403, {"ok": False, "code": "source_not_authorized", "error": "当前资料未授权读取"}
    except Exception:
        _LOG.exception("P3 local service failed")
        return 500, {"ok": False, "code": "p3_service_error", "error": "本机 P3 服务暂不可用"}

    ledger = observability.current()
    if ledger is not None:
        ledger.record["business_status"] = result["status"]
        if path == CHATBI and result.get("refusal_code"):
            ledger.record["refusal_code"] = result["refusal_code"]
    return 200, {"ok": result["status"] in {"ok", "answered"}, "result": result}
