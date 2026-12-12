"""Execute bounded model plans. Business tools own parameters and evidence."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from partresolver.query_guard import repair_model_json

from . import observability, routing

MODELS = {routing.LIGHT: "deepseek-flash", routing.FLAGSHIP: "deepseek-v4-pro"}
# USD per million tokens, peak tariffs. This is a comparable estimate, not an invoice.
PEAK_USD_PER_MILLION = {
    "deepseek-flash": (0.006, 0.30, 1.20),
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
}
PRICING_SOURCE = "https://api-docs.deepseek.com/quick_start/pricing/"
_ACTIONS = ("lookup_part", "list_bom", "low_stock", "stock_for_part",
            "work_order_impact", "compare_slot", "clarify")
_INSTRUCTIONS = (
    "Classify the workbench request into exactly one allowed action: "
    + ", ".join(_ACTIONS) +
    '. Return only JSON {"action":"..."}. Never provide facts, IDs, or tool arguments. '
    "Use clarify for multiple conflicting slots, writes, or missing required arguments. "
    "Masked field values represent present arguments. Compare one exact slot with compare_slot. "
    "Confirmed work orders for one identified part and version use work_order_impact. "
    "For a stock threshold across multiple parts use low_stock, for requested quantity of one part use stock_for_part."
)
_REDACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")


def enabled():
    return os.getenv("PR_MODEL_PROVIDER", "local") == "deepseek"


def api_key():
    if os.getenv("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"]
    path = Path(os.getenv("PR_CREDENTIALS_PATH") or
                Path(__file__).resolve().parents[2] / "API_KEY/credentials.json")
    return json.loads(path.read_text(encoding="utf-8-sig"))["providers"]["deepseek"]["api_key"]


def redact(text):
    return _REDACT.sub("[field]", str(text or ""))[:320]


def _usage(model, raw):
    try:
        prompt, completion = raw["prompt_tokens"], raw["completion_tokens"]
        hit = raw["prompt_cache_hit_tokens"]
        miss = raw["prompt_cache_miss_tokens"]
    except (KeyError, TypeError):
        return None
    if any(type(n) is not int or n < 0 for n in (prompt, completion, hit, miss)) or hit + miss != prompt:
        return None
    hit_rate, miss_rate, output_rate = PEAK_USD_PER_MILLION[model]
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "cache_hit_tokens": hit, "cache_miss_tokens": miss,
            "estimated_cost_usd": (hit * hit_rate + miss * miss_rate + completion * output_rate) / 1e6}


def _call(model, description, allowed):
    usage = None
    outcome = "transport_error"
    try:
        key = api_key()
        body = {
            "model": model, "thinking": {"type": "disabled"}, "max_tokens": 64,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": _INSTRUCTIONS},
                         {"role": "user", "content": description}],
        }
        req = Request("https://api.deepseek.com/chat/completions", data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with observability.stage("llm_ms"):
            with urlopen(req, timeout=6) as response:
                payload = json.load(response)
        outcome = "invalid_plan"
        if not isinstance(payload, dict):
            return None
        usage = _usage(model, payload.get("usage"))
        choice = payload["choices"][0]
        plan, _ = repair_model_json(choice["message"]["content"])
        if (choice["finish_reason"] == "stop" and isinstance(plan, dict)
                and plan.keys() == {"action"} and isinstance(plan["action"], str)
                and plan["action"] in allowed):
            outcome = "accepted"
            return plan["action"]
    except HTTPError as exc:
        outcome = "http_%d" % exc.code
        exc.close()
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        pass
    finally:
        observability.record_model_call(model, outcome, usage)
    return None


def plan(decision, description, allowed, fallback):
    """Accept only actions the caller can safely execute; fall back to its local plan."""
    ledger = observability.current()
    if ledger is not None:
        ledger.record.update(planned_tier=decision.tier, route_reason=decision.reason)
    if decision.tier == routing.DETERMINISTIC:
        return fallback
    if not enabled():
        if ledger is not None:
            ledger.record["route_reason"] = "local_provider"
        return fallback
    if ledger is not None:
        ledger.record["route_tier"] = decision.tier
    action = _call(MODELS[decision.tier], description, allowed)
    if action is None and decision.tier == routing.LIGHT:
        if ledger is not None:
            ledger.record.update(route_tier=routing.FLAGSHIP, route_reason="light_plan_rejected")
        action = _call(MODELS[routing.FLAGSHIP], description, allowed)
    if ledger is not None:
        ledger.record["fallback_used"] = action is None
    return action if action is not None else fallback


def execute_business(action, description, handler, *arguments):
    # The typed endpoint fixes the operation and preserves existing refusal bodies.
    operations = {action: handler}
    selected = plan(routing.business_route(action), description, operations, action)
    with observability.stage("retrieval_ms"):
        return operations[selected](*arguments)


def lookup_intent(text, *, contextual=False, fallback=None):
    decision = routing.classify(text, contextual=contextual)
    return plan(decision, "Parts workbench: " + redact(text),
                {"lookup_part", "list_bom", "clarify"}, fallback)
