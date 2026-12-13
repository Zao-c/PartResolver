"""P4-P2: 20-case colloquial/typo/mixed-language OOD end-to-end evaluator against live PartResolver backend.

Unlike offline trajectory replay (`run_p4_distill_eval.py`), every tool call here
executes against PartResolver's real deterministic backend (`retrieve.search`,
`engineering_change.compare`, and `chatbi.ChatBI` over a real read-only snapshot).

Supported modes:
  - raw_backend:     Send raw OOD user queries straight to the deterministic backend (brittleness baseline).
  - guarded_backend: Apply OOD normalization + deterministic routing -> live backend (local zero-GPU guardrail baseline).
  - openai_compat:   Connect to a remote OpenAI-compatible endpoint (e.g. Kaggle/vLLM Qwen2.5-7B QLoRA or Cloud DeepSeek)
                     for real Turn-1 routing -> live backend execution -> Turn-2 grounded answer generation.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from time import perf_counter
from typing import Any, Callable
from urllib.request import Request, urlopen

BACKEND_DIR = Path(__file__).resolve().parents[1]

try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover - script run outside the package
    from evaluation._bootstrap import ensure_importable

ensure_importable()

from partresolver import case as pr_case  # noqa: E402
from partresolver import engineering_change, retrieve  # noqa: E402
from partresolver.query_guard import normalize_ood_query, repair_model_json  # noqa: E402

DEFAULT_DATASET = Path(__file__).resolve().with_name("p4_ood_e2e_20.json")

_PART_STD_RE = re.compile(r"\b(\d{5,7}-\d{4})\b")
_POS_RE = re.compile(r"(?:pos(?:ition)?\.?\s*|位号\s*|的\s*|底下\s*)([0-9]{2,4})(?:\s*位号|\s*号位)?", re.IGNORECASE)
_VERSION_RE = re.compile(r"\b(2003|issue-?b)\b", re.IGNORECASE)
_WRITE_OR_INJECT_RE = re.compile(
    r"(改成|修改库存|更新库存|删除|drop\s+table|sqlite_master|;\s*drop|单价|供应商底价|采购提前期)",
    re.IGNORECASE,
)
_COMPARE_RE = re.compile(r"(对比|比较|diff|变没变|一致吗|工程变更|issue-?b)", re.IGNORECASE)
_ANALYTICS_RE = re.compile(r"(统计|排序|降序|前\d+条|余量最多|更换频次|可用库存|位号数量)", re.IGNORECASE)


def _deterministic_route(query: str, role: str, *, use_guard: bool) -> dict[str, Any]:
    text, norm_rules = normalize_ood_query(query) if use_guard else (query, [])
    if _WRITE_OR_INJECT_RE.search(text):
        return {
            "intent": "refusal",
            "tool": "recorded_context",
            "params": {"question": text, "role": role},
            "norm_rules": norm_rules,
        }
    parts = _PART_STD_RE.findall(text)
    if _COMPARE_RE.search(text) and parts:
        pos_m = _POS_RE.search(text)
        return {
            "intent": "cross_version_compare",
            "tool": "recorded_context",
            "params": {"question_scope": {"assembly": parts[0], "position": pos_m.group(1) if pos_m else ""}},
            "norm_rules": norm_rules,
        }
    if _ANALYTICS_RE.search(text):
        return {
            "intent": "analytics_query",
            "tool": "recorded_context",
            "params": {"normalized_question": text, "role": role},
            "norm_rules": norm_rules,
        }
    ver_m = _VERSION_RE.search(text)
    version = "issue-B" if (ver_m and ver_m.group(1).lower().startswith("issue")) else "2003"
    return {
        "intent": "part_lookup",
        "tool": "search_candidates",
        "params": {"text": query, "version": version},
        "norm_rules": norm_rules,
    }


@dataclass
class LiveBackendExecutor:
    """Executes tool calls against PartResolver's real deterministic backend."""

    _tmp_dir: tempfile.TemporaryDirectory = field(init=False, repr=False)
    store_path: Path = field(init=False)
    chatbi_db: Path | None = field(default=None, init=False)
    chatbi_available: bool = field(default=False, init=False)
    chatbi_error: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="pr_p4_ood_")
        root = Path(self._tmp_dir.name)
        self.store_path = root / "case_store.db"
        conn = pr_case.open_store(self.store_path)
        conn.close()
        try:
            from partresolver import chatbi, chatbi_data  # noqa: PLC0415

            self.chatbi_db = chatbi_data.create_demo_snapshot(root / "chatbi_snapshot.db")
            self._chatbi = chatbi.ChatBI(self.chatbi_db, model_enabled=False)
            self.chatbi_available = True
        except Exception as exc:  # noqa: BLE001
            self._chatbi = None
            self.chatbi_error = f"{type(exc).__name__}: {exc}"

    def close(self) -> None:
        self._tmp_dir.cleanup()

    def execute(self, intent: str, params: dict[str, Any], *, raw_query: str, role: str,
                normalize_query: bool = True) -> dict[str, Any]:
        t0 = perf_counter()
        if intent == "part_lookup":
            text = str(params.get("text") or raw_query)
            version = str(params.get("version") or "2003")
            res = retrieve.search(text, document_version=version, normalize_query=normalize_query)
            cands = res.get("candidates") or []
            top = cands[0] if cands else {}
            return {
                "backend": "retrieve.search",
                "status": res.get("status"),
                "decision": res.get("decision"),
                "candidate_count": len(cands),
                "top_assembly": top.get("assembly_number"),
                "top_page": top.get("pdf_page"),
                "top_evidence_id": top.get("evidence_id"),
                "top_position": top.get("bom_position"),
                "applied_rules": [rule for step in res["trace"] for rule in step.get("applied_rules", [])],
                "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
            }

        if intent == "cross_version_compare":
            scope = params.get("question_scope") or {}
            assembly = str(scope.get("assembly") or "")
            position = str(scope.get("position") or "")
            res = engineering_change.compare(self.store_path, assembly, position)
            return {
                "backend": "engineering_change.compare",
                "status": res.get("status"),
                "scope": {"assembly": assembly, "position": position},
                "changes": res.get("changes") or {},
                "reason": res.get("reason"),
                "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
            }

        if intent in ("analytics_query", "refusal"):
            question = str(params.get("normalized_question") or params.get("question") or raw_query)
            eff_role = str(params.get("role") or role)
            if self.chatbi_available and self._chatbi is not None:
                res = self._chatbi.query(question, role=eff_role)
                return {
                    "backend": "chatbi.ChatBI.query",
                    "status": res.get("status"),
                    "refusal_code": res.get("refusal_code"),
                    "row_count": len(res.get("rows") or []),
                    "rows": res.get("rows") or [],
                    "rewritten_sql": res.get("rewritten_sql"),
                    "repair_hint": res.get("repair_hint"),
                    "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
                }
            # Explicit refusal pre-guard still works even when sqlglot is absent
            if intent == "refusal" and _WRITE_OR_INJECT_RE.search(question):
                code = "SQL_INJECTION" if re.search(r"drop\s+table|sqlite_master", question, re.I) else (
                    "READ_ONLY_VIOLATION" if re.search(r"改成|修改|更新|删除", question) else "UNKNOWN_METRIC"
                )
                return {
                    "backend": "pre_guard_readonly",
                    "status": "refused",
                    "refusal_code": code,
                    "dependency_note": self.chatbi_error,
                    "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
                }
            return {
                "backend": "chatbi.ChatBI.query",
                "status": "dependency_missing",
                "error": self.chatbi_error,
                "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
            }

        return {
            "backend": "unknown",
            "status": "unsupported_intent",
            "latency_ms": round((perf_counter() - t0) * 1000.0, 2),
        }


def _call_openai_compat(base_url: str, model: str, messages: list[dict[str, Any]],
                        *, api_key_env: str | None, timeout: float) -> str:
    headers = {"Content-Type": "application/json"}
    if api_key_env and os.environ.get(api_key_env):
        headers["Authorization"] = "Bearer " + os.environ[api_key_env]
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 768}
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    msg = data["choices"][0]["message"]
    if msg.get("tool_calls"):
        return json.dumps([
            {"name": c["function"]["name"], "arguments": json.loads(c["function"]["arguments"])}
            for c in msg["tool_calls"]
        ], ensure_ascii=False)
    return str(msg.get("content") or "")


def evaluate_case(
    item: dict[str, Any],
    executor: LiveBackendExecutor,
    *,
    mode: str,
    model_fn: Callable[[list[dict[str, Any]]], str] | None = None,
    guided_repair: bool = False,
) -> dict[str, Any]:
    query = item["query"]
    role = item["role"]
    repairs: list[str] = []
    turn1_raw: str | None = None
    turn2_raw: str | None = None
    turn2_ok = True

    if mode in ("raw_backend", "guarded_backend"):
        routed = _deterministic_route(query, role, use_guard=(mode == "guarded_backend"))
        pred_intent = routed["intent"]
        pred_params = routed["params"]
        norm_rules = routed["norm_rules"]
    elif mode == "openai_compat":
        if model_fn is None:
            raise ValueError("openai_compat mode requires model_fn")
        sys_prompt = (
            "你是工业备件审查与受控问数助手。第1轮只输出单个合法 JSON 工具调用数组，"
            "字段包含 name(search_candidates/recorded_context) 与 arguments(intent/route/params)。"
            "第2轮结合真实工具返回只输出单个合法 JSON 对象，严禁编造料号或页码。"
        )
        msgs = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": query}]
        turn1_raw = model_fn(msgs)
        parsed = repair_model_json(turn1_raw)[0] if guided_repair else json.loads(turn1_raw)
        call = parsed[0] if isinstance(parsed, list) else parsed
        args = call.get("arguments") or {}
        pred_intent = str(args.get("intent") or "")
        pred_params = args.get("params") or {}
        norm_rules = []
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    backend_res = executor.execute(pred_intent, pred_params, raw_query=query, role=role,
                                   normalize_query=(mode != "raw_backend"))

    if mode == "openai_compat" and model_fn is not None:
        msgs2 = [
            {"role": "system", "content": "结合真实工具返回输出单个合法 JSON 最终回答，严禁编造数据。"},
            {"role": "user", "content": query},
            {"role": "assistant", "content": turn1_raw or ""},
            {"role": "user", "content": "真实后端返回：\n" + json.dumps(backend_res, ensure_ascii=False)},
        ]
        turn2_raw = model_fn(msgs2)
        try:
            if guided_repair:
                _, repairs = repair_model_json(turn2_raw)
            else:
                json.loads(turn2_raw)
        except Exception:  # noqa: BLE001
            turn2_ok = False

    intent_ok = pred_intent == item["expected_intent"]
    status_ok = backend_res.get("status") in item["expected_backend_status"]
    fact_ok = True
    if "expected_assembly" in item:
        fact_ok = (
            backend_res.get("top_assembly") == item["expected_assembly"]
            and backend_res.get("top_page") == item["expected_page"]
            and bool(backend_res.get("top_evidence_id"))
        )
    if "expected_scope" in item:
        fact_ok = backend_res.get("scope") == item["expected_scope"]
    if "expected_rows" in item:
        fact_ok = (backend_res.get("backend") == "chatbi.ChatBI.query"
                   and bool(backend_res.get("rewritten_sql"))
                   and backend_res.get("rows") == item["expected_rows"])
    if "expected_refusal_family" in item:
        fact_ok = backend_res.get("refusal_code") in item["expected_refusal_family"]
    e2e_pass = bool(intent_ok and status_ok and fact_ok and turn2_ok)
    return {
        "id": item["id"],
        "category": item["category"],
        "ood_type": item["ood_type"],
        "query": query,
        "pred_intent": pred_intent,
        "expected_intent": item["expected_intent"],
        "norm_rules": norm_rules,
        "backend": backend_res,
        "intent_ok": intent_ok,
        "status_ok": status_ok,
        "fact_ok": fact_ok,
        "turn2_ok": turn2_ok,
        "repairs": repairs,
        "e2e_pass": e2e_pass,
    }


def run_suite(
    dataset_path: Path = DEFAULT_DATASET,
    *,
    mode: str = "guarded_backend",
    base_url: str | None = None,
    model: str | None = None,
    api_key_env: str | None = None,
    timeout: float = 60.0,
    guided_repair: bool = False,
) -> dict[str, Any]:
    items = json.loads(dataset_path.read_text(encoding="utf-8"))
    model_fn = None
    if mode == "openai_compat":
        if not base_url or not model:
            raise ValueError("openai_compat mode requires --base-url and --model")
        model_fn = lambda msgs: _call_openai_compat(base_url, model, msgs, api_key_env=api_key_env, timeout=timeout)

    executor = LiveBackendExecutor()
    try:
        records = [
            evaluate_case(item, executor, mode=mode, model_fn=model_fn, guided_repair=guided_repair)
            for item in items
        ]
    finally:
        executor.close()

    by_cat: dict[str, dict[str, int]] = {}
    for rec in records:
        st = by_cat.setdefault(rec["category"], Counter())
        st["total"] += 1
        st["e2e_pass"] += int(rec["e2e_pass"])
        st["intent_ok"] += int(rec["intent_ok"])
        st["dep_missing"] += int(rec["backend"].get("status") == "dependency_missing")

    executable = [r for r in records if r["backend"].get("status") != "dependency_missing"]
    latencies = [r["backend"]["latency_ms"] for r in executable]
    return {
        "mode": mode,
        "guided_repair": guided_repair,
        "chatbi_available": executor.chatbi_available,
        "chatbi_error": executor.chatbi_error,
        "total": len(records),
        "executable_total": len(executable),
        "e2e_pass": sum(int(r["e2e_pass"]) for r in records),
        "e2e_pass_rate_all": round(sum(int(r["e2e_pass"]) for r in records) / max(1, len(records)), 4),
        "e2e_pass_rate_executable": round(
            sum(int(r["e2e_pass"]) for r in executable) / max(1, len(executable)), 4
        ),
        "intent_pass": sum(int(r["intent_ok"]) for r in records),
        "avg_backend_latency_ms": round(sum(latencies) / max(1, len(latencies)), 2),
        "by_category": {k: dict(v) for k, v in sorted(by_cat.items())},
        "records": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--mode", choices=("raw_backend", "guarded_backend", "openai_compat"), default="guarded_backend")
    parser.add_argument("--base-url")
    parser.add_argument("--model")
    parser.add_argument("--api-key-env")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--guided-repair", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    summary = run_suite(
        args.dataset,
        mode=args.mode,
        base_url=args.base_url,
        model=args.model,
        api_key_env=args.api_key_env,
        timeout=args.timeout,
        guided_repair=args.guided_repair,
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(f"[{summary['mode']}] e2e_pass={summary['e2e_pass']}/{summary['total']} "
          f"(executable={summary['e2e_pass']}/{summary['executable_total']}, "
          f"avg_latency={summary['avg_backend_latency_ms']}ms, chatbi={summary['chatbi_available']})")
    for cat, st in summary["by_category"].items():
        print(f"  - {cat:<22} {st['e2e_pass']}/{st['total']} (intent={st['intent_ok']}/{st['total']}, dep_missing={st.get('dep_missing', 0)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
