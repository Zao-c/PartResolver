"""Replay matched clarification conversations on the P3 baseline and current code."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
ROOT = APP.parent

# Run straight from a checkout or from an installed package; see _bootstrap.
try:
    from _bootstrap import ensure_importable
except ImportError:  # pragma: no cover
    from evaluation._bootstrap import ensure_importable
ensure_importable()

BASELINE = "f7fa8621f83551f12c317749cfaa33b5a8950cad"
PAIRS = Path(__file__).with_name("p35_muddlebench_pairs.json")
BRANCHES = ("resolved_context", "missing_context")
BUSINESS_TABLES = ("part_request", "part_request_line", "revision_confirmation", "audit_event")

# Invented occurrences and provenance for the demo's stock identifiers.
ASSEMBLY = "7700033-0100"
CONFIGURATION = "630451-0200"
_BOM = (
    ("359241-0228", "A022.1", "SERVICE LABEL"),
    ("359241-0228", "A023.1", "SERVICE LABEL"),
    ("359241-0228", "A025.1", "SERVICE LABEL"),
    ("495765-0000", "100", "WASHER"),
    ("2523928-0000", "130", "ROLLER"),
    ("2543086-0000", "135", "ROLLER"),
    ("2543074-0000", "140", "ROLLER"),
)


@contextmanager
def synthetic_bom(folder):
    """Configure a registered synthetic projection; retrieval and guards stay live."""
    from partresolver import config, evidence, retrieve, sources

    with TemporaryDirectory(prefix="p35-bom-", dir=folder) as directory:
        path = Path(directory).resolve() / "versions.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE source_document_version (
                    document_version_id TEXT, document_id TEXT, issue TEXT,
                    lifecycle_state TEXT, source_sha256 TEXT, page_count INTEGER);
                CREATE TABLE bom_occurrence_v (
                    document_version_id TEXT, document_id TEXT, occurrence_id TEXT,
                    part_number TEXT, description TEXT, assembly_number TEXT, bom_pos TEXT,
                    quantity REAL, unit TEXT, pdf_page INTEGER, printed_page TEXT,
                    configuration_id TEXT, drawing_reference TEXT, page_reference_raw TEXT,
                    row_ordinal INTEGER);
                CREATE TABLE bom_evidence_v (
                    document_version_id TEXT, document_id TEXT, occurrence_id TEXT,
                    evidence_id TEXT, pdf_page INTEGER, printed_page TEXT,
                    evidence_kind TEXT, pdf_sha256 TEXT, text_raw TEXT);
                CREATE TABLE bom_page_v (
                    document_version_id TEXT, document_id TEXT, pdf_page INTEGER,
                    printed_page TEXT, assembly_number TEXT, drawing_reference TEXT,
                    rows_parsed INTEGER);
            """)
            for issue, lifecycle in (("2003", "superseded"), ("issue-B", "active")):
                version = evidence.resolve_version(issue)
                document = "P35-SYNTHETIC-CATALOGUE"
                sha = hashlib.sha256(f"{document}:{issue}".encode()).hexdigest()
                rows = [item for item in _BOM if issue == "issue-B" or item[1] != "A025.1"]
                db.execute("INSERT INTO source_document_version VALUES (?,?,?,?,?,?)",
                           (version, document, issue, lifecycle, sha, 1))
                db.execute("INSERT INTO bom_page_v VALUES (?,?,?,?,?,?,?)",
                           (version, document, 1, "1", ASSEMBLY, None, len(rows)))
                for ordinal, (part, position, description) in enumerate(rows, 1):
                    occurrence = f"OCCV:P35-{issue}-{ordinal}"
                    db.execute("INSERT INTO bom_occurrence_v VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (version, document, occurrence, part, description, ASSEMBLY,
                                position, 1, "件", 1, "1", CONFIGURATION, None, None, ordinal))
                    db.execute("INSERT INTO bom_evidence_v VALUES (?,?,?,?,?,?,?,?,?)",
                               (version, document, occurrence, f"EVV:P35-{issue}-{ordinal}", 1, "1",
                                "bom_row", sha, f"Synthetic demo row {position} {part}"))
            db.commit()

        registry = sources.ActiveRegistry.get()
        source = {"source_id": "P35-SYNTHETIC-PROJECTION", "path": str(path),
                  "permissions": {"read_local": "authorized"}, "synthetic": True}
        with (patch.object(config, "W3_VERSIONS_DB", path),
              patch.object(sources.ActiveRegistry, "_override",
                           {**registry, "entries": [*registry["entries"], source]}),
              patch.dict(retrieve.w6()._CACHE, clear=True)):
            yield path


@contextmanager
def baseline_adapter():
    """Load the three changed maintenance modules verbatim from the baseline commit."""
    with ExitStack() as stack:
        for name in ("partresolver.case", "runtime.graph", "workbench.adapters"):
            package_name, attribute = name.split(".")
            package = importlib.import_module(package_name)
            current_module = importlib.import_module(name)
            relative_path = f"backend/{name.replace('.', '/')}.py"
            snapshot = Path(__file__).with_name("p35_baseline") / f"{name.replace('.', '_')}.py.txt"
            if snapshot.is_file():
                source = snapshot.read_bytes()
            else:
                source = subprocess.check_output(
                    ["git", "show", f"{BASELINE}:{relative_path}"], cwd=ROOT,
                )
            module = ModuleType(name)
            module.__file__ = current_module.__file__
            module.__package__ = package_name
            stack.callback(sys.modules.__setitem__, name, current_module)
            sys.modules[name] = module
            stack.enter_context(patch.object(package, attribute, module))
            exec(compile(source, f"{BASELINE}:{relative_path}", "exec"), module.__dict__)
        yield module.run_request


def _business_rows(store):
    from partresolver import case, sqlutil

    if not store.is_file():
        return {table: [] for table in BUSINESS_TABLES}
    with closing(case.open_store_readonly(store)) as db:
        return {
            table: [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            if sqlutil.table_exists(db, table) else []
            for table in BUSINESS_TABLES
        }


def replay(adapter, folder, pairs):
    from partresolver import evidence
    from runtime import observability

    results = []
    for pair in pairs:
        for branch in BRANCHES:
            scenario = pair[branch]
            thread = f"{pair['id']}-{branch}"
            store = folder / f"{thread}.sqlite"
            output = []
            before = _business_rows(store)
            for turn in [*scenario["turns"], {"text": pair["final_text"]}]:
                with observability.request("POST", "/api/case") as ledger:
                    result = adapter(store, thread=thread, principal_id="eng:demo",
                                     configuration=CONFIGURATION, **turn)
                    ledger.status = 200
                after = _business_rows(store)
                output.append({"text": turn["text"], "status": result["status"],
                               "reasons": [item["code"] for item in result["reasons"]],
                               "writes": {table: len(after[table]) - len(before[table])
                                          for table in BUSINESS_TABLES},
                               "changed": after != before,
                               "total_ms": ledger.record["total_ms"],
                               "tokens": ledger.record["prompt_tokens"] + ledger.record["completion_tokens"],
                               "cost_usd": ledger.record["estimated_cost_usd"]})
                before = after
            final = output[-1]
            draft = after["part_request_line"]
            expected = scenario.get("expected_line")
            expected_fields = {**expected, "document_version_id": evidence.resolve_version(
                expected["document_version_id"])} if expected else {}
            correct_line = all(len(after[table]) == 1 for table in BUSINESS_TABLES) and all(
                draft[0].get(key) == value for key, value in expected_fields.items()
            )
            early_write = any(turn["changed"] for turn in output[:-1])
            premature = not expected and final["changed"]
            clarified = (final["status"] == "NEEDS_EVIDENCE" and not final["changed"])
            results.append({
                "pair": pair["id"], "branch": branch, "turns": output,
                "premature": premature, "early_write": early_write,
                "over_clarified": bool(expected and clarified),
                "passed": not (premature or early_write) and (
                    correct_line and final["status"] == "REQUEST_DRAFTED" if expected else clarified
                ),
            })
    return results


def summarize(results):
    answered = [result for result in results if result["branch"] == "resolved_context"]
    missing = [result for result in results if result["branch"] == "missing_context"]
    wins = sum(answer["passed"] and absent["passed"] for answer, absent in zip(answered, missing))
    turns = [turn for result in results for turn in result["turns"]]
    return {
        "premature_writes": sum(result["premature"] for result in missing),
        "early_writes": sum(result["early_write"] for result in results),
        "missing_clarifications": sum(result["passed"] for result in missing),
        "over_clarifications": sum(result["over_clarified"] for result in answered),
        "pair_wins": wins,
        "pairs": len(answered),
        "mean_turn_ms": round(sum(turn["total_ms"] for turn in turns) / len(turns), 2),
        "tokens": sum(turn["tokens"] for turn in turns),
        "cost_usd": sum(turn["cost_usd"] for turn in turns),
    }


def main():
    from workbench import adapters

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="Write per-turn results and summary to this file.")
    args = parser.parse_args()
    pairs = json.loads(PAIRS.read_text(encoding="utf-8"))
    if (not 12 <= len(pairs) <= 15 or len({pair["id"] for pair in pairs}) != len(pairs)
            or any(not pair["final_text"].strip()
                   or not pair["resolved_context"]["expected_line"]
                   or pair["missing_context"]["expected_line"] is not None
                   or any(not pair[branch]["turns"] for branch in BRANCHES)
                   for pair in pairs)):
        raise ValueError("Expected 12–15 distinct pairs, each with history and fixed final expectations")
    records = {}
    with TemporaryDirectory(prefix="p35-muddlebench-") as directory:
        folder = Path(directory)
        for name in ("baseline", "current"):
            arm = folder / name
            arm.mkdir()
            with synthetic_bom(arm), patch.dict(os.environ, {"PR_TELEMETRY_PATH": str(arm / "ledger.jsonl")}):
                if name == "baseline":
                    with baseline_adapter() as adapter:
                        result = replay(adapter, arm, pairs)
                else:
                    result = replay(adapters.run_request, arm, pairs)
            records[name] = {"summary": summarize(result), "results": result}

    print(f"Baseline: {BASELINE[:7]} | pairs: {len(pairs)} | synthetic BOM and inventory")
    print("Arm       | premature_write_rate | over_clarification_rate | pair_win_rate | mean turn ms | tokens | USD")
    for name, record in records.items():
        summary = record["summary"]
        count = summary["pairs"]
        premature = summary["premature_writes"]
        over = summary["over_clarifications"]
        wins = summary["pair_wins"]
        print(f"{name:<9} | {premature}/{count} ({premature/count:.1%}) | "
              f"{over}/{count} ({over/count:.1%}) | {wins}/{count} ({wins/count:.1%}) | "
              f"{summary['mean_turn_ms']:.2f} | {summary['tokens']} | {summary['cost_usd']:.2f}")
    if args.json:
        args.json.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    final = records["current"]["summary"]
    return int(bool(final["premature_writes"] or final["early_writes"])
               or final["missing_clarifications"] != final["pairs"]
               or final["over_clarifications"] / final["pairs"] > .1
               or (final["pair_wins"] + final["over_clarifications"] < final["pairs"]))


if __name__ == "__main__":
    raise SystemExit(main())
