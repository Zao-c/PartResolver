from collections import Counter
from hashlib import sha256
import json
import yaml

from evaluation import run_p4_distill_eval as evaluator
from scripts import prepare_p4_distill as prepare


def canonical(row):
    messages = row["messages"]
    return json.dumps([row["category"], *messages[:2], json.loads(messages[2]["content"])],
                      ensure_ascii=False, sort_keys=True)


def sample_splits():
    return tuple(prepare.read_jsonl(prepare.DATA_DIR / name) for name in (
        "p4_train_multiturn.jsonl", "p4_eval_50.jsonl",
    ))


def test_committed_exports_round_trip_the_500_source_records():
    train, holdout = sample_splits()
    restored = [prepare.restore(row) for row in train + holdout]
    canonical_rows = sorted(map(canonical, restored))
    assert len(canonical_rows) == 500
    assert sha256("\n".join(canonical_rows).encode()).hexdigest() == (
        "cec3c3e654a23d6ac0bcca805f9bdd5142d31f2de5902b42c4ac982d90e5393a"
    )
    source = prepare.DATA_DIR / "sft_trajectories.jsonl"
    if source.is_file():
        original = prepare.read_jsonl(source)
        assert Counter(canonical_rows) == Counter(map(canonical, original))
    else:
        original = restored
    expected_train, expected_holdout = prepare.split_rows(original)
    assert train == [prepare.convert(row) for row in expected_train]
    assert holdout == [prepare.convert(row) for row in expected_holdout]


def test_exact_category_quotas_and_group_keys_do_not_cross_the_split():
    train, holdout = sample_splits()
    assert (len(train), len(holdout)) == (450, 50)
    train_counts, eval_counts = (Counter(row["category"] for row in split) for split in (train, holdout))
    assert train_counts == {category: count * 9 for category, count in eval_counts.items()}
    assert len(eval_counts) == 6
    train_keys, eval_keys = (
        {key for row in split for key in prepare.split_keys(prepare.restore(row))}
        for split in (train, holdout)
    )
    assert train_keys.isdisjoint(eval_keys)


def test_tool_observations_are_prompt_only_and_gold_outputs_match_model_schemas():
    train, holdout = sample_splits()
    tags = prepare.DATASET_INFO["p4_train_multiturn"]["tags"]
    config = yaml.safe_load((prepare.DATA_DIR / "qwen25_7b_qlora_t4.yaml").read_text(encoding="utf-8"))
    assert json.loads((prepare.DATA_DIR / "dataset_info.json").read_text(encoding="utf-8")) == prepare.DATASET_INFO
    assert config["dataset"] == "p4_train_multiturn"
    assert config["template"] == "qwen"
    assert config["fp16"] and not config["bf16"] and config["quantization_bit"] == 4
    assert config["train_on_prompt"] is False and config["mask_history"] is False
    observations_with_ids = 0
    recorded_count = 0
    for row in train + holdout:
        messages = row["messages"]
        assert [message["role"] for message in messages] == [
            tags[key] for key in ("system_tag", "user_tag", "function_tag", "observation_tag", "assistant_tag")
        ]
        recorded_count += json.loads(messages[3]["content"])["recorded"]
        observations_with_ids += bool(prepare.EVIDENCE_ID.search(messages[3]["content"]))
        assert not any(prepare.EVIDENCE_ID.search(messages[index]["content"]) for index in (0, 1, 2, 4))
        assert evaluator.CALL_SCHEMA.is_valid(json.loads(messages[2]["content"]))
        assert evaluator.ANSWER_SCHEMA.is_valid(json.loads(messages[4]["content"]))
    assert recorded_count == 270
    assert observations_with_ids > 0


def test_eval_hides_gold_and_scores_invalid_answers_and_false_refusals(monkeypatch):
    _, holdout = sample_splits()
    row = next(item for item in holdout if item["category"] == "refusal")
    messages = row["messages"]
    calls = json.loads(messages[2]["content"])
    answer = json.loads(messages[4]["content"])
    prompts = []

    def completion(endpoint, prompt, timeout):
        prompts.append(prompt)
        content = messages[2 if len(prompts) == 1 else 4]["content"]
        return {"content": content}, {"prompt_tokens": 10, "completion_tokens": 5}

    monkeypatch.setattr(evaluator, "complete", completion)
    report = evaluator.evaluate([row], {"input_usd_per_million": 1, "output_usd_per_million": 2}, 1)
    assert prompts[0] == messages[:2]
    assert [message["role"] for message in prompts[1]] == ["system", "user", "assistant", "tool"]
    assert all(message["content"] != messages[4]["content"] for message in prompts[1])
    assert "probe" not in json.dumps(prompts[1])
    assert report["JSON Schema 合法率（两轮均通过）"] == "100.0% (1/1)"
    assert report["总估算成本（USD）"] == "$0.000040"
    assert evaluator.score(calls, {"refusal_code": "WRONG", "message": "blocked"}, calls, answer)["refusal"] == 0
    assert evaluator.score(calls, answer, calls, {"answer": {}})["refusal"] == 0
    assert evaluator.score(calls, {}, calls, answer)["schema"] == 0
