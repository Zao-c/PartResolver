"""Build local, reversible ShareGPT trajectories for LLaMA-Factory."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import unicodedata

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "distill"
PART_NUMBER = re.compile(r"\b[0-9]{5,10}-[0-9]{4}\b")
EVIDENCE_ID = re.compile(r"(?:OCCV|EVV):[a-z0-9]+", re.I)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_jsonl(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def normalize(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if char.isalnum())


def split_keys(row):
    question = row["messages"][1]["content"]
    gold = json.loads(row["messages"][2]["content"])
    yield "question", normalize(question)
    if "normalized_question" in gold:
        yield "analytics", normalize(gold["normalized_question"])
    for part in PART_NUMBER.findall(unicodedata.normalize("NFKC", question)):
        yield "part", part
    for call in gold.get("tool_calls", []):
        text = call["arguments"].get("text")
        if text:
            yield "search_subject", normalize(text)
    if "question_scope" in gold:
        yield "part", gold["question_scope"]["assembly"]


def split_rows(rows):
    """Keep linked prompts in one split, with one tenth from each category."""
    totals = Counter(row["category"] for row in rows)
    if len(rows) != 500 or any(count % 10 for count in totals.values()):
        raise ValueError("Expected 500 source rows and integral 10% category quotas")
    parents = list(range(len(rows)))

    def root(index):
        while index != parents[index]:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    seen = {}
    for index, row in enumerate(rows):
        for key in split_keys(row):
            other = seen.setdefault(key, index)
            parents[root(index)] = root(other)
    groups = defaultdict(list)
    for index in range(len(rows)):
        groups[root(index)].append(index)

    # Keep cross-category groups intact on the training side. For each category,
    # choose an exact-size subset of whole groups in reproducible hash order.
    by_category = defaultdict(list)
    for group in groups.values():
        categories = {rows[index]["category"] for index in group}
        if len(categories) == 1:
            by_category[categories.pop()].append(group)
    holdout = set()
    for category, count in sorted(totals.items()):
        quota = count // 10
        choices = {0: []}
        ordered = sorted(by_category[category], key=lambda group: hashlib.sha256(
            encode(sorted(rows[index]["messages"][1]["content"] for index in group)).encode("utf-8")
        ).digest())
        for group in ordered:
            for size, indices in list(choices.items()):
                if size + len(group) <= quota:
                    choices.setdefault(size + len(group), indices + group)
            if quota in choices:
                break
        if quota not in choices:
            raise ValueError(f"Cannot fill {category} quota without splitting a question group")
        holdout.update(choices[quota])
    return ([row for index, row in enumerate(rows) if index not in holdout],
            [row for index, row in enumerate(rows) if index in holdout])


def convert(row):
    system, user, assistant = row["messages"]
    if [system["role"], user["role"], assistant["role"]] != ["system", "user", "assistant"]:
        raise ValueError("Unexpected source roles")
    gold = json.loads(assistant["content"])
    metadata = {key: gold.pop(key) for key in ("intent", "route")}
    recorded = "tool_calls" in gold
    calls = gold.pop("tool_calls", [])
    # Probe is audit provenance. It must not enter either model-facing turn.
    provenance = {key: gold.pop(key) for key in ("probe",) if key in gold}
    if recorded:
        if not calls or any(set(call) != {"tool", "arguments", "result"} for call in calls):
            raise ValueError("Unexpected source tool call shape")
        functions = [{"name": call["tool"], "arguments": {**metadata, "params": call["arguments"]}}
                     for call in calls]
        observation = {"recorded": True, "results": [call["result"] for call in calls]}
    else:
        params = {key: gold.pop(key) for key in ("question_scope", "normalized_question", "role") if key in gold}
        functions = [{"name": "recorded_context", "arguments": {**metadata, "params": params}}]
        observation = {"recorded": False, "context": {
            key: gold.pop(key) for key in ("left", "right") if key in gold
        }}
    row_out = {
        "category": row["category"],
        "messages": [system, user, {"role": "function_call", "content": encode(functions)},
                     {"role": "tool", "content": encode(observation)},
                     {"role": "assistant", "content": encode(gold)}],
    }
    if provenance:
        row_out["provenance"] = provenance
    if any(EVIDENCE_ID.search(message["content"]) for message in row_out["messages"] if message["role"] != "tool"):
        raise ValueError("Evidence ID outside the masked tool turn")
    return row_out


def restore(row):
    """Recover the original parsed sample, including untrained audit provenance."""
    system, user, function, tool, answer = row["messages"]
    calls = json.loads(function["content"])
    observation = json.loads(tool["content"])
    metadata = {key: calls[0]["arguments"][key] for key in ("intent", "route")}
    if observation["recorded"]:
        metadata["tool_calls"] = [
            {"tool": call["name"], "arguments": call["arguments"]["params"], "result": result}
            for call, result in zip(calls, observation["results"])
        ]
    else:
        metadata.update(calls[0]["arguments"]["params"])
        metadata.update(observation["context"])
    metadata.update(json.loads(answer["content"]))
    metadata.update(row.get("provenance", {}))
    return {"category": row["category"], "messages": [system, user, {
        "role": "assistant", "content": encode(metadata),
    }]}


_BASE_DATASET_INFO = {
    "p4_train_multiturn": {
        "file_name": "p4_train_multiturn.jsonl",
        "formatting": "sharegpt",
        "columns": {"messages": "messages"},
        "tags": {"role_tag": "role", "content_tag": "content", "user_tag": "user",
                 "assistant_tag": "assistant", "system_tag": "system",
                 "function_tag": "function_call", "observation_tag": "tool"},
    },
}


# C1 extension shards. They are generated on a licensed machine from the
# private W3 corpus and are deliberately NOT tracked by Git, so they must never
# be registered by the committed manifest: a clean clone would advertise files
# that do not exist and every consumer that trusts dataset_info.json would fail.
OPTIONAL_SPLITS = ("p4_train_2000", "p4_eval_200")


def optional_splits(directory):
    """Return the C1 shards that actually exist on this machine."""
    return {split: dict(_BASE_DATASET_INFO["p4_train_multiturn"], file_name=f"{split}.jsonl")
            for split in OPTIONAL_SPLITS if (directory / f"{split}.jsonl").is_file()}


def dataset_info(directory, include_optional=False):
    """Register the public base export, plus C1 shards only when asked.

    The default manifest describes exactly what a clean clone contains. Passing
    include_optional=True is the licensed-machine escape hatch: it folds the
    locally generated C1 shards in as well.
    """
    info = dict(_BASE_DATASET_INFO)
    if include_optional:
        info.update(optional_splits(directory))
    return info


# The committed manifest must stay public-only, so it is built from the default.
DATASET_INFO = dataset_info(DATA_DIR)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DATA_DIR / "sft_trajectories.jsonl")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--include-optional", action="store_true",
                        help="also register the C1 shards that exist locally (licensed machine only)")
    args = parser.parse_args()
    train, holdout = split_rows(read_jsonl(args.source))
    outputs = {
        "p4_train_multiturn.jsonl": [convert(row) for row in train],
        "p4_eval_50.jsonl": [convert(row) for row in holdout],
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in outputs.items():
        (args.out_dir / name).write_text("".join(encode(row) + "\n" for row in rows), encoding="utf-8")
    manifest = dataset_info(args.out_dir, include_optional=args.include_optional)
    (args.out_dir / "dataset_info.json").write_text(encode(manifest) + "\n", encoding="utf-8")
    print(f"Train: {len(train)} | Holdout: {len(holdout)}")
    print("Holdout categories:", dict(sorted(Counter(row["category"] for row in holdout).items())))


if __name__ == "__main__":
    main()
