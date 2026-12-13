"""Public, synthetic regressions for the R06 scoring and correction gates."""

from contextlib import closing
import json
import sqlite3

import pytest

from evaluation import contract, correction, freeze, runner
from partresolver import cli


def _files(tmp_path):
    suite = {"suite_id": "public-synthetic", "cases": [{
        "case_id": "R01", "kind": "blocked", "input": {"principal_id": "unknown:demo"},
        "expected": {"outcome": "HUMAN_REVIEW"},
        "assertions": [{"type": "status", "one_of": ["HUMAN_REVIEW"]}],
    }]}
    rules = {"contract_id": "public-synthetic", "hard_assertions": list(contract.REQUIRED_HARD),
             "scored": {"expected_behaviour": 1, "negatives": 0}, "labels": ["synthetic"]}
    s, c = (tmp_path / name for name in ("suite.synthetic.json", "contract.json"))
    s.write_text(json.dumps(suite), encoding="utf-8")
    c.write_text(json.dumps(rules), encoding="utf-8")
    return s, suite, rules, freeze.freeze_case_set(s, c)


def test_run_is_bound_to_the_frozen_input(tmp_path):
    _, suite, rules, manifest = _files(tmp_path)
    substitute = dict(suite, suite_id="different-suite")
    assert runner.run_suite(substitute, rules, manifest)["code"] == "input_not_bound_to_freeze"
    assert runner.run_suite(suite, dict(rules, contract_id="different-rules"), manifest)["code"] == (
        "input_not_bound_to_freeze"
    )


def test_public_cli_cannot_overwrite_frozen_suite(tmp_path, capsys):
    path, _, _, manifest = _files(tmp_path)
    before = path.read_bytes()
    code = cli.main(["eval-run", "--suite", str(path), "--contract", manifest["contract_path"],
                     "--out", str(path)])
    assert code == 4
    assert json.loads(capsys.readouterr().out)["code"] == "output_already_exists"
    assert path.read_bytes() == before


def test_drift_during_run_never_publishes_scores(tmp_path, monkeypatch):
    path, suite, rules, manifest = _files(tmp_path)

    def move_file(case, store, folder):
        path.write_text("{}", encoding="utf-8")
        return {"case_id": case["case_id"], "status": "HUMAN_REVIEW"}

    monkeypatch.setattr(runner, "run_case", move_file)
    result = runner.run_suite(suite, rules, manifest)
    assert not result["ran"] and result["code"] == "frozen_sample_moved_after_run"
    assert "scores" not in result


def test_audit_evidence_and_unknown_counts_cannot_pass():
    fake = {"request_id": "not-an-actual-draft", "rows_delta": {
        "part_request": None, "part_request_line": None, "audit_event": None,
    }}
    assert not runner._eval_assertion({"type": "evidence"}, fake)[0]
    assert not runner._eval_assertion({"type": "audit_event", "event_kind": "missing"}, fake)[0]
    assert not runner._eval_assertion({"type": "no_draft"}, fake)[0]
    assert not runner._eval_assertion({"type": "status", "one_of": ["HUMAN_REVIEW"]},
                                    {"status": "HUMAN_REVIEW", "error": "DB unreadable"})[0]


def test_formal_dataset_reports_bad_partition_and_refuses_partial_run(tmp_path):
    _, suite, rules, manifest = _files(tmp_path)
    formal = dict(rules, formal=True, scored={"expected_behaviour": 1, "negatives": 10,
                                             "closed_loop": 0, "blocked_or_recovery": 1})
    _, problems = contract.validate_suite(suite, formal)
    assert any("negatives declared 10, present 0" in p for p in problems)
    assert any("no executable assertion for idempotency" in p for p in problems)
    assert runner.run_suite(suite, formal, manifest, limit=1)["code"] == (
        "formal_run_requires_full_frozen_suite"
    )


def test_replay_requires_explicit_reuse_and_closure_is_separate():
    tables = runner.SUBMISSION_TABLES + ("audit_event",)
    ids = {"request_id": "request", "event_id": "event", "work_order_id": "order", "receipt_id": "receipt"}
    second = dict(ids, reasons=["not_approved"], unchanged_tables=tables,
                  rows_delta=dict.fromkeys(tables, 0))
    assertion = {"type": "idempotency", "scope": "delivery", "first_step": 0, "step": 1}
    assert not runner._eval_assertion(assertion, {"steps": [ids, second]})[0]
    second["existing"] = True
    assert runner._eval_assertion(assertion, {"steps": [ids, second]})[0]
    scores = runner._summary([{"closed_loop": True}], [{"verdict": "fail", "closed_loop_confirmed": True}], {})
    assert scores["closed_loop"]["confirmed"] == 1 and scores["closed_loop"]["pass"] == 0


def test_ranking_uses_enriched_bom_position(monkeypatch):
    from partresolver import retrieve

    candidate = {"bom_position": "100", "document_id": "fixture", "part_number": "part", "pdf_page": 5}
    monkeypatch.setattr(retrieve, "search", lambda *a, **kw: {"candidates": [candidate], "status": "answer"})
    assert runner._ranking({"ranking": {"text": "fixture", "identity": candidate}})["rank"] == 1


def test_correction_without_regression_cannot_close_and_failed_run_stays_open(tmp_path):
    _, suite, rules, _ = _files(tmp_path)
    case = suite["cases"][0]
    case["expected"]["outcome"] = "NEEDS_EVIDENCE"
    case["assertions"][0]["one_of"] = ["NEEDS_EVIDENCE"]
    s = tmp_path / "failure.synthetic.json"
    c = tmp_path / "contract.json"
    s.write_text(json.dumps(suite), encoding="utf-8")
    failed_regression = freeze.freeze_case_set(s, c)
    with closing(correction.ensure(sqlite3.connect(":memory:"))) as conn:
        cid = correction.propose(conn, "case_label", "R01", "tech:demo", "label_error",
                                 "HUMAN_REVIEW", "NEEDS_EVIDENCE", "public synthetic probe")["correction_id"]
        with pytest.raises(correction.CorrectionError) as err:
            correction.review(conn, cid, "unknown:demo", True)
        assert err.value.code == "not_authorised"
        correction.review(conn, cid, "eng:demo", True, regression_record=failed_regression)
        correction.apply(conn, cid, "eng:demo")
        with pytest.raises(correction.CorrectionError) as err:
            correction.reverify(conn, cid, "auditor:demo", True)
        assert err.value.code == "regression_required"
        case["input"] = {"principal_id": "eng:demo", "requested_text": "replacement"}
        other = tmp_path / "same-id-other-input.synthetic.json"
        other.write_text(json.dumps(suite), encoding="utf-8")
        with pytest.raises(correction.CorrectionError) as err:
            correction.reverify(conn, cid, "auditor:demo",
                                regression_record=freeze.freeze_case_set(other, c))
        assert err.value.code == "regression_input_changed"
        outcome = correction.reverify(conn, cid, "auditor:demo", regression_record=failed_regression)
        assert outcome["status"] == "APPLIED" and outcome["regression"]["verdict"] == "fail"
        assert [i["correction_id"] for i in correction.open_corrections(conn)] == [cid]
