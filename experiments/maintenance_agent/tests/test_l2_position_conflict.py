"""L2: a bare position in the text must not be overridden by --position.

Used to draft a request while the technician text named a DIFFERENT real position,
because POSITION_CLAIM only matched keyword-prefixed tokens ("pos"/"位号").
"""

from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys

APP = Path(__file__).resolve().parents[1]
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from partresolver import case, retrieve  # noqa: E402
PART = "359241-0228"


def draft_counts(store):
    """Draft rows, treating a MISSING table as zero.

    A blocked case never creates the tables at all, so "no table" is exactly
    the zero-write evidence this test is after; SELECT would otherwise raise.
    """
    with closing(case.open_store_readonly(store)) as conn:
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return tuple(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                     if table in present else 0
                     for table in ("part_request", "part_request_line"))


def submit(store, text, position=None):
    args = [sys.executable, "-B", str(APP / "run.py"), "request",
            "--store", str(store), "--thread", "L2", "--principal", "eng:demo",
            "--confirmed-by", "eng:demo", "--quantity", "1",
            "--text", text, "--version", "issue-B",
            "--configuration", "630451-0200"]
    if position:
        args += ["--position", position]
    proc = subprocess.run(args, cwd=APP.parents[1],
                          env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                          capture_output=True, encoding="utf-8", timeout=90)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def test_bare_position_conflicting_with_argument_is_clarified(tmp_path):
    store = tmp_path / "bare.sqlite"
    out = submit(store, PART + " A023.1", "A022.1")
    assert out["status"] == "NEEDS_EVIDENCE", out
    assert "multiple_positions_requested" in out["reasons"]
    assert out["request"] is None
    assert draft_counts(store) == (0, 0)


def test_chinese_prefix_double_position_is_clarified(tmp_path):
    store = tmp_path / "zh.sqlite"
    out = submit(store, PART + " 位号 A022.1 A023.1", "A022.1")
    assert out["status"] == "NEEDS_EVIDENCE", out
    assert "multiple_positions_requested" in out["reasons"]
    assert draft_counts(store) == (0, 0)


def test_agreeing_bare_position_still_drafts(tmp_path):
    store = tmp_path / "agree.sqlite"
    out = submit(store, PART + " A022.1", "A022.1")
    assert out["status"] == "REQUEST_DRAFTED", out
    assert out["readback"]["lines"][0]["bom_position"] == "A022.1"


def test_unrelated_numbers_are_not_read_as_positions():
    pool = ["A022.1", "A023.1", "A025.1"]
    assert retrieve.bare_positions_in(PART + " 温度 25 度", pool) == []
    assert retrieve.bare_positions_in(PART + " 规格 M12x30", pool) == []
    assert retrieve.bare_positions_in(PART + " A023.1", pool) == ["A023.1"]
    assert retrieve.bare_positions_in("设备 A1-DEMO-0200 的 1349775-0101", pool) == []
