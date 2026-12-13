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
# Models whose prompt/completion are priced at zero. Kept beside the rate table
# so "free" is a declared fact, never a missing lookup that silently reads 0.0.
FREE_MODELS = frozenset({"gemini-3.5-flash-lite", "gemini-2.5-flash-lite"})
_FREE_MODELS_ENV = "PR_FREE_MODELS"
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
    return os.getenv("PR_MODEL_PROVIDER", "local") in {"deepseek", "openai_compat"}


def _load_credentials(path):
    """Read a credential file, or an empty mapping when it is absent or broken."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tier_env(tier):
    return "PR_LIGHT_MODEL" if tier == routing.LIGHT else "PR_FLAGSHIP_MODEL"


def _default_model(tier):
    # Endpoint-specific defaults live in one table so the sent model and the
    # priced model can never drift apart.
    if os.getenv("PR_MODEL_PROVIDER", "local") == "openai_compat":
        return "gemini-3.5-flash-lite"
    return MODELS[tier]


def _resolve_runtime_target(tier):
    """Resolve provider transport and the model actually sent, in one pass.

    Precedence: PR_LIGHT_MODEL/PR_FLAGSHIP_MODEL override > the credential
    file's own "model" field > the provider default. Returning the requested
    model alongside the transport is what lets the ledger price and name the
    call that really happened instead of the logical tier alias.
    """
    provider = os.getenv("PR_MODEL_PROVIDER", "local")
    tier_model = MODELS[tier]
    if provider == "openai_compat":
        cred_path = Path(os.getenv("PR_CREDENTIALS_PATH") or
                         Path(__file__).resolve().parents[2] / "API_KEY/gemini_aistudio.json")
        cfg = _load_credentials(cred_path)
        key = os.getenv("PR_OPENAI_API_KEY") or cfg.get("api_key") or ""
        default_base = "https://generativelanguage.googleapis.com/v1beta/openai"
        base = (os.getenv("PR_OPENAI_BASE_URL") or cfg.get("base_url") or default_base).rstrip("/")
        url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        file_model = cfg.get("model") if isinstance(cfg.get("model"), str) else None
        requested = os.getenv(_tier_env(tier)) or file_model or _default_model(tier)
        return {"provider": provider, "api_key": key, "url": url,
                "is_deepseek": False, "model": requested, "tier_model": tier_model}
    return {"provider": provider, "api_key": api_key(),
            "url": "https://api.deepseek.com/chat/completions", "is_deepseek": True,
            "model": os.getenv(_tier_env(tier)) or _default_model(tier),
            "tier_model": tier_model}


def _provider_config():
    """Backward-compatible tuple view of the deepseek transport."""
    target = _resolve_runtime_target(routing.FLAGSHIP)
    return target["api_key"], target["url"], target["is_deepseek"]


def _effective_model(model):
    """Map a logical tier alias onto the model this provider is asked for."""
    for tier in (routing.LIGHT, routing.FLAGSHIP):
        if model == MODELS[tier]:
            return _resolve_runtime_target(tier)["model"]
    return model


def api_key():
    if os.getenv("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"]
    path = Path(os.getenv("PR_CREDENTIALS_PATH") or
                Path(__file__).resolve().parents[2] / "API_KEY/credentials.json")
    return json.loads(path.read_text(encoding="utf-8-sig"))["providers"]["deepseek"]["api_key"]


def redact(text):
    return _REDACT.sub("[field]", str(text or ""))[:320]


def free_models():
    """The declared-free set, widened by PR_FREE_MODELS for local hosts."""
    extra = {name.strip() for name in (os.getenv(_FREE_MODELS_ENV) or "").split(",")
             if name.strip()}
    return FREE_MODELS | extra


def pricing_status(model):
    """Say whether a model is priced, declared free, or simply not known."""
    if model in PEAK_USD_PER_MILLION:
        return "known"
    if model in free_models():
        return "free"
    return "unknown"


def _budget_limit():
    raw = os.getenv("PR_MAX_REQUEST_BUDGET_USD")
    if not raw:
        return None
    try:
        limit = float(raw)
    except (TypeError, ValueError):
        return None
    return limit if limit >= 0 else None


def budget_exceeded(status):
    """A paid call is refused once the request has already spent its budget."""
    if status != "known":
        return False
    limit = _budget_limit()
    if limit is None:
        return False
    ledger = observability.current()
    if ledger is None:
        return False
    spent = ledger.record.get("estimated_cost_usd")
    return isinstance(spent, (int, float)) and spent >= limit


# Channels whose payload is document content leaving the machine. They fail
# closed when the caller states no authorisation: a page image, or a natural
# language question about a document, is exactly the material the source
# registry exists to protect, so "the caller forgot" must not read as consent.
_DOCUMENT_EGRESS_CHANNELS = frozenset({"vision", "chatbi"})
# Statuses that actually authorise an outbound document call. "authorized" is
# the registry's own spelling (permissions.model_processing); "approved" is what
# the older callers pass. Everything else -- pending, denied, unknown, None, any
# other string -- refuses.
_APPROVED_SOURCE_STATUSES = frozenset({"approved", "authorized"})


def _default_source_status(channel):
    """The status a channel assumes when the caller states none.

    Public hardening: the signature used to default to "approved", which turned
    "this caller omitted the argument" into "this document may leave the host".
    A document channel now assumes the strictest registry value instead. Internal
    text routing keeps "approved": it sends a redacted request description rather
    than document content, and an existing text caller must behave unchanged.
    """
    if channel in _DOCUMENT_EGRESS_CHANNELS:
        return "pending"
    return "approved"


def _source_allows_egress(source_status):
    """Only an explicitly approving status opens the gate."""
    return isinstance(source_status, str) and source_status in _APPROVED_SOURCE_STATUSES


def check_egress_allowed(channel, source_status=None):
    """The single outbound admission decision every remote caller shares.

    Channels are named so a denied call can be attributed in the ledger:
    routing (text planning), chatbi (analytics SQL) and vision (page reading).
    Offline is decided first: when the project is offline, no source status can
    open a channel.

    ``source_status`` is no longer defaulted to "approved" in the signature.
    ``None`` means "the caller stated no source status", and the channel decides
    what that means (see ``_default_source_status``). Any value the caller does
    pass -- including ``None`` on a document channel -- is judged on its own
    merits: only approved/authorized open the gate.
    """
    offline = (os.getenv("PR_OFFLINE_ONLY") or "").strip().lower() in {"1", "true", "yes", "on"}
    provider = (os.getenv("PR_MODEL_PROVIDER") or "").strip().lower()
    if offline or provider == "local":
        reason = "offline_mode"
    else:
        if source_status is None:
            source_status = _default_source_status(channel)
        if _source_allows_egress(source_status):
            return True, "allowed"
        reason = "source_not_approved"
    _record_egress(channel, False, reason)
    return False, reason


def _record_egress(channel, allowed, reason):
    ledger = observability.current()
    if ledger is None:
        return
    decisions = ledger.record.setdefault("egress_decisions", [])
    if isinstance(decisions, list):
        decisions.append({"channel": channel, "allowed": allowed, "reason": reason})


def _usage(model, raw):
    """Price one call against the model that was really requested.

    An unpriced model reports cost None and pricing_status "unknown"; folding
    it into the request total as 0.0 would claim the call was free.
    """
    try:
        prompt, completion = raw["prompt_tokens"], raw["completion_tokens"]
    except (KeyError, TypeError):
        return None
    if any(type(n) is not int or n < 0 for n in (prompt, completion)):
        return None
    hit = raw.get("prompt_cache_hit_tokens", 0)
    miss = raw.get("prompt_cache_miss_tokens", prompt)
    if any(type(n) is not int or n < 0 for n in (hit, miss)) or hit + miss != prompt:
        hit, miss = 0, prompt
    status = pricing_status(model)
    rates = PEAK_USD_PER_MILLION.get(model)
    if rates is not None:
        cost = (hit * rates[0] + miss * rates[1] + completion * rates[2]) / 1e6
    elif status == "free":
        cost = 0.0
    else:
        cost = None
    return {"model": model, "prompt_tokens": prompt, "completion_tokens": completion,
            "cache_hit_tokens": hit, "cache_miss_tokens": miss,
            "estimated_cost_usd": cost, "pricing_status": status}


def _model_text(payload):
    """Return the assistant text, or None for any shape we cannot read.

    Providers may answer with an array of content parts, an object, or a null
    message. Every one of those shapes used to raise here and became a 500;
    an unreadable answer is a plan failure, not a server failure.
    """
    if not isinstance(payload, dict):
        return None, None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, None
    choice = choices[0]
    if not isinstance(choice, dict):
        return None, None
    message = choice.get("message")
    if not isinstance(message, dict):
        return None, None
    content = message.get("content")
    if not isinstance(content, str):
        return None, None
    return content, choice.get("finish_reason")


def _call(model, description, allowed):
    usage = None
    outcome = "transport_error"
    eff_model = _effective_model(model)
    allowed_out, reason = check_egress_allowed("routing")
    try:
        if not allowed_out:
            outcome = reason
            return None
        if budget_exceeded(pricing_status(eff_model)):
            _record_egress("routing", False, "budget_exceeded")
            outcome = "budget_exceeded"
            return None
        key, url, is_deepseek = _provider_config()
        body = {
            "model": eff_model, "max_tokens": 64,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": _INSTRUCTIONS},
                         {"role": "user", "content": description}],
        }
        if is_deepseek:
            body["thinking"] = {"type": "disabled"}
        req = Request(url, data=json.dumps(body).encode(),
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        outcome = "transport_error"
        with observability.stage("llm_ms"):
            with urlopen(req, timeout=15) as response:
                payload = json.load(response)
        outcome = "invalid_plan"
        if not isinstance(payload, dict):
            return None
        usage = _usage(eff_model, payload.get("usage"))
        content, finish_reason = _model_text(payload)
        if content is None:
            return None
        plan, _ = repair_model_json(content)
        if (finish_reason == "stop" and isinstance(plan, dict)
                and plan.keys() == {"action"} and isinstance(plan["action"], str)
                and plan["action"] in allowed):
            outcome = "accepted"
            return plan["action"]
    except HTTPError as exc:
        outcome = "http_%d" % exc.code
        exc.close()
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    finally:
        observability.record_model_call(eff_model, outcome, usage)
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
