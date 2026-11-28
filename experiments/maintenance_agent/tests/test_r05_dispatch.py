# -*- coding: utf-8 -*-
"""R05: simulated submission -- gate, version traps, outbox, receipt, reconcile."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import approval, case, dispatch, request as req  # noqa: E402
from runtime import graph  # noqa: E402

V1 = "DV:34102060932f22cc3714"
V2 = "DV:2743b9ae7cd5e41c529c"
OPTS = dict(principal_id="eng:demo", requested_configuration="630451-0200",
            requested_version="issue-B", budget_left=8, confirmed_by="eng:demo")


class _Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = str(Path(self.folder) / "store.sqlite")
        self.conn = case.open_store(self.path)
        dispatch.ensure(self.conn)
        self.thread = "T-%s" % id(self)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def draft(self, **over):
        payload = dict(OPTS, thread_id=self.thread,
                       requested_text="495765-0000 Pos 100", request_quantity=1)
        payload.update(over)
        out = graph.build_graph(None, self.path).invoke(payload)
        return out, (out.get("request") or {}).get("request_id")

    def approve(self, rid, case_id, version=V1, principal="eng:demo"):
        return approval.approve(self.conn, rid, case_id, principal, version)

    def count(self, table):
        return self.conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]


class TestGateBlocksBeforeOutbox(_Base):
    def test_unapproved_draft_cannot_be_enqueued(self):
        out, rid = self.draft()
        self.assertEqual(out["status"], "REQUEST_DRAFTED")
        g = dispatch.gate(self.conn, rid, V1)
        self.assertFalse(g["allowed"])
        self.assertEqual(g["code"], "not_approved")
        e = dispatch.enqueue(self.conn, rid, V1)
        self.assertFalse(e["enqueued"])
        self.assertEqual(self.count("outbox_event"), 0)
        self.assertEqual(self.count("work_order"), 0)

    def test_blocked_request_has_zero_deliveries(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        self.conn.execute("UPDATE part_request SET status='BLOCKED'"
                          " WHERE request_id=?", (rid,))
        self.conn.commit()
        g = dispatch.gate(self.conn, rid, V1)
        self.assertFalse(g["allowed"])
        self.assertEqual(g["code"], "request_blocked")
        self.assertEqual(self.count("outbox_event"), 0)

    def test_unauthorised_principal_cannot_submit(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        g = dispatch.gate(self.conn, rid, V1, principal_id="tech:demo")
        self.assertFalse(g["allowed"])
        self.assertEqual(g["code"], "not_authorised")

    def test_auditor_has_no_submit_permission(self):
        from partresolver import policy
        with self.assertRaises(policy.NotAuthorised):
            policy.require("auditor:demo", "request:submit")


class TestVersionTraps(_Base):
    def test_version_changed_after_approval_blocks_enqueue(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"], V1)
        g = dispatch.gate(self.conn, rid, V2)
        self.assertFalse(g["allowed"])
        self.assertEqual(g["code"], "version_changed_since_approval")
        self.assertEqual(g["detail"]["approved_version"], V1)
        self.assertEqual(g["detail"]["current_version"], V2)
        self.assertEqual(self.count("outbox_event"), 0)

    def test_version_changed_between_precheck_and_submit(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"], V1)
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        self.assertTrue(e["enqueued"])
        d = dispatch.deliver(self.conn, e["event_id"], V2)
        self.assertFalse(d["delivered"])
        self.assertEqual(d["code"], "version_changed_since_approval")
        self.assertEqual(self.count("work_order"), 0)
        st = self.conn.execute("SELECT status FROM outbox_event").fetchone()["status"]
        self.assertEqual(st, dispatch.BLOCKED)

    def test_approval_must_name_a_version(self):
        out, rid = self.draft()
        with self.assertRaises(approval.ApprovalRefused):
            self.approve(rid, out["case_id"], None)

    def test_only_an_approver_may_approve(self):
        out, rid = self.draft()
        with self.assertRaises(approval.ApprovalRefused):
            self.approve(rid, out["case_id"], V1, principal="tech:demo")


class TestDeliveryAndReceipt(_Base):
    def test_happy_path_creates_order_and_receipt_together(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        d = dispatch.deliver(self.conn, e["event_id"], V1)
        self.assertTrue(d["delivered"])
        self.assertEqual(self.count("work_order"), 1)
        self.assertEqual(self.count("dispatch_receipt"), 1)
        r = dispatch.reconcile(self.conn)
        self.assertTrue(r["consistent"])

    def test_review_task_failure_keeps_event_retryable(self):
        """The W4 defect: consumed-but-task-missing must be impossible."""
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        d = dispatch.deliver(self.conn, e["event_id"], V1, fail_review_task=True)
        self.assertFalse(d["delivered"])
        self.assertEqual(self.count("work_order"), 0)
        st = self.conn.execute("SELECT status FROM outbox_event").fetchone()["status"]
        self.assertNotEqual(st, dispatch.DELIVERED,
                            "a failed task creation must not mark the event delivered")
        self.assertEqual(st, dispatch.PENDING)
        retry = dispatch.deliver(self.conn, e["event_id"], V1)
        self.assertTrue(retry["delivered"])
        self.assertTrue(dispatch.reconcile(self.conn)["consistent"])

    def test_lost_reply_leaves_an_orphan_order_that_reconcile_reports(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        d = dispatch.deliver(self.conn, e["event_id"], V1, lose_reply=True)
        self.assertFalse(d["delivered"])
        self.assertEqual(d["code"], "reply_lost")
        self.assertEqual(self.count("work_order"), 1)
        self.assertEqual(self.count("dispatch_receipt"), 0)
        r = dispatch.reconcile(self.conn)
        self.assertFalse(r["consistent"])
        self.assertEqual(len(r["orphan_orders"]), 1)

    def test_lost_reply_is_recoverable(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V1, lose_reply=True)
        rec = dispatch.recover_lost_reply(self.conn, e["event_id"])
        self.assertTrue(rec["recovered"])
        r = dispatch.reconcile(self.conn)
        self.assertTrue(r["consistent"])
        self.assertEqual(r["work_orders"], 1, "recovery must not create a second order")

    def test_repeated_delivery_does_not_duplicate(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V1)
        second = dispatch.deliver(self.conn, e["event_id"], V1)
        self.assertFalse(second["delivered"])
        self.assertEqual(second["code"], "already_delivered")
        self.assertEqual(self.count("work_order"), 1)


class TestIdempotency(_Base):
    def test_same_request_yields_one_event(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        a = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo",
                             operation_id="OP-1")
        b = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo",
                             operation_id="OP-1")
        self.assertTrue(a["enqueued"])
        self.assertTrue(b.get("existing"))
        self.assertEqual(self.count("outbox_event"), 1)

    def test_same_key_different_request_stays_separate(self):
        """operation_id is per request here; two requests never share an event."""
        out1, rid1 = self.draft()
        self.approve(rid1, out1["case_id"])
        e1 = dispatch.enqueue(self.conn, rid1, V1, principal_id="eng:demo",
                              operation_id="OP-SHARED")
        out2, rid2 = self.draft(thread_id=self.thread + "-b")
        self.approve(rid2, out2["case_id"])
        e2 = dispatch.enqueue(self.conn, rid2, V1, principal_id="eng:demo",
                              operation_id="OP-SHARED")
        self.assertNotEqual(e1["event_id"], e2["event_id"])
        self.assertEqual(self.count("outbox_event"), 2)


class TestReconcile(_Base):
    def test_reconcile_counts_all_three_sources(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V1)
        r = dispatch.reconcile(self.conn)
        self.assertEqual(r["work_orders"], 1)
        self.assertEqual(r["receipts"], 1)
        self.assertEqual(r["audit_delivered"], 1)
        self.assertTrue(r["consistent"])

    def test_recovered_delivery_counts_as_delivered(self):
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V1, lose_reply=True)
        dispatch.recover_lost_reply(self.conn, e["event_id"])
        r = dispatch.reconcile(self.conn)
        self.assertTrue(r["consistent"],
                        "a recovered delivery is still a delivery")

    def test_empty_store_is_consistent(self):
        r = dispatch.reconcile(self.conn)
        self.assertTrue(r["consistent"])
        self.assertEqual(r["work_orders"], 0)


class TestAuditTrail(_Base):
    def test_submission_writes_enqueue_and_deliver_events(self):
        from partresolver import audit
        out, rid = self.draft()
        self.approve(rid, out["case_id"])
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V1)
        kinds = [a["event_kind"] for a in audit.events(self.conn, case_id=out["case_id"])]
        self.assertIn("request_approved", kinds)
        self.assertIn("submission_enqueued", kinds)
        self.assertIn("submission_delivered", kinds)

    def test_blocked_submission_is_audited(self):
        from partresolver import audit
        out, rid = self.draft()
        self.approve(rid, out["case_id"], V1)
        e = dispatch.enqueue(self.conn, rid, V1, principal_id="eng:demo")
        dispatch.deliver(self.conn, e["event_id"], V2)
        kinds = [a["event_kind"] for a in audit.events(self.conn, case_id=out["case_id"])]
        self.assertIn("submission_blocked", kinds)


if __name__ == "__main__":
    unittest.main()
