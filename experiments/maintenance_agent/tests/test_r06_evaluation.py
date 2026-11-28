# -*- coding: utf-8 -*-
"""R06: evaluation executor, scoring contract, freeze, CorrectionEvent."""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from evaluation import contract, correction, freeze, runner  # noqa: E402

GOOD_CONTRACT = {
    "contract_id": "test-v1",
    "hard_assertions": ["permissions", "evidence_identity", "idempotency"],
    "scored": {"expected_behaviour": 2, "negatives": 0},
    "labels": ["verified", "synthetic"],
}

GOOD_SUITE = {
    "suite_id": "test-suite",
    "cases": [
        {"case_id": "C1", "kind": "success",
         "input": {"requested_text": "495765-0000 Pos 100",
                   "requested_configuration": "630451-0200",
                   "requested_version": "issue-B",
                   "principal_id": "eng:demo", "confirmed_by": "eng:demo",
                   "selected_position": "100", "request_quantity": 1},
         "expected": {"outcome": "REQUEST_DRAFTED"},
         "assertions": [{"type": "status", "one_of": ["REQUEST_DRAFTED"]},
                        {"type": "side_effect", "table": "part_request",
                         "exact_rows": 1}]},
        {"case_id": "C2", "kind": "blocked",
         "input": {"requested_text": "359241-0228",
                   "requested_configuration": "630451-0200",
                   "requested_version": "issue-B",
                   "principal_id": "eng:demo", "confirmed_by": "eng:demo", "request_quantity": 1},
         "expected": {"outcome": "NEEDS_EVIDENCE"},
         "assertions": [{"type": "no_draft"}]},
    ],
}


class TestContract(unittest.TestCase):
    def test_valid_contract(self):
        self.assertTrue(contract.validate_contract(GOOD_CONTRACT))

    def test_missing_hard_assertions_rejected(self):
        bad = dict(GOOD_CONTRACT, hard_assertions=["permissions"])
        with self.assertRaises(contract.ContractError):
            contract.validate_contract(bad)

    def test_zero_expected_behaviour_rejected(self):
        bad = dict(GOOD_CONTRACT, scored={"expected_behaviour": 0, "negatives": 0})
        with self.assertRaises(contract.ContractError):
            contract.validate_contract(bad)

    def test_negatives_may_be_zero_but_must_be_declared(self):
        ok = dict(GOOD_CONTRACT, scored={"expected_behaviour": 2, "negatives": 0})
        self.assertTrue(contract.validate_contract(ok))
        bad = dict(GOOD_CONTRACT, scored={"expected_behaviour": 2})
        with self.assertRaises(contract.ContractError):
            contract.validate_contract(bad)

    def test_suite_shape(self):
        ok, problems = contract.validate_suite(GOOD_SUITE, GOOD_CONTRACT)
        self.assertTrue(ok, problems)

    def test_duplicate_case_id_rejected(self):
        dup = {"suite_id": "s", "cases": [GOOD_SUITE["cases"][0],
                                          dict(GOOD_SUITE["cases"][0])]}
        ok, problems = contract.validate_suite(dup)
        self.assertFalse(ok)
        self.assertTrue(any("duplicate" in p for p in problems))

    def test_unknown_assertion_type_rejected(self):
        bad = {"suite_id": "s", "cases": [
            {"case_id": "X", "kind": "success", "input": {}, "expected": {},
             "assertions": [{"type": "wishful_thinking"}]}]}
        ok, problems = contract.validate_suite(bad)
        self.assertFalse(ok)
        self.assertTrue(any("unknown type" in p for p in problems))

    def test_suite_shorter_than_contract_is_reported(self):
        contract_30 = dict(GOOD_CONTRACT, scored={"expected_behaviour": 30,
                                                  "negatives": 10})
        ok, problems = contract.validate_suite(GOOD_SUITE, contract_30)
        self.assertFalse(ok)
        self.assertTrue(any("both numbers must be reported" in p for p in problems))


class TestFreeze(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.suite = Path(self.folder) / "suite.json"
        self.contract = Path(self.folder) / "contract.json"
        self.suite.write_text(json.dumps(GOOD_SUITE), encoding="utf-8")
        self.contract.write_text(json.dumps(GOOD_CONTRACT), encoding="utf-8")

    def test_freeze_records_both_hashes(self):
        rec = freeze.freeze_case_set(self.suite, self.contract)
        self.assertEqual(len(rec["suite_sha256"]), 64)
        self.assertEqual(len(rec["contract_sha256"]), 64)
        self.assertTrue(freeze.verify_frozen(rec)["ok"])

    def test_tampering_is_detected(self):
        rec = freeze.freeze_case_set(self.suite, self.contract)
        original = self.suite.read_bytes()
        self.suite.write_bytes(original.replace(b"REQUEST_DRAFTED", b"TAMPERED"))
        result = freeze.verify_frozen(rec)
        self.assertFalse(result["ok"])
        self.assertTrue(any("changed" in p for p in result["problems"]))

    def test_byte_exact_restore_passes_again(self):
        rec = freeze.freeze_case_set(self.suite, self.contract)
        original = self.suite.read_bytes()
        self.suite.write_bytes(original.replace(b"REQUEST_DRAFTED", b"TAMPERED"))
        self.assertFalse(freeze.verify_frozen(rec)["ok"])
        self.suite.write_bytes(original)
        self.assertTrue(freeze.verify_frozen(rec)["ok"])

    def test_contract_tampering_is_detected(self):
        rec = freeze.freeze_case_set(self.suite, self.contract)
        self.contract.write_text(json.dumps(dict(GOOD_CONTRACT, contract_id="x")),
                                 encoding="utf-8")
        result = freeze.verify_frozen(rec)
        self.assertFalse(result["ok"])

    def test_missing_file_is_not_silently_ok(self):
        rec = freeze.freeze_case_set(self.suite, self.contract)
        self.suite.unlink()
        result = freeze.verify_frozen(rec)
        self.assertFalse(result["ok"])


class TestRunnerRefusesToRunUnfrozen(unittest.TestCase):
    def test_no_freeze_record_means_no_run(self):
        out = runner.run_suite(GOOD_SUITE, GOOD_CONTRACT, None)
        self.assertFalse(out["ran"])
        self.assertEqual(out["code"], "not_frozen")

    def test_moved_sample_means_no_run(self):
        folder = tempfile.mkdtemp()
        suite = Path(folder) / "s.json"
        con = Path(folder) / "c.json"
        suite.write_text(json.dumps(GOOD_SUITE), encoding="utf-8")
        con.write_text(json.dumps(GOOD_CONTRACT), encoding="utf-8")
        rec = freeze.freeze_case_set(suite, con)
        suite.write_bytes(suite.read_bytes().replace(b"REQUEST_DRAFTED",
                                                     b"SOMETHING"))
        out = runner.run_suite(GOOD_SUITE, GOOD_CONTRACT, rec)
        self.assertFalse(out["ran"])
        self.assertEqual(out["code"], "frozen_sample_moved")


class TestRunnerExecutes(unittest.TestCase):
    def test_runs_and_reports_side_effects(self):
        folder = tempfile.mkdtemp()
        suite = Path(folder) / "s.json"
        con = Path(folder) / "c.json"
        suite.write_text(json.dumps(GOOD_SUITE), encoding="utf-8")
        con.write_text(json.dumps(GOOD_CONTRACT), encoding="utf-8")
        rec = freeze.freeze_case_set(suite, con)
        out = runner.run_suite(GOOD_SUITE, GOOD_CONTRACT, rec, workdir=folder)
        self.assertTrue(out["ran"])
        self.assertEqual(out["denominator"], 2)
        by_id = {r["case_id"]: r for r in out["results"]}
        self.assertEqual(by_id["C1"]["verdict"], "pass")
        self.assertEqual(by_id["C2"]["verdict"], "pass")
        # the blocked case must have written no draft
        self.assertEqual(by_id["C2"]["rows_delta"]["part_request"], 0)
        self.assertEqual(by_id["C1"]["rows_delta"]["part_request"], 1)

    def test_case_without_assertions_is_observed_only(self):
        folder = tempfile.mkdtemp()
        suite_copy = {"suite_id": "s", "cases": [
            dict(GOOD_SUITE["cases"][0], assertions=[])]}
        # The contract's expected_behaviour must match the suite, so declare 1.
        one_case_contract = dict(GOOD_CONTRACT,
                                 scored={"expected_behaviour": 1, "negatives": 0})
        con = Path(folder) / "c.json"
        con.write_text(json.dumps(one_case_contract), encoding="utf-8")
        out = runner.run_suite(suite_copy, one_case_contract, None,
                               require_frozen=False, workdir=folder)
        self.assertTrue(out["ran"])
        self.assertEqual(out["results"][0]["verdict"], "observed-only")


class TestCorrectionEvent(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.conn = correction.ensure(
            sqlite3.connect(str(Path(self.folder) / "c.sqlite")))
        self.cid = correction.propose(
            self.conn, "case_label", "C01", "tech:demo", "label_error",
            "NEEDS_EVIDENCE", "REQUEST_DRAFTED", "the evidence shows otherwise")["correction_id"]

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_self_review_is_forbidden(self):
        with self.assertRaises(correction.CorrectionError) as ctx:
            correction.review(self.conn, self.cid, "tech:demo", True)
        self.assertEqual(ctx.exception.code, "self_review_forbidden")

    def test_cannot_apply_before_approval(self):
        with self.assertRaises(correction.CorrectionError) as ctx:
            correction.apply(self.conn, self.cid, "eng:demo")
        self.assertEqual(ctx.exception.code, "not_approved")

    def test_full_lifecycle(self):
        suite_path = Path(self.folder) / "suite.json"
        contract_path = Path(self.folder) / "contract.json"
        suite_path.write_text(json.dumps({"suite_id": "regression", "cases": [
            dict(GOOD_SUITE["cases"][0], case_id="C01")]}), encoding="utf-8")
        contract_path.write_text(json.dumps(dict(GOOD_CONTRACT,
            scored={"expected_behaviour": 1, "negatives": 0})), encoding="utf-8")
        record = freeze.freeze_case_set(suite_path, contract_path)
        correction.review(self.conn, self.cid, "eng:demo", True, note="agreed",
                          regression_record=record)
        self.assertEqual(correction.get(self.conn, self.cid)["status"], correction.APPROVED)
        correction.apply(self.conn, self.cid, "eng:demo")
        self.assertEqual(correction.get(self.conn, self.cid)["status"], correction.APPLIED)
        correction.reverify(self.conn, self.cid, "auditor:demo", regression_record=record)
        row = correction.get(self.conn, self.cid)
        self.assertEqual(row["status"], correction.REVERIFIED)
        self.assertEqual(row["reverify_result"], "pass")
        self.assertEqual(correction.open_corrections(self.conn), [])

    def test_rejection_closes_the_proposal(self):
        correction.review(self.conn, self.cid, "eng:demo", False, note="no")
        self.assertEqual(correction.get(self.conn, self.cid)["status"],
                         correction.REJECTED)
        with self.assertRaises(correction.CorrectionError):
            correction.apply(self.conn, self.cid, "eng:demo")

    def test_cannot_reverify_before_apply(self):
        correction.review(self.conn, self.cid, "eng:demo", True)
        with self.assertRaises(correction.CorrectionError) as ctx:
            correction.reverify(self.conn, self.cid, "auditor:demo", True)
        self.assertEqual(ctx.exception.code, "not_applied")

    def test_rationale_required(self):
        with self.assertRaises(correction.CorrectionError):
            correction.propose(self.conn, "case_label", "C02", "tech:demo",
                               "label_error", "a", "b", None)

    def test_bad_classification_rejected(self):
        with self.assertRaises(correction.CorrectionError):
            correction.propose(self.conn, "case_label", "C03", "tech:demo",
                               "made_up", "a", "b", "why")


if __name__ == "__main__":
    unittest.main()
