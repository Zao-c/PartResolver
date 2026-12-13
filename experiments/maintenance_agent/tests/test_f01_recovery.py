"""F01 recovery: supplying the final position must recover the SAME case.

L2 made a bare position in the text collide with --position. That is correct for
a FRESH claim, but the supplement path INHERITS the previous observation text,
so the stale position kept re-declaring a conflict and revision 2 could never be
drafted. Two calls in one case are what this file pins down.
"""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


APP = Path(__file__).resolve().parents[1]
PART = "359241-0228"
CONFLICT_BARE = PART + " A023.1"
CONFLICT_ZH = PART + " 位号 A022.1 A023.1"
TABLES = ("part_request", "part_request_line", "outbox_event", "work_order")


def call(store, *args):
    proc = subprocess.run(
        [sys.executable, "-B", str(APP / "run.py"), "request",
         "--store", str(store), "--thread", "REC",
         "--principal", "eng:demo", "--confirmed-by", "eng:demo", "--quantity", "1",
         "--version", "issue-B", "--configuration", "630451-0200", *args],
        cwd=APP.parents[1], env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        capture_output=True, encoding="utf-8", timeout=90,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def counts(store):
    """Zero-write evidence: a missing table counts as zero, not an error."""
    conn = sqlite3.connect(str(store))
    try:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return tuple(conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                     if t in present else 0 for t in TABLES)
    finally:
        conn.close()


def recover(store, conflict_text):
    first = call(store, "--text", conflict_text, "--position", "A022.1")
    assert first["status"] == "NEEDS_EVIDENCE", first
    assert "multiple_positions_requested" in first["reasons"]
    assert first["request"] is None
    assert counts(store) == (0, 0, 0, 0), "first revision wrote something"

    second = call(store, "--position", "A022.1")
    assert second["status"] == "REQUEST_DRAFTED", second
    assert second["case_id"] == first["case_id"], "recovery left the original case"
    assert second["revision"] == 2
    line = second["readback"]["lines"]
    assert len(line) == 1, "recovery must draft exactly one line"
    assert line[0]["bom_position"] == "A022.1"
    assert counts(store) == (1, 1, 0, 0), "expected exactly one draft, no delivery"
    return first["case_id"]


def test_bare_conflict_then_recover(tmp_path):
    store = tmp_path / "bare.sqlite"
    recover(store, CONFLICT_BARE)


def test_chinese_double_conflict_then_recover(tmp_path):
    store = tmp_path / "zh.sqlite"
    recover(store, CONFLICT_ZH)


def test_new_conflicting_text_after_recovery_is_still_blocked(tmp_path):
    store = tmp_path / "again.sqlite"
    recover(store, CONFLICT_BARE)
    again = call(store, "--text", CONFLICT_BARE, "--position", "A022.1")
    assert again["status"] == "NEEDS_EVIDENCE", again
    assert "multiple_positions_requested" in again["reasons"]
    assert counts(store) == (1, 1, 0, 0), "a blocked retry added rows"


def test_omitting_both_text_and_position_still_clarifies(tmp_path):
    store = tmp_path / "omit.sqlite"
    first = call(store, "--text", CONFLICT_BARE, "--position", "A022.1")
    assert first["status"] == "NEEDS_EVIDENCE"
    second = call(store)
    assert second["status"] == "NEEDS_EVIDENCE", second
    assert "part_exists_at_multiple_positions" in second["reasons"]
    assert counts(store) == (0, 0, 0, 0)


def test_observation_text_is_preserved_after_recovery(tmp_path):
    store = tmp_path / "obs.sqlite"
    case_id = recover(store, CONFLICT_BARE)
    sys.path.insert(0, str(APP))
    from partresolver import case as case_mod  # noqa: E402
    with case_mod.open_store_readonly(str(store)) as conn:
        rows = case_mod.observations(conn, case_id)
    texts = [r["text_raw"] for r in rows]
    # Two revisions append, they do not rewrite: the FIRST observation must
    # still be the original conflicting text, byte for byte.
    assert texts[0] == CONFLICT_BARE, "the original observation was rewritten"
    assert len(texts) == 2, "expected one observation per revision"
