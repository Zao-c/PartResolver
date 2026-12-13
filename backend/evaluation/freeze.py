# -*- coding: utf-8 -*-
"""Freeze a case set BEFORE running it, and prove it did not move.

The rule from AGENTS.md 6.7: "freeze the test set first (record sha256), then
run; verify once before and once after."  This module is that rule made
mechanical -- a run that cannot prove its sample was frozen is not a run.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
ROOT = APP.parent

def _sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_files():
    files = [APP / "run.py"]
    # The W3 version index is LICENSED corpus: it is never committed, so a
    # clean clone does not have it. Listing it unconditionally made this
    # "public" freeze fail on a machine without the corpus for a reason that
    # has nothing to do with the code being frozen. Include it when present
    # (a licensed machine should freeze what it actually ran against) and skip
    # it silently when absent.
    licensed_index = ROOT / "experiments/w3_document_versioning/data/w3_versions.sqlite"
    if licensed_index.is_file():
        files.append(licensed_index)
    folders = [APP / name for name in ("partresolver", "runtime", "evaluation", "fixtures", "compat")]
    for folder in folders:
        files.extend(p for p in folder.rglob("*")
                     if p.is_file() and p.suffix in (".py", ".json", ".jsonl"))
    return {p.relative_to(ROOT).as_posix(): _sha256(p) for p in sorted(files)}


def read_frozen(record):
    """Load only the exact verified sample and contract bytes."""
    payloads = {}
    for key in ("suite", "contract"):
        path = Path(record.get(key + "_path", ""))
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != record.get(key + "_sha256"):
            raise ValueError("%s changed since freeze" % key)
        payloads[key] = json.loads(payload)
    return payloads["suite"], payloads["contract"]


def freeze_case_set(suite_path, contract_path, out_path=None):
    """Record the identity of the sample and the contract that will judge it."""
    suite_path = Path(suite_path).resolve()
    contract_path = Path(contract_path).resolve()
    record = {
        "frozen_at": _now(),
        "suite_path": str(suite_path),
        "suite_sha256": _sha256(suite_path),
        "contract_path": str(contract_path),
        "contract_sha256": _sha256(contract_path),
        "build_files": build_files(),
        "dataset_class": json.loads(suite_path.read_bytes()).get("dataset_class", "unspecified"),
    }
    if out_path:
        with Path(out_path).open("x", encoding="utf-8") as target:
            json.dump(record, target, ensure_ascii=False, indent=2)
    return record


def verify_frozen(record):
    """Re-hash the sample and the contract. Any drift is a hard failure."""
    if not isinstance(record, dict):
        return {"ok": False, "problems": ["freeze record must be an object"]}
    problems = []
    for key, path_key in (("suite_sha256", "suite_path"),
                          ("contract_sha256", "contract_path")):
        expected = record.get(key)
        path = record.get(path_key)
        if not expected or not path:
            problems.append("freeze record missing %s/%s" % (key, path_key))
            continue
        p = Path(path)
        if not p.is_file():
            problems.append("frozen file is gone: %s" % path)
            continue
        try:
            actual = _sha256(p)
        except OSError:
            problems.append("cannot read frozen file: %s" % path)
            continue
        if actual != expected:
            problems.append("%s changed: frozen %s, now %s"
                            % (p.name, expected[:16], actual[:16]))
    if record.get("build_files") != build_files():
        problems.append("candidate build changed")
    return {"ok": not problems, "problems": problems}


def assert_frozen(record):
    result = verify_frozen(record)
    if not result["ok"]:
        raise RuntimeError("frozen sample moved: %s" % "; ".join(result["problems"]))
    return result
