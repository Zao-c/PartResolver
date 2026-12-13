"""Score the same 50 P4 trajectories against three OpenAI-compatible endpoints."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
LABELS = ("base", "lora", "cloud")
FUNCTION_ARGUMENTS = {
    "type": "object",
    "required": ["intent", "route", "params"],
    "additionalProperties": False,
    "properties": {
        "intent": {"type": "string", "minLength": 1},
        "route": {"type": "object", "required": ["tier", "reason"], "additionalProperties": False,
                  "properties": {"tier": {"type": "string"}, "reason": {"type": "string"}}},
        "params": {"type": "object"},
    },
}
TOOL_NAMES = ("search_candidates", "recorded_context")
CALL_SCHEMA = Draft202012Validator({
    "type": "array", "minItems": 1, "items": {
        "type": "object", "required": ["name", "arguments"], "additionalProperties": False,
        "properties": {"name": {"enum": TOOL_NAMES}, "arguments": FUNCTION_ARGUMENTS},
    },
})
ANSWER_SCHEMA = Draft202012Validator({
    "type": "object",
    "properties": {
        "answer": {"type": ["object", "null"]},
        "clarification": {"type": ["object", "string", "null", "array"]},
        "positions": {"type": "array"},
        "verdict": {"type": "string"},
        "diff": {},
        "plan": {"type": "object"},
        "sql": {"type": "string"},
        "rewritten_sql": {"type": "string"},
        "refusal_code": {"type": "string", "minLength": 1},
        "message": {"type": "string"},
    },
    "anyOf": [{"required": list(keys)} for keys in (
        ("answer",), ("clarification", "positions"), ("verdict", "diff"),
        ("plan", "sql", "rewritten_sql"), ("refusal_code", "message"),
    )],
})
TOOLS = [
    {"type": "function", "function": {"name": name, "description": description,
                                      "parameters": FUNCTION_ARGUMENTS}}
    for name, description in (
        ("search_candidates", "Look up spare parts. params contains text and version."),
        ("recorded_context", "Select the offline context for comparisons, analytics, or policy refusals. "
         "params contains the comparison question_scope, or normalized_question and role for analytics, "
         "or only role for a refusal. This adapter does not execute a tool or SQL."),
    )
]


def complete(endpoint, messages, timeout):
    headers = {"Content-Type": "application/json"}
    if endpoint.get("api_key_env"):
        headers["Authorization"] = "Bearer " + os.environ[endpoint["api_key_env"]]
    url = endpoint["base_url"].rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    payload = {"model": endpoint["model"], "messages": messages, "tools": TOOLS, "temperature": 0}
    if messages[-1]["role"] == "tool":
        payload["tool_choice"] = "none"
    request = Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    return result["choices"][0]["message"], result.get("usage") or {}


def decode_calls(message):
    if message.get("tool_calls"):
        return [{"name": call["function"]["name"],
                 "arguments": json.loads(call["function"]["arguments"])}
                for call in message["tool_calls"]]
    return json.loads(message["content"])


def answer_prompt(messages, gold_calls):
    # Fixed tool context isolates answer quality from first-turn routing errors.
    calls = [{"id": f"p4_call_{index}", "type": "function",
              "function": {"name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False)}}
             for index, call in enumerate(gold_calls)]
    observation = json.loads(messages[3]["content"])
    context = observation["results"] if observation["recorded"] else [observation]
    return [
        *messages[:2], {"role": "assistant", "content": None, "tool_calls": calls},
        *({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)}
          for call, result in zip(calls, context)),
    ]


def score(calls, answer, expected_calls, expected_answer):
    valid_calls = CALL_SCHEMA.is_valid(calls)
    valid_answer = ANSWER_SCHEMA.is_valid(answer)
    refusal_code = expected_answer.get("refusal_code")
    predicted_code = answer.get("refusal_code") if isinstance(answer, dict) else None
    return {
        "schema": int(valid_calls and valid_answer),
        "intent": int(valid_calls and [call["arguments"]["intent"] for call in calls]
                      == [call["arguments"]["intent"] for call in expected_calls]),
        "tool": int(valid_calls and [(call["name"], call["arguments"]["params"]) for call in calls]
                    == [(call["name"], call["arguments"]["params"]) for call in expected_calls]),
        "refusal": int(valid_answer and predicted_code == refusal_code),
        "refusal_positive": int(bool(refusal_code) and valid_answer and predicted_code == refusal_code),
        "refusal_expected": int(bool(refusal_code)),
    }


def evaluate(rows, endpoint, timeout):
    counts = Counter()
    seconds = 0.0
    usage = Counter()
    for row in rows:
        messages = row["messages"]
        gold_calls = json.loads(messages[2]["content"])
        gold_answer = json.loads(messages[4]["content"])
        phases = [(messages[:2], decode_calls),
                  (answer_prompt(messages, gold_calls), lambda msg: json.loads(msg["content"]))]
        outputs = []
        started = perf_counter()
        for prompt, decode in phases:
            output = None
            try:
                message, tokens = complete(endpoint, prompt, timeout)
                if all(type(tokens.get(key)) is int and tokens[key] >= 0
                       for key in ("prompt_tokens", "completion_tokens")):
                    usage.update({key: tokens[key] for key in ("prompt_tokens", "completion_tokens")})
                    counts["usage_calls"] += 1
                try:
                    output = decode(message)
                except (ValueError, TypeError, KeyError):
                    counts["invalid_outputs"] += 1
            except HTTPError as error:
                counts[f"HTTP {error.code}"] += 1
            except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
                counts[type(error).__name__] += 1
            outputs.append(output)
        seconds += perf_counter() - started
        counts.update(score(*outputs, gold_calls, gold_answer))

    cost = None
    price_keys = ("input_usd_per_million", "output_usd_per_million")
    if counts["usage_calls"] == 2 * len(rows) and all(key in endpoint for key in price_keys):
        cost = (usage["prompt_tokens"] * endpoint[price_keys[0]]
                + usage["completion_tokens"] * endpoint[price_keys[1]]) / 1_000_000
    successes = {"schema", "intent", "tool", "refusal", "refusal_positive", "refusal_expected",
                 "usage_calls", "invalid_outputs"}

    def ratio(key, total):
        return f"{counts[key] / total:.1%} ({counts[key]}/{total})" if total else "—"

    return {
        "JSON Schema 合法率（两轮均通过）": ratio("schema", len(rows)),
        "意图准确率": ratio("intent", len(rows)),
        "工具名及参数准确率": ratio("tool", len(rows)),
        "拒答判定及拒答码准确率": ratio("refusal", len(rows)),
        "应拒答子集准确率": ratio("refusal_positive", counts["refusal_expected"]),
        "平均耗时（两次请求 / 条）": f"{seconds / len(rows):.3f} s",
        "无法解析的回复": str(counts["invalid_outputs"]),
        "Token 计量完整度": f"{counts['usage_calls']}/{2 * len(rows)}",
        "总估算成本（USD）": "未知" if cost is None else f"${cost:.6f}",
        "请求错误": ", ".join(f"{key} × {value}" for key, value in sorted(counts.items())
                              if key not in successes) or "0",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoints", type=Path, required=True)
    parser.add_argument("--holdout", type=Path, default=ROOT / "data/distill/p4_eval_50.jsonl")
    parser.add_argument("--only", choices=LABELS, help="Evaluate a single endpoint label (useful on single-GPU T4)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--json", type=Path, dest="json_output")
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    config = json.loads(args.endpoints.read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in args.holdout.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows:
        parser.error("Expected at least 1 held-out trajectory")
    active_labels = (args.only,) if args.only else LABELS
    for label in active_labels:
        endpoint = config[label]
        if endpoint.get("api_key_env") and not os.environ.get(endpoint["api_key_env"]):
            parser.error(f"{label}: missing environment variable {endpoint['api_key_env']}")
    reports = {label: evaluate(rows, config[label], args.timeout) for label in active_labels}
    header_map = {"base": "基座小模型", "lora": "LoRA 小模型", "cloud": "云端模型"}
    lines = [
        "| 指标 | " + " | ".join(header_map[label] for label in active_labels) + " |",
        "| --- | " + " | ".join("---" for _ in active_labels) + " |",
    ]
    first_report = reports[active_labels[0]]
    lines.extend("| " + " | ".join([metric] + [reports[label][metric] for label in active_labels]) + " |"
                 for metric in first_report)
    markdown = "\n".join(lines) + "\n"
    if args.json_output:
        args.json_output.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
    else:
        print(markdown, end="")


if __name__ == "__main__":
    main()
