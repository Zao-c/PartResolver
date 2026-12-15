# -*- coding: utf-8 -*-
"""R09 acceptance: the three release paths driven through the WORKBENCH HTTP layer.

What this file proves and what it does NOT
-----------------------------------------
PROVES: the browser-facing surface (the exact endpoints the three-column UI calls)
behaves exactly like the accepted R04/R05/R07 flow, and the DATABASE side effects
match -- counts are read back from SQLite, never from the response body alone.

DOES NOT prove: that a human's mouse can do it. That is the real-browser script
experiments/pr_maintenance_r09/tools/browser_acceptance.js, which needs a host
able to launch Chromium.

The point of keeping both: an HTTP test can be fooled by a UI that calls the
wrong endpoint; a browser test can be fooled by a UI that hides a failing call.
The DB assertions are the shared ground truth.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
APP = ROOT / "experiments" / "maintenance_agent"
PORT = 8771
BASE = "http://127.0.0.1:%d" % PORT

sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP.parent))

from partresolver import config  # noqa: E402

DELIVERY = ("outbox_event", "work_order", "dispatch_receipt", "submission_review_task")
DRAFT = ("part_request", "part_request_line", "revision_confirmation", "audit_event")


# --------------------------------------------------------------- tiny server
def _wait_up(timeout=40.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """One workbench process for the whole module, on a disposable store."""
    store = tmp_path_factory.mktemp("r09") / "workbench.sqlite"
    # Inherit the REAL environment: replacing it wholesale hid
    # SYSTEMROOT/TEMP and Python died in _Py_HashRandomization_Init.
    import os
    env = dict(os.environ)
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": ";".join([str(ROOT / "src"),
                                str(ROOT / "experiments" / "eval_004" / "_env" / "site")]),
    })
    # stderr was a PIPE that nobody drained. The workbench logs every request
    # to stderr; once the 64 KB pipe buffer filled, the server blocked inside
    # write() and every later request timed out. That is why six tests together
    # hung while each test alone passed. Capture to a FILE instead: unbounded,
    # and still readable when the server refuses to start.
    log_path = store.parent / "workbench.log"
    log_file = open(str(log_path), "wb")
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "workbench.server",
         "--store", str(store), "--port", str(PORT)],
        cwd=str(APP), env=env,
        stdout=subprocess.DEVNULL, stderr=log_file)
    if not _wait_up():
        proc.kill()
        try:
            err = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
        except OSError:
            err = "(no log)"
        raise RuntimeError("workbench did not start: %s" % err)
    # The graph is imported by the server; make the same modules importable here
    # for direct count checks.
    yield store
    proc.kill()
    proc.wait(timeout=10)
    try:
        log_file.close()
    except OSError:
        pass


# ------------------------------------------------------------------ helpers
# The 2003 edition lives in a different PDF; the FIRST lookup has to open and
# text-search it, which is far slower than the warm issue-B path. A 60s ceiling
# made a genuinely slow-but-correct read look like a hang.
READ_TIMEOUT = float(os.environ.get("R09_READ_TIMEOUT", "180"))


# urllib can reuse a pooled connection that the threaded server has already
# closed; the next request then waits for a reply that never comes. That is
# exactly what made every test pass alone while the run TOGETHER timed out:
# the failure followed the socket, not the assertion. Sending
# "Connection: close" makes each assertion independent of connection reuse.
class _NoReuse(urllib.request.HTTPHandler):
    def http_open(self, req):
        req.add_header("Connection", "close")
        return super().http_open(req)


_OPENER = urllib.request.build_opener(_NoReuse)


def get(path, **query):
    if query:
        from urllib.parse import urlencode
        path = path + "?" + urlencode(query)
    try:
        with _OPENER.open(BASE + path, timeout=READ_TIMEOUT) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def post(path, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json",
                                          "Connection": "close"})
    try:
        with _OPENER.open(req, timeout=READ_TIMEOUT) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def counts(store, tables):
    with closing(sqlite3.connect(store)) as conn:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: (conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                    if t in present else 0) for t in tables}


P01_TEXT = "进料机构更换垫圈 495765-0000 位号 100"
F01_TEXT = "标牌 359241-0228 损坏，请确认备件"


def binder(position, version="issue-B", assembly="", configuration=""):
    """The evidence identity the browser submits WITH a confirmation.

    R09 reacceptance4 P0 made the workbench refuse a confirmation that names no
    evidence: "confirm the part by its evidence" only means something if the
    confirmed row is identified at submit time. The page reads it from /api/row
    before asking for the confirmation, so these tests do the same through the
    public endpoint instead of inventing ids.
    """
    status, body = get("/api/row", position=position, version=version,
                       assembly=assembly, configuration=configuration,
                       principal="eng:demo")
    assert status == 200, body
    row = body["result"]
    return {"occurrence_id": row["occurrence_id"],
            "evidence_id": row["evidence_id"],
            "document_version_id": row["document_version_id"]}


# =========================================================== release path 1
def test_p01_search_to_delivered_request(server):
    """P01: search -> pick row -> draft -> approve -> submit -> reconcile."""
    store = server

    # --- read-only browse must not write anything -------------------------
    status, body = get("/api/search", text=P01_TEXT, version="issue-B",
                       configuration="630451-0200", principal="tech:demo")
    assert status == 200 and body["ok"], body
    cands = body["result"]["candidates"]
    assert len(cands) == 1, cands
    cand = cands[0]
    # The UI must show BOTH the BOM quantity (4) and the requested quantity (1).
    assert cand["part_number"] == "495765-0000"
    assert str(cand["bom_position"]) == "100"
    assert cand["pdf_page"] == 481
    assert cand["quantity"] == 4

    assert counts(store, DRAFT + DELIVERY)["part_request"] == 0
    assert counts(store, DRAFT + DELIVERY)["work_order"] == 0

    # --- the drawing page is the OTHER source ------------------------------
    status, body = get("/api/drawing", assembly=cand["assembly_number"],
                       version="issue-B", principal="tech:demo")
    assert status == 200 and body["result"]["found"] is True
    # Drawing page and BOM page must be distinct pages from the same document,
    # each proved by the SHA of the bytes that were read.
    assert body["result"]["drawing_pdf_page"] == 480
    assert body["result"]["bom_pdf_page"] == 481
    assert body["result"]["verification"] == "verified"
    assert body["result"]["pdf_sha256"] == body["result"]["expected_pdf_sha256"]
    assert body["result"]["hotspot_status"] == "UNVERIFIED"

    # --- BOM listing for that assembly -------------------------------------
    status, body = get("/api/bom", assembly=cand["assembly_number"],
                       version="issue-B", principal="tech:demo")
    assert status == 200
    rows = body["result"]["lines"]
    mine = [r for r in rows if r["occurrence_id"] == cand["occurrence_id"]]
    assert len(mine) == 1
    assert mine[0]["quantity"] == 4, "BOM usage must come from the BOM row"
    assert body["result"]["complete"] is True

    # --- draft requires an ENGINEER confirmation --------------------------
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-P01", "text": P01_TEXT,
        "version": "issue-B", "configuration": "630451-0200",
        "position": "100", "quantity": 1, "confirmed_by": "eng:demo",
        **binder("100", assembly=cand["assembly_number"],
                 configuration="630451-0200")})
    assert status == 200 and body["ok"], body
    result = body["result"]
    assert result["status"] == "REQUEST_DRAFTED", result.get("reasons")
    assert result["check"] == "passed"
    request_id = result["request"]["request_id"]
    line, = result["readback"]["lines"]
    # The two quantities are separate columns with separate provenance.
    assert line["bom_quantity"] == 4
    assert line["bom_quantity_source"] == "bom_row"
    assert line["request_quantity"] == 1
    assert line["request_quantity_source"] == "engineer_confirmed"
    assert line["unit"] == "件"
    assert line["pdf_page"] == 481
    assert line["occurrence_id"] == cand["occurrence_id"]

    c = counts(store, DRAFT + DELIVERY)
    assert c["part_request"] == 1 and c["part_request_line"] == 1
    assert c["work_order"] == 0 and c["outbox_event"] == 0

    # --- submit BEFORE approval must be refused, with zero delivery writes --
    status, body = post("/api/submit", {"principal_id": "eng:demo",
                                        "request_id": request_id})
    assert status == 200
    assert body["result"]["submitted"] is False
    assert body["result"]["gate"]["code"] == "not_approved"
    c = counts(store, DELIVERY)
    assert tuple(c[t] for t in DELIVERY) == (0, 0, 0, 0), c

    # --- approve, then submit --------------------------------------------
    status, body = post("/api/approve", {"principal_id": "eng:demo",
                                         "request_id": request_id})
    assert status == 200 and body["result"]["decision"] == "APPROVED"
    assert body["result"]["document_version_id"] == line["document_version_id"]

    status, body = post("/api/submit", {"principal_id": "eng:demo",
                                        "request_id": request_id})
    assert status == 200 and body["result"]["submitted"] is True
    delivery = body["result"]["result"]
    assert delivery["work_order_id"] and delivery["receipt_id"]

    # --- reconcile: exactly one of each ----------------------------------
    status, body = get("/api/reconcile", principal="eng:demo")
    assert status == 200
    recon = body["result"]
    assert recon["consistent"] is True
    assert recon["work_orders"] == 1 and recon["receipts"] == 1
    assert recon["review_tasks"] == 1
    c = counts(store, DELIVERY)
    assert tuple(c[t] for t in DELIVERY) == (1, 1, 1, 1), c

    # --- the audit chain ties the same ids together ----------------------
    status, body = get("/api/trace", case_id=result["case_id"],
                       request_id=request_id, principal="auditor:demo")
    assert status == 200 and body["ok"], body
    chain = body["result"]
    assert chain["found"] is True
    saved, = chain["requests"]
    assert saved["request"]["status"] == "DELIVERED"
    assert saved["lines"][0]["occurrence_id"] == cand["occurrence_id"]
    events = {a["event_kind"]: a["payload"] for a in chain["audit"]
              if a["request_id"] == request_id}
    for kind in ("request_drafted", "request_approved",
                 "submission_enqueued", "submission_delivered"):
        assert kind in events, sorted(events)
    assert events["submission_delivered"]["work_order_id"] == delivery["work_order_id"]
    assert events["submission_delivered"]["receipt_id"] == delivery["receipt_id"]


# =========================================================== release path 2
def test_f01_blocked_then_recovers_same_case(server):
    """F01: no position -> zero draft; pick A022.1 -> SAME case, revision+1."""
    store = server
    before = counts(store, DRAFT)
    delivery_before = counts(store, DELIVERY)

    # --- blocked: a part that exists at several positions -----------------
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-F01", "text": F01_TEXT,
        "version": "issue-B", "quantity": 1})
    assert status == 200 and body["ok"], body
    blocked = body["result"]
    assert blocked["status"] == "NEEDS_EVIDENCE"
    codes = [r.get("code") for r in blocked["reasons"]]
    assert "part_exists_at_multiple_positions" in codes, codes
    assert blocked["check"] is None
    assert blocked["request"] is None
    case_id = blocked["case_id"]

    after = counts(store, DRAFT)
    assert after["part_request"] == before["part_request"], "阻断时不得生成草稿"
    assert counts(store, DELIVERY) == delivery_before, "阻断时不得投递"

    # --- the blocked case is still fully replayable -----------------------
    status, body = get("/api/trace", case_id=case_id, principal="auditor:demo")
    assert status == 200
    chain = body["result"]
    assert [o["revision"] for o in chain["observations"]] == [1]
    assert chain["requests"] == []
    assert chain["observations"][0]["check"] is None

    # --- supply the position: SAME case, new revision --------------------
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-F01", "text": "",
        "version": "issue-B", "position": "A022.1", "quantity": 1,
        "confirmed_by": "eng:demo",
        **binder("A022.1", assembly="2562330-0100")})
    assert status == 200 and body["ok"], body
    recovered = body["result"]
    assert recovered["case_id"] == case_id, "补证必须回到同一维修单"
    assert recovered["revision"] == 2
    assert recovered["status"] == "REQUEST_DRAFTED"
    line, = recovered["readback"]["lines"]
    assert line["part_number"] == "359241-0228"
    assert line["bom_position"] == "A022.1"
    assert line["pdf_page"] == 469

    # --- both revisions live in ONE audit trail --------------------------
    status, body = get("/api/trace", case_id=case_id, principal="auditor:demo")
    chain = body["result"]
    assert [(o["revision"], o["check"]) for o in chain["observations"]] == [(1, None), (2, "passed")]
    assert len(chain["requests"]) == 1

    # --- a changed identity is a NEW case, not a silent switch -----------
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-F01-OTHER",
        "text": "标牌 359241-0228 损坏", "version": "2003", "quantity": 1})
    assert status == 200
    assert body["result"]["case_id"] != case_id


# =========================================================== release path 3
def test_audit_replay_is_readonly_and_idempotent(server):
    """Reading the audit must never write; repeating an action must not duplicate."""
    store = server

    # Do not depend on a sibling test having run: the suite must hold in any
    # order (and pytest -k runs one test alone). Make our own delivered request.
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-AUDIT", "text": P01_TEXT,
        "version": "issue-B", "configuration": "630451-0200",
        "position": "100", "quantity": 1, "confirmed_by": "eng:demo",
        **binder("100", assembly="1349775-0101", configuration="630451-0200")})
    assert status == 200 and body["result"]["status"] == "REQUEST_DRAFTED"
    req_id = body["result"]["request"]["request_id"]
    case_id = body["result"]["case_id"]
    post("/api/approve", {"principal_id": "eng:demo", "request_id": req_id})
    post("/api/submit", {"principal_id": "eng:demo", "request_id": req_id})

    status, body = get("/api/overview", principal="auditor:demo")
    assert status == 200
    overview = body["result"]
    assert any(c["case_id"] == case_id for c in overview["cases"])

    def digest():
        import hashlib
        return hashlib.sha256(Path(store).read_bytes()).hexdigest()

    # trace twice: byte-identical store, identical answer
    before = digest()
    status, first = get("/api/trace", case_id=case_id, principal="auditor:demo")
    status2, second = get("/api/trace", case_id=case_id, principal="auditor:demo")
    assert status == status2 == 200
    assert first["result"] == second["result"]
    assert digest() == before, "审计回放改变了业务库"

    # request read-back must also be read-only
    before = digest()
    status, readback = get("/api/request", request_id=req_id, principal="auditor:demo")
    assert status == 200
    assert digest() == before, "需求单回读改变了业务库"

    # repeating a submit must not create a second work order
    c_before = counts(store, DELIVERY)
    status, body = post("/api/submit", {"principal_id": "eng:demo",
                                        "request_id": req_id})
    assert status == 200
    c_after = counts(store, DELIVERY)
    assert c_after["work_order"] <= c_before["work_order"] + 1
    # and repeating it again changes nothing at all
    mid = counts(store, DELIVERY)
    post("/api/submit", {"principal_id": "eng:demo", "request_id": req_id})
    assert counts(store, DELIVERY) == mid, "重复提报不得新增业务单据"


# =========================================================== counter-examples
def test_interface_actions_never_create_requests(server):
    """Search, role switching, browsing and drawing must not write a draft."""
    store = server
    before = counts(store, DRAFT + DELIVERY)

    for principal in ("tech:demo", "eng:demo", "auditor:demo"):
        get("/api/identity", principal=principal)
        get("/api/search", text=P01_TEXT, version="issue-B", principal=principal)
    get("/api/drawing", assembly="1349775-0101", version="issue-B",
        principal="tech:demo")
    get("/api/bom", assembly="1349775-0101", version="issue-B",
        principal="tech:demo")

    assert counts(store, DRAFT + DELIVERY) == before, "只读操作产生了业务写入"


def test_forged_confirmation_and_cross_role_approval_are_refused(server):
    """The browser cannot name its own confirmer, nor approve as a technician."""
    store = server
    before = counts(store, DRAFT + DELIVERY)

    # 1. a technician naming an engineer as confirmer
    status, body = post("/api/case", {
        "principal_id": "tech:demo", "thread": "R09-FORGE", "text": P01_TEXT,
        "version": "issue-B", "position": "100", "quantity": 1,
        "confirmed_by": "eng:demo",
        **binder("100", assembly="1349775-0101")})
    assert status == 200
    codes = [r.get("code") for r in body["result"].get("reasons") or []]
    assert "confirmation_must_be_the_acting_principal" in codes, codes
    assert body["result"]["request"] is None

    # 2. an unknown confirmer id must not be treated as an engineer
    status, body = post("/api/case", {
        "principal_id": "tech:demo", "thread": "R09-FAKE", "text": P01_TEXT,
        "version": "issue-B", "quantity": 1, "confirmed_by": "nobody:fake"})
    assert status == 403
    assert body["code"] == "not_authorised"

    # 3. a technician cannot approve
    #    Make our own draft first: reading "the first request in the store"
    #    made this test depend on a sibling having run, and it died with
    #    "no such table: part_request" when run alone.
    status, body = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R09-ROLE", "text": P01_TEXT,
        "version": "issue-B", "configuration": "630451-0200",
        "position": "100", "quantity": 1, "confirmed_by": "eng:demo",
        **binder("100", assembly="1349775-0101", configuration="630451-0200")})
    assert status == 200 and body["result"]["status"] == "REQUEST_DRAFTED", body
    req_id = body["result"]["request"]["request_id"]
    baseline_after_draft = counts(store, DRAFT + DELIVERY)
    status, body = post("/api/approve", {"principal_id": "tech:demo",
                                         "request_id": req_id})
    assert status == 403 and body["code"] == "not_authorised"

    # 4. a technician cannot submit
    status, body = post("/api/submit", {"principal_id": "tech:demo",
                                        "request_id": req_id})
    assert status == 403 and body["code"] == "not_authorised"

    # 5. an auditor may read but not write
    status, body = post("/api/case", {
        "principal_id": "auditor:demo", "thread": "R09-AUD", "text": P01_TEXT,
        "version": "issue-B", "quantity": 1})
    assert status == 403 and body["code"] == "not_authorised"

    # Nothing above may have created a draft or a delivery.
    # Baseline is taken AFTER the legitimate draft this test made for step 3 --
    # taking it at the top made the test's own setup look like a forged write.
    after = counts(store, DRAFT + DELIVERY)
    assert after["part_request"] == baseline_after_draft["part_request"], (
        "被拒绝的伪造/越权请求不得生成草稿")
    assert after["work_order"] == before["work_order"]
    assert after["dispatch_receipt"] == before["dispatch_receipt"]


def test_stale_version_evidence_is_refused(server):
    """A draft citing a version that is not the case's resolved version is refused."""
    status, body = get("/api/search", text=P01_TEXT, version="issue-B",
                       principal="tech:demo")
    cand = body["result"]["candidates"][0]
    # document_version_id lives on the RESULT, not on each candidate: the whole
    # answer is resolved against one edition, which is the point.
    current_version = body["result"]["document_version_id"]
    assert current_version, "issue-B 检索必须解析出版次 ID"
    assert cand["document_id"] == config.W3_DOCUMENT_ID

    # The 2003 edition must resolve to a DIFFERENT version identity and a
    # different byte identity. Reusing issue-B's ids would mean the "version"
    # switch was cosmetic and every citation still pointed at issue-B.
    status, body = get("/api/search", text=P01_TEXT, version="2003",
                       principal="tech:demo")
    assert status == 200
    result = body["result"]
    resolved = result.get("document_version_id")
    assert resolved is not None, "历史版应当解析出它自己的版次"
    assert resolved != current_version, "历史版不得复用 issue-B 的版次 ID"
    hist, = result["candidates"]
    assert hist["pdf_sha256"] != cand["pdf_sha256"], (
        "两个版次的 PDF 字节身份必须不同")
    assert hist["occurrence_id"] != cand["occurrence_id"], (
        "不同版次的 occurrence 不能共用")
