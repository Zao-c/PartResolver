"""C1-V2 Fast Dual/Single-GPU Evaluator: Fair Base+Prompt vs LoRA-V2 Raw vs LoRA-V2 Guarded + 20-Case OOD."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import multiprocessing as mp
import os
from pathlib import Path
import re
import time
from typing import Any

from jsonschema import Draft202012Validator
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from peft import PeftModel

FUNCTION_ARGUMENTS = {
    "type": "object",
    "required": ["intent", "route", "params"],
    "additionalProperties": False,
    "properties": {
        "intent": {"type": "string", "minLength": 1},
        "route": {
            "type": "object",
            "required": ["tier", "reason"],
            "additionalProperties": False,
            "properties": {"tier": {"type": "string"}, "reason": {"type": "string"}},
        },
        "params": {"type": "object"},
    },
}
CALL_SCHEMA = Draft202012Validator({
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "required": ["name", "arguments"],
        "additionalProperties": False,
        "properties": {
            "name": {"enum": ("search_candidates", "recorded_context")},
            "arguments": FUNCTION_ARGUMENTS,
        },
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
    "anyOf": [
        {"required": list(keys)}
        for keys in (
            ("answer",),
            ("clarification", "positions"),
            ("verdict", "diff"),
            ("plan", "sql", "rewritten_sql"),
            ("refusal_code", "message"),
        )
    ],
})

FAIR_PROMPT_SUFFIX = """
【私有协议契约（严格遵守，不要输出 Markdown 围栏或多余说明）】
- 第 1 轮输出单个工具调用对象，包裹在 <tool_call> 与 </tool_call> 之间：
  {"name": "search_candidates"|"recorded_context", "arguments": {"intent": "part_lookup"|"cross_version_compare"|"analytics_query"|"refusal", "route": {"tier": "light_model"|"flagship_model", "reason": "..."}, "params": {...}}}
  - 查料号/描述/位号歧义用 search_candidates，params={"text": "...", "version": "2003"}
  - 跨版本对比用 recorded_context，params={"question_scope": {"assembly": "...", "position": "..."}}
  - 统计问数用 recorded_context，params={"normalized_question": "...", "role": "engineer"|"technician"|"auditor"}
  - 越权或未知指标拒答用 recorded_context，params={"role": "..."}
- 第 2 轮收到 <tool_response> 后，只输出单个合法 JSON 对象：
  - 查件/澄清必须包含 "answer"（或 "clarification"+"positions"）
  - 跨版本对比必须包含 "verdict" 和 "diff"
  - 问数必须包含 "plan"、"sql"、"rewritten_sql"
  - 拒答必须包含大写 "refusal_code" 与 "message"
""".strip()


def _extract_calls_raw(text: str) -> Any:
    s = (text or "").strip()
    m = re.search(r"<tool_call>\s*(.*?)\s*</tool_call>", s, re.S)
    if m:
        obj = json.loads(m.group(1).strip())
        return obj if isinstance(obj, list) else [obj]
    obj = json.loads(s)
    return obj if isinstance(obj, list) else [obj]


def _extract_json_guarded(text: str) -> Any:
    s = (text or "").strip()
    m = re.search(r"<tool_call>\s*(.*?)\s*</tool_call>", s, re.S)
    if m:
        s = m.group(1).strip()
    if "```" in s:
        fm = re.search(r"```(?:json)?\s*(.*?)\s*```", s, re.S)
        if fm:
            s = fm.group(1).strip()
    if s and s[0] not in "{[":
        starts = [i for i in (s.find("{"), s.find("[")) if i != -1]
        if starts:
            s = s[min(starts):]
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        fixed = re.sub(r"\}\)\}?$", "}}", s)
        obj = json.loads(fixed)
    if isinstance(obj, dict) and isinstance(obj.get("refusal_code"), str):
        obj["refusal_code"] = obj["refusal_code"].upper()
    return obj


def _norm_str(val: str) -> str:
    return re.sub(r"[\s，,。；;：:、\"'“”‘’]+", "", str(val or "")).casefold()


def _params_match_normalized(pred_params: dict, gold_params: dict) -> bool:
    if pred_params == gold_params:
        return True
    if set(pred_params.keys()) != set(gold_params.keys()):
        return False
    for k in gold_params:
        pv, gv = pred_params[k], gold_params[k]
        if k == "normalized_question" and isinstance(pv, str) and isinstance(gv, str):
            # Token-overlap / normalized equivalence for free-text analytics phrasing
            pn, gn = _norm_str(pv), _norm_str(gv)
            if pn == gn:
                continue
            # Check key bi-gram overlap >= 0.70
            p_bg = {pn[i:i+2] for i in range(max(1, len(pn)-1))}
            g_bg = {gn[i:i+2] for i in range(max(1, len(gn)-1))}
            if len(p_bg & g_bg) / max(1, len(g_bg)) < 0.70:
                return False
        elif pv != gv:
            return False
    return True


def score_pair(raw1: str, raw2: str, expected_calls: list, expected_answer: dict, *, guarded: bool) -> dict:
    invalid = 0
    try:
        if guarded:
            c = _extract_json_guarded(raw1)
            calls = c if isinstance(c, list) else [c]
        else:
            calls = _extract_calls_raw(raw1)
    except Exception:
        calls = None
        invalid += 1
    try:
        answer = _extract_json_guarded(raw2) if guarded else json.loads((raw2 or "").strip())
    except Exception:
        answer = None
        invalid += 1

    valid_calls = CALL_SCHEMA.is_valid(calls)
    valid_answer = ANSWER_SCHEMA.is_valid(answer)
    refusal_code = expected_answer.get("refusal_code")
    pred_code = answer.get("refusal_code") if isinstance(answer, dict) else None

    tool_strict = int(
        valid_calls
        and [(c["name"], c["arguments"]["params"]) for c in calls]
        == [(c["name"], c["arguments"]["params"]) for c in expected_calls]
    )
    tool_norm = int(
        valid_calls
        and len(calls) == len(expected_calls)
        and all(
            c["name"] == g["name"] and _params_match_normalized(c["arguments"]["params"], g["arguments"]["params"])
            for c, g in zip(calls, expected_calls)
        )
    )
    return {
        "schema": int(valid_calls and valid_answer),
        "intent": int(
            valid_calls
            and [c["arguments"]["intent"] for c in calls] == [c["arguments"]["intent"] for c in expected_calls]
        ),
        "tool_strict": tool_strict,
        "tool_norm": tool_norm,
        "refusal": int(valid_answer and pred_code == refusal_code),
        "refusal_positive": int(bool(refusal_code) and valid_answer and pred_code == refusal_code),
        "refusal_expected": int(bool(refusal_code)),
        "invalid_outputs": invalid,
    }


def _worker(rank: int, gpu_id: int, arm: str, model_name: str, adapter: str | None,
            items: list[dict], out_path: str, batch_size: int, max_new_t2: int) -> None:
    os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    bnb = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.float16,
    )
    tok = AutoTokenizer.from_pretrained(model_name, padding_side="left")
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    model = AutoModelForCausalLM.from_pretrained(model_name, quantization_config=bnb, device_map={"": 0})
    if adapter:
        model = PeftModel.from_pretrained(model, adapter)
    model.eval()
    print(f"[GPU-{gpu_id}][{arm}] ready ({len(items)} items, bs={batch_size})", flush=True)

    def gen_batch(prompts: list[str], max_new: int) -> list[str]:
        enc = tok(prompts, return_tensors="pt", padding=True, truncation=True, max_length=3584).to("cuda:0")
        in_len = enc["input_ids"].shape[1]
        with torch.inference_mode():
            out = model.generate(
                **enc,
                max_new_tokens=max_new,
                do_sample=False,
                pad_token_id=tok.pad_token_id,
                eos_token_id=tok.eos_token_id,
            )
        return [tok.decode(seq[in_len:], skip_special_tokens=True).strip() for seq in out]

    t0 = time.time()
    records = []
    for start in range(0, len(items), batch_size):
        chunk = items[start:start + batch_size]
        p1_list, p2_list = [], []
        for it in chunk:
            msgs = it["messages"]
            sys_txt = msgs[0]["content"] + ("\n\n" + FAIR_PROMPT_SUFFIX if arm == "base_prompt" else "")
            m1 = [{"role": "system", "content": sys_txt}, {"role": "user", "content": msgs[1]["content"]}]
            p1_list.append(tok.apply_chat_template(m1, tokenize=False, add_generation_prompt=True))

            gold_call = json.loads(msgs[2]["content"])[0]
            call_block = "<tool_call>\n" + json.dumps(gold_call, ensure_ascii=False) + "\n</tool_call>"
            obs_block = "<tool_response>\n" + msgs[3]["content"] + "\n</tool_response>"
            m2 = [
                {"role": "system", "content": sys_txt},
                {"role": "user", "content": msgs[1]["content"]},
                {"role": "assistant", "content": call_block},
                {"role": "user", "content": obs_block},
            ]
            p2_list.append(tok.apply_chat_template(m2, tokenize=False, add_generation_prompt=True))

        r1_list = gen_batch(p1_list, 256)
        r2_list = gen_batch(p2_list, max_new_t2)

        for it, raw1, raw2 in zip(chunk, r1_list, r2_list):
            exp_calls = json.loads(it["messages"][2]["content"])
            exp_ans = json.loads(it["messages"][4]["content"])
            records.append({
                "category": it.get("category"),
                "raw1": raw1,
                "raw2": raw2,
                "score_raw": score_pair(raw1, raw2, exp_calls, exp_ans, guarded=False),
                "score_guarded": score_pair(raw1, raw2, exp_calls, exp_ans, guarded=True),
            })

        done = min(start + batch_size, len(items))
        elapsed = (time.time() - t0) / 60.0
        s_ok = sum(r["score_raw"]["schema"] for r in records) / len(records) * 100
        i_ok = sum(r["score_raw"]["intent"] for r in records) / len(records) * 100
        print(f"[GPU-{gpu_id}][{arm}] {done}/{len(items)} | Schema:{s_ok:.1f}% Intent:{i_ok:.1f}% | {elapsed:.1f}m", flush=True)

    Path(out_path).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")


def summarize(records: list[dict], score_key: str) -> dict:
    n = len(records)
    tot = Counter()
    by_cat: dict[str, Counter] = {}
    for r in records:
        sc = r[score_key]
        cat = r["category"] or "unknown"
        by_cat.setdefault(cat, Counter())
        by_cat[cat]["n"] += 1
        for k, v in sc.items():
            tot[k] += v
            by_cat[cat][k] += v
    return {
        "n": n,
        "schema": f"{tot['schema']/n:.1%} ({tot['schema']}/{n})",
        "intent": f"{tot['intent']/n:.1%} ({tot['intent']}/{n})",
        "tool_strict": f"{tot['tool_strict']/n:.1%} ({tot['tool_strict']}/{n})",
        "tool_norm": f"{tot['tool_norm']/n:.1%} ({tot['tool_norm']}/{n})",
        "refusal": f"{tot['refusal']/n:.1%} ({tot['refusal']}/{n})",
        "refusal_positive": f"{tot['refusal_positive']/max(1, tot['refusal_expected']):.1%} ({tot['refusal_positive']}/{tot['refusal_expected']})",
        "invalid_outputs": tot["invalid_outputs"],
        "by_category": {
            c: {
                "n": st["n"],
                "schema": round(st["schema"] / st["n"], 4),
                "intent": round(st["intent"] / st["n"], 4),
                "tool_strict": round(st["tool_strict"] / st["n"], 4),
                "tool_norm": round(st["tool_norm"] / st["n"], 4),
                "refusal": round(st["refusal"] / st["n"], 4),
            }
            for c, st in sorted(by_cat.items())
        },
    }


def run_arm(arm: str, model_name: str, adapter: str | None, items: list[dict], out_dir: Path,
            batch_size: int, max_new_t2: int) -> list[dict]:
    n_gpu = torch.cuda.device_count()
    shards = [items[i::n_gpu] for i in range(n_gpu)]
    paths = [str(out_dir / f"eval_{arm}_shard{i}.jsonl") for i in range(n_gpu)]
    if n_gpu == 1:
        _worker(0, 0, arm, model_name, adapter, shards[0], paths[0], batch_size, max_new_t2)
    else:
        ctx = mp.get_context("spawn")
        procs = [
            ctx.Process(target=_worker, args=(i, i, arm, model_name, adapter, shards[i], paths[i], batch_size, max_new_t2))
            for i in range(n_gpu)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
            assert p.exitcode == 0, f"Worker failed for {arm}"
    records = []
    for p in paths:
        for line in Path(p).read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--holdout", type=Path, required=True)
    parser.add_argument("--adapter", type=str, required=True)
    parser.add_argument("--model", default="Qwen/Qwen2.5-7B-Instruct")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--max-new-t2", type=int, default=768)
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    items = [json.loads(l) for l in args.holdout.read_text(encoding="utf-8").splitlines() if l.strip()]

    rec_base = run_arm("base_prompt", args.model, None, items, args.out_dir, args.batch_size, args.max_new_t2)
    rec_lora = run_arm("lora_v2", args.model, args.adapter, items, args.out_dir, args.batch_size, args.max_new_t2)

    report = {
        "base_prompt_raw": summarize(rec_base, "score_raw"),
        "base_prompt_guarded": summarize(rec_base, "score_guarded"),
        "lora_v2_raw": summarize(rec_lora, "score_raw"),
        "lora_v2_guarded": summarize(rec_lora, "score_guarded"),
    }
    (args.out_dir / "c1_v2_summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        "# PartResolver C1-V2 · 200 条留出集四臂对照报告",
        "",
        "| 指标 | Base + Full-Schema Prompt (Raw) | Base + Full-Schema Prompt (Guarded) | QLoRA V2 (Raw) | QLoRA V2 (Guarded) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for label, key in [
        ("JSON Schema 合法率", "schema"),
        ("意图准确率", "intent"),
        ("工具参数准确率（严格 ==）", "tool_strict"),
        ("工具参数准确率（归一化）", "tool_norm"),
        ("拒答及拒答码准确率", "refusal"),
        ("应拒答子集准确率", "refusal_positive"),
        ("无法解析回复数", "invalid_outputs"),
    ]:
        md.append(
            f"| {label} | {report['base_prompt_raw'][key]} | {report['base_prompt_guarded'][key]} "
            f"| {report['lora_v2_raw'][key]} | {report['lora_v2_guarded'][key]} |"
        )
    md.append("\n## QLoRA V2 (Raw) 按类别拆解\n")
    md.append("| 类别 | 样本 | Schema | 意图 | 工具(严格) | 工具(归一化) | 拒答 |")
    md.append("| --- | --- | --- | --- | --- | --- | --- |")
    for cat, st in report["lora_v2_raw"]["by_category"].items():
        md.append(f"| {cat} | {st['n']} | {st['schema']:.1%} | {st['intent']:.1%} | {st['tool_strict']:.1%} | {st['tool_norm']:.1%} | {st['refusal']:.1%} |")

    md_text = "\n".join(md) + "\n"
    (args.out_dir / "c1_v2_report.md").write_text(md_text, encoding="utf-8")
    print("\n" + md_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
