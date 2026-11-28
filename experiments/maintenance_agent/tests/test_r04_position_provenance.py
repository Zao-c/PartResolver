"""A part's previous BOM position is not a choice in its new revision."""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys

from partresolver import case
from runtime import checkpoint, graph


APP = Path(__file__).resolve().parents[1]
PART = "359241-0228"
OBSERVATION = PART + " 位号：A022.1"


def draft_counts(store):
    with closing(case.open_store_readonly(store)) as conn:
        return tuple(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                     for table in ("part_request", "part_request_line", "audit_event"))


def test_request_supplement_uses_the_current_position(tmp_path):
    store = tmp_path / "cases.sqlite"

    def submit(*args):
        proc = subprocess.run(
            [sys.executable, "-B", str(APP / "run.py"), "request",
             "--store", str(store), "--thread", "F01", "--principal", "eng:demo",
             "--confirmed-by", "eng:demo", "--quantity", "1", *args],
            cwd=APP.parents[1], env=dict(os.environ, PYTHONIOENCODING="utf-8"),
            capture_output=True, encoding="utf-8", timeout=60,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    first = submit("--text", OBSERVATION, "--version", "issue-B")
    assert first["status"] == "REQUEST_DRAFTED"
    assert first["readback"]["lines"][0]["bom_position"] == "A022.1"
    assert draft_counts(store) == (1, 1, 1)

    omitted = submit()
    assert omitted["case_id"] == first["case_id"]
    assert omitted["status"] == "NEEDS_EVIDENCE"
    assert "part_exists_at_multiple_positions" in omitted["reasons"]
    assert draft_counts(store) == (1, 1, 1)
    with closing(case.open_store_readonly(store)) as conn:
        assert case.observations(conn, first["case_id"])[0]["text_raw"] == OBSERVATION

    changed = submit("--position", "A023.1")
    assert changed["case_id"] == first["case_id"]
    assert changed["status"] == "REQUEST_DRAFTED"
    assert changed["readback"]["lines"][0]["bom_position"] == "A023.1"
    assert draft_counts(store) == (2, 2, 2)


def test_request_with_unknown_thread_and_no_text_does_not_draft(tmp_path):
    store = tmp_path / "cases.sqlite"
    with closing(case.open_store(store)) as conn:
        case.create_case(conn, thread_id="F01", owner_principal="eng:demo")
    proc = subprocess.run(
        [sys.executable, "-B", str(APP / "run.py"), "request", "--store", str(store),
         "--thread", "F10", "--principal", "eng:demo", "--confirmed-by", "eng:demo",
         "--position", "100", "--quantity", "1"],
        cwd=APP.parents[1], env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        capture_output=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 4, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout)["code"] == "text_required"
    with closing(case.open_store_readonly(store)) as conn:
        assert case.case_by_thread(conn, "F10") is None
        assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 0


def test_checkpoint_does_not_turn_old_text_into_a_new_position_selection(tmp_path):
    store = tmp_path / "cases.sqlite"
    payload = dict(thread_id="F01", principal_id="eng:demo", confirmed_by="eng:demo",
                   request_quantity=1, requested_configuration="630451-0200",
                   requested_version="issue-B", budget_left=8)
    invocation = {"configurable": {"thread_id": "F01"}}
    with checkpoint.make_saver(tmp_path / "checkpoints.sqlite") as saver:
        app = graph.build_graph(saver, store)
        first = app.invoke(dict(payload, requested_text=PART + " Pos A022.1"), invocation)
        assert first["status"] == "REQUEST_DRAFTED"
        omitted = app.invoke(payload, invocation)
        assert omitted["status"] == "NEEDS_EVIDENCE"
        assert omitted["reasons"][0]["code"] == "part_exists_at_multiple_positions"
        conflict = app.invoke(dict(payload, requested_text=OBSERVATION + " Pos A023.1"), invocation)
        assert conflict["status"] == "NEEDS_EVIDENCE"
        assert conflict["reasons"][0]["code"] == "multiple_positions_requested"
    assert draft_counts(store) == (1, 1, 1)
