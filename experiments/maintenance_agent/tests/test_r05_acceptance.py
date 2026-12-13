"""R05 acceptance through public commands and isolated SQLite state."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from threading import Barrier

from partresolver import case, cli, dispatch, sqlutil


def _cli(capsys, store, command, *arguments):
    code = cli.main([command, "--store", str(store), *arguments])
    return code, json.loads(capsys.readouterr().out)


def _draft(capsys, store, thread="P01", version="issue-B", principal="eng:demo", confirm=True):
    args = ["--thread", thread, "--principal", principal, "--version", version,
            "--text", "495765-0000 Pos 100"]
    if confirm:
        args.extend(["--confirmed-by", principal, "--quantity", "1"])
    code, outcome = _cli(capsys, store, "request", *args)
    assert code == 0
    return outcome


def _approve(capsys, store, request_id):
    code, result = _cli(capsys, store, "approve", "--request-id", request_id)
    assert code == 0 and result["decision"] == "APPROVED", result


def _counts(conn):
    return tuple(sqlutil.count_rows(conn, table) for table in (
        "outbox_event", "work_order", "dispatch_receipt", "submission_review_task",
    ))


def test_changed_case_version_refuses_old_draft_and_current_draft_can_submit(tmp_path, capsys):
    store = tmp_path / "cases.sqlite"
    old = _draft(capsys, store)
    old_id = old["request"]["request_id"]
    _approve(capsys, store, old_id)
    changed = _draft(capsys, store, version="2003", confirm=False)
    assert old["case_id"] == changed["case_id"] and changed["revision"] == 2
    code, submit = _cli(capsys, store, "submit", "--request-id", old_id)
    assert code == 0 and not submit["submitted"]
    assert submit["gate"]["code"] == "version_changed_since_approval"
    with closing(case.open_store_readonly(store)) as conn:
        assert _counts(conn) == (0, 0, 0, 0)
    new = _draft(capsys, store, version="2003")
    new_id = new["request"]["request_id"]
    _approve(capsys, store, new_id)
    code, result = _cli(capsys, store, "submit", "--request-id", new_id)
    assert code == 0 and result["submitted"]
    with closing(case.open_store_readonly(store)) as conn:
        assert _counts(conn) == (1, 1, 1, 1)
        assert conn.execute("SELECT unit FROM work_order_acceptance").fetchone()[0] == "件"
        assert conn.execute("SELECT document_version_id FROM work_order").fetchone()[0] == (
            new["readback"]["lines"][0]["document_version_id"]
        )


def test_lock_rechecks_after_enqueue_and_keeps_payload_immutable(tmp_path, capsys):
    for field, value, refusal in (("request_quantity", 999, "payload_mismatch"),
                                  ("bound_version", "2003", "version_changed_since_approval")):
        store = tmp_path / (field + ".sqlite")
        draft = _draft(capsys, store)
        request_id = draft["request"]["request_id"]
        _approve(capsys, store, request_id)
        with closing(case.open_store(store)) as receiver, closing(case.open_store(store)) as writer:
            event_id = dispatch.enqueue(receiver, request_id, principal_id="eng:demo")["event_id"]
            if field == "request_quantity":
                writer.execute("UPDATE part_request_line SET request_quantity=? WHERE request_id=?",
                               (value, request_id))
                writer.commit()
            else:
                case.set_binding(writer, draft["case_id"], bound_version=value)
            attempt = dispatch.deliver(receiver, event_id)
            assert attempt["code"] == refusal
            assert _counts(receiver) == (1, 0, 0, 0)
            assert receiver.execute("SELECT status FROM outbox_event").fetchone()[0] == "BLOCKED"


def test_blocked_request_cannot_be_reapproved(tmp_path, capsys):
    store = tmp_path / "blocked.sqlite"
    request_id = _draft(capsys, store)["request"]["request_id"]
    with closing(case.open_store(store)) as conn:
        conn.execute("UPDATE part_request SET status='BLOCKED' WHERE request_id=?", (request_id,))
        conn.commit()
    code, result = _cli(capsys, store, "approve", "--request-id", request_id)
    assert code == 4 and result["code"] == "request_not_approvable"
    with closing(case.open_store_readonly(store)) as conn:
        assert _counts(conn) == (0, 0, 0, 0)
        assert sqlutil.count_rows(conn, "part_request_approval") == 0


def test_first_approval_rechecks_bom_identity_and_confirmed_quantity(tmp_path, capsys):
    for field, value, reason in (("part_number", "359241-0228", "evidence_field_mismatch"),
                                 ("request_quantity", 999, "approval_confirmation_changed")):
        store = tmp_path / (field + ".sqlite")
        request_id = _draft(capsys, store)["request"]["request_id"]
        with closing(case.open_store(store)) as conn:
            conn.execute(f"UPDATE part_request_line SET {field}=? WHERE request_id=?", (value, request_id))
            conn.commit()
        code, result = _cli(capsys, store, "approve", "--request-id", request_id)
        assert code == 4 and result["code"] == reason
        with closing(case.open_store_readonly(store)) as conn:
            assert sqlutil.count_rows(conn, "part_request_approval") == 0
            assert _counts(conn) == (0, 0, 0, 0)


def test_real_review_task_insert_failure_can_retry_same_event_from_cli(tmp_path, capsys):
    store = tmp_path / "retry.sqlite"
    request_id = _draft(capsys, store)["request"]["request_id"]
    _approve(capsys, store, request_id)
    with closing(case.open_store(store)) as conn:
        conn.execute("CREATE TRIGGER fail_task BEFORE INSERT ON submission_review_task "
                     "BEGIN SELECT RAISE(ABORT, 'review task unavailable'); END")
    code, failed = _cli(capsys, store, "submit", "--request-id", request_id)
    assert code == 0 and failed["result"]["code"] == "delivery_failed"
    with closing(case.open_store(store)) as conn:
        assert _counts(conn) == (1, 0, 0, 0)
        assert conn.execute("SELECT status FROM outbox_event").fetchone()[0] == "PENDING"
        conn.execute("DROP TRIGGER fail_task")
    code, retry = _cli(capsys, store, "submit", "--request-id", request_id)
    assert code == 0 and retry["submitted"] and retry["event_id"] == failed["event_id"]
    with closing(case.open_store(store)) as conn:
        assert _counts(conn) == (1, 1, 1, 1)
        assert dispatch.reconcile(conn)["consistent"]


def test_lost_reply_recovery_only_attaches_to_actual_accepted_order(tmp_path, capsys):
    store = tmp_path / "lost.sqlite"
    request_id = _draft(capsys, store)["request"]["request_id"]
    _approve(capsys, store, request_id)
    _, lost = _cli(capsys, store, "submit", "--request-id", request_id, "--simulate-lost-reply")
    assert lost["result"]["code"] == "reply_lost"
    _, before = _cli(capsys, store, "reconcile")
    assert not before["consistent"] and before["work_orders"] == 1 and before["receipts"] == 0
    code, refused = _cli(capsys, store, "reconcile", "--recover", "--principal", "auditor:demo")
    assert code == 4 and refused["code"] == "not_authorised"
    with closing(case.open_store(store)) as conn:
        conn.execute("UPDATE work_order SET quantity=999")
        conn.commit()
    _, mismatched = _cli(capsys, store, "reconcile", "--recover")
    assert not mismatched["consistent"] and mismatched["receipts"] == 0
    assert mismatched["recovery_results"][0]["code"] == "acceptance_mismatch"
    with closing(case.open_store(store)) as conn:
        conn.execute("UPDATE work_order SET quantity=1")
        conn.commit()
    _draft(capsys, store, version="2003", confirm=False)
    code, recovered = _cli(capsys, store, "reconcile", "--recover")
    assert code == 0 and recovered["consistent"]
    assert recovered["recovery_results"][0]["work_order_id"] == lost["result"]["work_order_id"]
    with closing(case.open_store_readonly(store)) as conn:
        assert _counts(conn) == (1, 1, 1, 1)


def test_concurrent_delivery_and_reconciliation_by_identity(tmp_path, capsys):
    store = tmp_path / "concurrent.sqlite"
    requests = [_draft(capsys, store, thread=name)["request"]["request_id"] for name in ("A", "B")]
    for request_id in requests:
        _approve(capsys, store, request_id)
        start = Barrier(2, timeout=15)

        def submit():
            with closing(case.open_store(store)) as conn:
                start.wait()
                claim = dispatch.enqueue(conn, request_id, principal_id="eng:demo")
                event_id = claim["event_id"] if claim["enqueued"] else claim["event"]["event_id"]
                return dispatch.deliver(conn, event_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = [future.result(timeout=25) for future in
                        (executor.submit(submit), executor.submit(submit))]
        assert sum(result["delivered"] for result in outcomes) == 1
        assert any(result.get("code") == "already_delivered" for result in outcomes)

    with closing(case.open_store(store)) as conn:
        assert _counts(conn) == (2, 2, 2, 2)
        left, right = conn.execute("SELECT * FROM dispatch_receipt ORDER BY receipt_id").fetchall()
        conn.executemany("UPDATE dispatch_receipt SET work_order_id=? WHERE receipt_id=?",
                         [(right["work_order_id"], left["receipt_id"]),
                          (left["work_order_id"], right["receipt_id"])])
        conn.commit()
        report = dispatch.reconcile(conn)
        assert report["work_orders"] == report["receipts"] == 2
        assert not report["consistent"] and len(report["mismatched_events"]) == 2
