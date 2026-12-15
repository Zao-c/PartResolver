"""Public workflow regressions for the release walkthrough and CLI."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from partresolver import cli
from tools.release import five_minutes as demo


def invoke(capsys, command, *args):
    code = cli.main([command, *map(str, args)])
    return code, json.loads(capsys.readouterr().out)


# Not marked authorized_data: freeze.build_files() now lists the licensed W3
# index only when it exists, so this public CLI test runs on a clean clone.
def test_r06_public_cli_still_freezes_runs_and_reverifies(tmp_path, capsys):
    case = {"case_id": "R07-PUBLIC", "kind": "blocked", "input": {"principal_id": "unknown:demo"},
            "expected": {"outcome": "HUMAN_REVIEW"},
            "assertions": [{"type": "status", "one_of": ["HUMAN_REVIEW"]}]}
    suite, contract, locked, store = (tmp_path / f for f in
                                      ("cases.synthetic.json", "contract.json", "frozen.json", "case.sqlite"))
    suite.write_text(json.dumps({"suite_id": "R07-public-synthetic", "cases": [case]}), encoding="utf-8")
    contract.write_text(json.dumps({
        "contract_id": "R07-public-regression", "hard_assertions": ["permissions", "evidence_identity", "idempotency"],
        "scored": {"expected_behaviour": 1, "negatives": 0}, "labels": ["synthetic"],
    }), encoding="utf-8")
    code, frozen = invoke(capsys, "eval-freeze", "--suite", suite, "--contract", contract, "--out", locked)
    assert code == 0 and frozen["frozen"] and locked.is_file()
    code, report = invoke(capsys, "eval-run", "--suite", suite, "--contract", contract,
                          "--freeze-record", locked, "--workdir", tmp_path)
    assert code == 0 and report["frozen"] and report["counts"]["pass"] == 1

    code, proposal = invoke(capsys, "correction", "--store", store, "--action", "propose",
                            "--target-id", case["case_id"], "--current", "NEEDS_EVIDENCE",
                            "--proposed", "HUMAN_REVIEW", "--rationale", "public synthetic regression")
    assert code == 0 and proposal["status"] == "PROPOSED"
    args = ["--store", store, "--correction-id", proposal["correction_id"]]
    code, reviewed = invoke(capsys, "correction", *args, "--action", "review", "--principal", "eng:demo",
                            "--approve", "--regression-freeze", locked)
    assert code == 0 and reviewed["status"] == "APPROVED"
    code, applied = invoke(capsys, "correction", *args, "--action", "apply", "--principal", "eng:demo")
    assert code == 0 and applied["status"] == "APPLIED"
    audit = [*args, "--action", "reverify", "--principal", "auditor:demo"]
    code, unproven = invoke(capsys, "correction", *audit)
    assert code == 4 and unproven["code"] == "regression_required"
    code, failed = invoke(capsys, "correction", *audit, "--failed")
    assert code == 0 and failed["status"] == "APPLIED" and failed["result"] == "fail"
    code, verified = invoke(capsys, "correction", *audit, "--regression-freeze", locked)
    assert code == 0 and verified["status"] == "REVERIFIED" and verified["regression"]["verdict"] == "pass"


@pytest.mark.authorized_data
def test_refusal_trace_is_readonly_even_without_a_draft_table(tmp_path, capsys):
    store = tmp_path / "blocked.sqlite"
    code, out = invoke(capsys, "request", "--store", store, "--thread", "R07-TRACE",
                       "--principal", "eng:demo", "--confirmed-by", "eng:demo", "--quantity", "1",
                       "--text", "标牌 359241-0228 破损", "--version", "issue-B")
    assert code == 0 and out["status"] == "NEEDS_EVIDENCE"
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='part_request'").fetchone() is None
    before = sha256(store.read_bytes()).digest()
    code, trace = invoke(capsys, "trace-request", "--store", store, "--case-id", out["case_id"])
    assert code == 0 and trace["found"] and trace["requests"] == []
    obs, = trace["observations"]
    assert obs["reasons"] == ["part_exists_at_multiple_positions"] and obs["check"] is None
    assert [event["tool"] for event in obs["tool_calls"]] == ["search_candidates"]
    assert sha256(store.read_bytes()).digest() == before


def test_demo_refuses_a_failed_command_or_an_empty_anchor_set(monkeypatch):
    monkeypatch.setattr(demo.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(returncode=4, stdout="{}", stderr="failure"))
    with pytest.raises(demo.DemoFailure):
        demo.call("request")
    monkeypatch.setattr(demo, "call", lambda *a: {"anchors": []})
    with pytest.raises(demo.DemoFailure):
        demo._anchors({})


def test_runtime_import_leaves_process_configuration_intact():
    root = Path(__file__).resolve().parents[2]
    code = """
import sys
import warnings

warnings.simplefilter("error", UserWarning)
filters = list(warnings.filters)
paths = list(sys.path)
import runtime
from runtime import checkpoint
assert warnings.filters == filters
assert sys.path == paths
try:
    warnings.warn("application warning", UserWarning)
except UserWarning:
    pass
else:
    raise AssertionError("runtime suppressed application warnings")
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=root,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_current_and_historical_launchers_share_the_installed_cli(tmp_path):
    root = Path(__file__).resolve().parents[2]
    code = """
import runpy
import sys
from backend import run
from partresolver import cli

assert run.cli is cli
legacy = runpy.run_path("experiments/maintenance_agent/run.py")
assert legacy["cli"] is cli
assert not any(name.startswith("_pr_app_partresolver") for name in sys.modules)
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=root,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    for script in ("backend/run.py", "experiments/maintenance_agent/run.py"):
        result = subprocess.run([sys.executable, str(root / script), "--help"],
                                cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert "request" in result.stdout


@pytest.mark.parametrize("kind", ["foreign", "corrupt"])
def test_cli_refuses_unreadable_case_store_without_writing(tmp_path, capsys, kind):
    store = tmp_path / "business.sqlite"
    if kind == "foreign":
        with closing(sqlite3.connect(store)) as conn:
            conn.execute("CREATE TABLE unrelated (id INTEGER)")
    else:
        store.write_bytes(b"this is not a database")
    before = store.read_bytes()
    code, result = invoke(capsys, "request", "--store", store, "--text", "part 12345")
    assert code == 4
    assert result["code"] == "case_store_unavailable"
    assert store.read_bytes() == before


def test_cli_implicit_thread_uses_existing_case_or_requires_choice(tmp_path):
    from partresolver import case

    store = tmp_path / "business.sqlite"
    args = SimpleNamespace(thread=None, store=store)
    assert cli._resolve_thread(args) == "THREAD-R04"
    assert not store.exists()
    with closing(case.open_store(store)) as db:
        assert cli._resolve_thread(args) == "THREAD-R04"
        case.create_case(db, thread_id="actual-case")
        assert cli._resolve_thread(args) == "actual-case"
        case.create_case(db, thread_id="other-case")
        with pytest.raises(cli.ThreadAmbiguous) as refusal:
            cli._resolve_thread(args)
        assert set(refusal.value.threads) == {"actual-case", "other-case"}


def test_checkpoint_required_import_failures_are_visible(monkeypatch):
    import builtins
    from runtime import checkpoint

    real_import = builtins.__import__

    def broken_import(name, *args, **kwargs):
        if name == "langgraph.checkpoint.sqlite":
            raise RuntimeError("checkpoint implementation defect")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_import)
    with pytest.raises(RuntimeError, match="checkpoint implementation defect"):
        checkpoint.available()
