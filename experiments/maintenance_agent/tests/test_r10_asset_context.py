# -*- coding: utf-8 -*-
"""R10 acceptance & unit tests: asset-level options, retrofit history, and live-fact gating.

Covers all four R10 release gates with real SQLite side-effect verification:
  1. Dual-asset comparison: same query + different asset_id -> different parts & occurrences,
     reproducible across repeated runs, and traceable to synthetic installation/retrofit basis + BOM rows.
  2. Needs-evidence & recovery: missing asset_id, unknown asset_id, pending/unapproved/conflicting
     retrofit -> zero drafts and zero deliveries; after engineer approves/activates retrofit,
     resuming the SAME Case keeps both revisions and drafts the updated part.
  3. Approval invalidation (with unchanged PDF version!):
     - retrofit updated AFTER approve, BEFORE enqueue -> zero outbox/work_order/receipt;
     - retrofit updated AFTER enqueue, BEFORE deliver -> outbox BLOCKED, zero work_order/receipt;
     - newly verified request with updated asset context can be drafted, approved, and delivered cleanly.
  4. Compatibility: existing P01 & F01 workbench/CLI flows and read-only audit replay still pass.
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
PORT = 8772
BASE = "http://127.0.0.1:%d" % PORT

sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP.parent))

from partresolver import asset_context, case, dispatch, request as req_mod  # noqa: E402
from workbench import adapters  # noqa: E402

DELIVERY = ("outbox_event", "work_order", "dispatch_receipt", "submission_review_task")
DRAFT = ("part_request", "part_request_line", "revision_confirmation", "audit_event")
ROLLER_QUERY = "摆动滚轮磨损，申请更换滚轮"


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
    store = tmp_path_factory.mktemp("r10") / "workbench.sqlite"
    env = dict(os.environ)
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": ";".join([str(ROOT / "src"),
                                str(ROOT / "experiments" / "eval_004" / "_env" / "site")]),
    })
    log_path = store.parent / "workbench.log"
    log_file = open(str(log_path), "wb")
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "workbench.server",
         "--store", str(store), "--port", str(PORT)],
        cwd=str(APP), env=env,
        stdout=subprocess.DEVNULL, stderr=log_file)
    if not _wait_up():
        proc.kill()
        raise RuntimeError("workbench did not start")
    yield store
    proc.kill()
    proc.wait(timeout=10)
    try:
        log_file.close()
    except OSError:
        pass


class _NoReuse(urllib.request.HTTPHandler):
    def http_open(self, req):
        req.add_header("Connection", "close")
        return super().http_open(req)


_OPENER = urllib.request.build_opener(_NoReuse)
READ_TIMEOUT = 120.0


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
    if not Path(store).is_file():
        return {t: 0 for t in tables}
    with closing(sqlite3.connect(store)) as conn:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: (conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                    if t in present else 0) for t in tables}


# ================================================================= gate 1
def test_dual_asset_comparison_same_query_different_parts_and_reproducible(server):
    """Gate 1: A1-SYN-01 (0150S -> 2523928-0000) vs A1-SYN-02 (0200S -> 2543086-0000)."""
    store = server
    before = counts(store, DRAFT + DELIVERY)

    res_a = []
    res_b = []
    for _ in range(2):
        s1, b1 = get("/api/search", text=ROLLER_QUERY, version="issue-B",
                     configuration="630451-0200", asset_id="A1-SYN-01", principal="tech:demo")
        s2, b2 = get("/api/search", text=ROLLER_QUERY, version="issue-B",
                     configuration="630451-0200", asset_id="A1-SYN-02", principal="tech:demo")
        assert s1 == 200 and b1["ok"], b1
        assert s2 == 200 and b2["ok"], b2
        res_a.append(b1["result"])
        res_b.append(b2["result"])

    # Repeatability
    assert res_a[0]["candidates"] == res_a[1]["candidates"]
    assert res_b[0]["candidates"] == res_b[1]["candidates"]

    r1, r2 = res_a[0], res_b[0]
    c1, = r1["candidates"]
    c2, = r2["candidates"]
    assert c1["part_number"] == "2523928-0000"
    assert c2["part_number"] == "2543086-0000"
    assert c1["occurrence_id"] != c2["occurrence_id"]
    assert c1["assembly_number"] == c2["assembly_number"] == "2523930-0100"
    assert str(c1["bom_position"]) == str(c2["bom_position"]) == "130"
    assert c1["pdf_page"] == c2["pdf_page"] == 183

    ac1 = r1["asset_context"]
    ac2 = r2["asset_context"]
    assert ac1["basis_kind"] == "installed_baseline"
    assert ac1["basis_id"] == "SYN-COMMISSION-A1-01"
    assert ac2["basis_kind"] == "retrofit"
    assert ac2["basis_id"] == "RF-2026-0200S"
    assert ac2["active_retrofit"]["evidence_ref"] == "SYN-ECO-2026-014"
    assert any(x["part_number"] == "2523928-0000" for x in ac2["excluded_options"])

    # Read-only browse writes nothing
    assert counts(store, DRAFT + DELIVERY) == before


# ================================================================= gate 2
def test_missing_unknown_and_pending_retrofit_block_then_recover_same_case(server):
    """Gate 2: missing/unknown/pending retrofit -> zero drafts; after activation -> same Case recovers."""
    store = server
    before = counts(store, DRAFT + DELIVERY)

    # 1. Missing asset_id on multi-option roller query -> zero drafts
    s, b = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R10-MISSING-ASSET",
        "text": ROLLER_QUERY, "version": "issue-B", "quantity": 1,
    })
    assert s == 200 and b["ok"]
    assert b["result"]["status"] == "NEEDS_EVIDENCE"
    assert b["result"]["reasons"][0]["code"] == "asset_id_required"
    assert b["result"]["request"] is None
    assert counts(store, DRAFT + DELIVERY) == before

    # 2. Unknown asset_id -> zero drafts
    s, b = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R10-UNKNOWN-ASSET",
        "text": ROLLER_QUERY, "version": "issue-B", "asset_id": "A1-UNKNOWN-999", "quantity": 1,
    })
    assert s == 200 and b["ok"]
    assert b["result"]["status"] == "NEEDS_EVIDENCE"
    assert b["result"]["reasons"][0]["code"] == "unknown_asset_id"
    assert b["result"]["request"] is None
    assert counts(store, DRAFT + DELIVERY) == before

    # 3. Pending/unapproved retrofit on A1-SYN-03-PENDING -> NEEDS_EVIDENCE, zero drafts
    s, b = post("/api/case", {
        "principal_id": "eng:demo", "thread": "R10-PENDING-RECOVER",
        "text": ROLLER_QUERY, "version": "issue-B", "asset_id": "A1-SYN-03-PENDING", "quantity": 1,
    })
    assert s == 200 and b["ok"]
    blocked = b["result"]
    case_id = blocked["case_id"]
    assert blocked["status"] == "NEEDS_EVIDENCE"
    assert blocked["revision"] == 1
    assert blocked["reasons"][0]["code"] == "retrofit_evidence_missing"
    assert blocked["request"] is None
    assert counts(store, DRAFT + DELIVERY) == before

    # 4. Non-engineer cannot activate retrofit
    s, b = post("/api/asset/retrofit", {
        "principal_id": "tech:demo",
        "asset_id": "A1-SYN-03-PENDING",
        "retrofit_id": "RF-2026-PEND",
        "to_option_code": "0200B",
        "target_part_number": "2543074-0000",
        "status": "active",
        "evidence_ref": "SYN-ECO-2026-099",
    })
    assert s == 403 and b["code"] == "not_authorised"

    # 5. Engineer supplies retrofit evidence and activates it
    s, b = post("/api/asset/retrofit", {
        "principal_id": "eng:demo",
        "asset_id": "A1-SYN-03-PENDING",
        "retrofit_id": "RF-2026-PEND",
        "title": "0200B 摆动滚轮改装包（补证生效）",
        "from_option_code": "0150S",
        "to_option_code": "0200B",
        "from_part_number": "2523928-0000",
        "target_part_number": "2543074-0000",
        "effective_from": "2026-05-01T00:00:00+00:00",
        "status": "active",
        "evidence_ref": "SYN-ECO-2026-099",
        "approved_by": "eng:demo",
    })
    assert s == 200 and b["ok"]
    assert b["result"]["status"] == "ok"
    assert b["result"]["effective_part_number"] == "2543074-0000"

    # 6. Recover the SAME Case: read row first, then submit confirmation
    s, row_body = get("/api/row", version="issue-B", assembly="2523930-0100",
                      position="130", configuration="630451-0200", principal="eng:demo")
    # Note: position 130 in 2523930-0100 has 4 variant rows, so /api/row refuses ambiguity by design!
    # The workbench selects the exact candidate returned by /api/search for this asset:
    assert s == 400 and row_body["code"] == "row_ambiguous"
    s, search_body = get("/api/search", text=ROLLER_QUERY, version="issue-B",
                         asset_id="A1-SYN-03-PENDING", principal="eng:demo")
    assert s == 200 and len(search_body["result"]["candidates"]) == 1
    cand = search_body["result"]["candidates"][0]
    assert cand["part_number"] == "2543074-0000"

    s, rec = post("/api/case", {
        "principal_id": "eng:demo",
        "thread": "R10-PENDING-RECOVER",
        "text": "",
        "version": "issue-B",
        "asset_id": "A1-SYN-03-PENDING",
        "position": "130",
        "quantity": 1,
        "occurrence_id": cand["occurrence_id"],
        "evidence_id": cand["evidence_id"],
        "document_version_id": cand["document_version_id"],
        "confirmed_by": "eng:demo",
    })
    assert s == 200 and rec["ok"], rec
    recovered = rec["result"]
    assert recovered["case_id"] == case_id, "必须恢复到同一个 Case"
    assert recovered["revision"] == 2
    assert recovered["status"] == "REQUEST_DRAFTED"
    line, = recovered["readback"]["lines"]
    assert line["part_number"] == "2543074-0000"
    assert line["asset_id"] == "A1-SYN-03-PENDING"
    assert line["asset_fact_digest"] == search_body["result"]["asset_context"]["fact_digest"]

    # Trace keeps both revision 1 (blocked) and revision 2 (passed + asset_context)
    s, tr = get("/api/trace", case_id=case_id, principal="auditor:demo")
    assert s == 200 and tr["ok"]
    obs = tr["result"]["observations"]
    assert [(o["revision"], o["status"]) for o in obs] == [(1, "NEEDS_EVIDENCE"), (2, "REQUEST_DRAFTED")]
    assert obs[0]["reasons"] == ["retrofit_evidence_missing"]
    assert obs[1]["asset_context"]["basis_id"] == "RF-2026-PEND"


# ================================================================= gate 3
def test_approval_invalidation_before_enqueue_and_before_delivery_same_pdf_version(tmp_path):
    """Gate 3: retrofit changes AFTER approval with PDF version UNCHANGED (issue-B) must block delivery."""
    # Case 3A: approve -> update asset retrofit BEFORE enqueue -> zero outbox/work_order/receipt
    store_a = tmp_path / "gate3a.sqlite"
    adapters.open_store(store_a).close()
    s1 = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                    asset_id="A1-SYN-01", store_path=store_a)
    cand1 = s1["candidates"][0]
    assert cand1["part_number"] == "2523928-0000"
    draft_a = adapters.run_request(
        store_a, text=ROLLER_QUERY, thread="G3A", principal_id="eng:demo",
        confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-01",
        position="130", quantity=1,
        occurrence_id=cand1["occurrence_id"], evidence_id=cand1["evidence_id"],
        document_version_id=cand1["document_version_id"],
    )
    req_a = draft_a["request"]["request_id"]
    apr_a = adapters.approve(store_a, req_a, "eng:demo")
    assert apr_a["decision"] == "APPROVED"

    # Now perform a retrofit on A1-SYN-01 WITHOUT changing PDF version (still issue-B)!
    adapters.update_asset_retrofit(store_a, {
        "asset_id": "A1-SYN-01",
        "retrofit_id": "RF-2026-A01-UPGRADE",
        "title": "A1-SYN-01 升级为 0200S（issue-B 版次不变）",
        "from_option_code": "0150S",
        "to_option_code": "0200S",
        "from_part_number": "2523928-0000",
        "target_part_number": "2543086-0000",
        "effective_from": "2026-02-01T00:00:00+00:00",
        "status": "active",
        "evidence_ref": "SYN-ECO-2026-301",
        "approved_by": "eng:demo",
    }, principal_id="eng:demo")

    sub_a = adapters.submit(store_a, req_a, "eng:demo", "issue-B")
    assert sub_a["submitted"] is False
    assert sub_a["gate"]["code"] == "asset_retrofit_changed_since_approval"
    assert counts(store_a, DELIVERY) == {t: 0 for t in DELIVERY}

    # Re-verify & re-draft with updated asset context -> succeeds end-to-end
    s1_new = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                        asset_id="A1-SYN-01", store_path=store_a)
    cand_new = s1_new["candidates"][0]
    assert cand_new["part_number"] == "2543086-0000"
    draft_new = adapters.run_request(
        store_a, text=ROLLER_QUERY, thread="G3A-NEW", principal_id="eng:demo",
        confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-01",
        position="130", quantity=1,
        occurrence_id=cand_new["occurrence_id"], evidence_id=cand_new["evidence_id"],
        document_version_id=cand_new["document_version_id"],
    )
    req_new = draft_new["request"]["request_id"]
    adapters.approve(store_a, req_new, "eng:demo")
    sub_new = adapters.submit(store_a, req_new, "eng:demo", "issue-B")
    assert sub_new["submitted"] is True
    assert counts(store_a, DELIVERY) == {t: 1 for t in DELIVERY}

    # Case 3B: approve -> enqueue -> update asset retrofit BEFORE deliver -> outbox BLOCKED, 0 work orders
    store_b = tmp_path / "gate3b.sqlite"
    adapters.open_store(store_b).close()
    s2 = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                    asset_id="A1-SYN-02", store_path=store_b)
    cand2 = s2["candidates"][0]
    assert cand2["part_number"] == "2543086-0000"
    draft_b = adapters.run_request(
        store_b, text=ROLLER_QUERY, thread="G3B", principal_id="eng:demo",
        confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-02",
        position="130", quantity=1,
        occurrence_id=cand2["occurrence_id"], evidence_id=cand2["evidence_id"],
        document_version_id=cand2["document_version_id"],
    )
    req_b = draft_b["request"]["request_id"]
    adapters.approve(store_b, req_b, "eng:demo")

    with closing(adapters.open_store(store_b)) as conn:
        enq = dispatch.enqueue(conn, req_b, "issue-B", principal_id="eng:demo")
        assert enq["enqueued"] is True
        event_id = enq["event_id"]

    # Change active retrofit on A1-SYN-02 AFTER enqueue and BEFORE deliver (PDF version still issue-B)
    adapters.update_asset_retrofit(store_b, {
        "asset_id": "A1-SYN-02",
        "retrofit_id": "RF-2026-A02-V065",
        "title": "A1-SYN-02 再次改装为 V065（入队后变更，PDF 版次不变）",
        "from_option_code": "0200S",
        "to_option_code": "V065",
        "from_part_number": "2543086-0000",
        "target_part_number": "2543085-0000",
        "effective_from": "2026-07-01T00:00:00+00:00",
        "status": "active",
        "evidence_ref": "SYN-ECO-2026-302",
        "approved_by": "eng:demo",
    }, principal_id="eng:demo")

    with closing(adapters.open_store(store_b)) as conn:
        res_deliv = dispatch.deliver(conn, event_id, "issue-B")
        assert res_deliv["delivered"] is False
        assert res_deliv["code"] == "asset_retrofit_changed_since_approval"
        assert conn.execute("SELECT status FROM outbox_event WHERE event_id=?", (event_id,)).fetchone()[0] == "BLOCKED"
    assert counts(store_b, ("work_order", "dispatch_receipt", "submission_review_task")) == {
        "work_order": 0, "dispatch_receipt": 0, "submission_review_task": 0
    }


def test_overlapping_active_retrofits_conflict_blocks(tmp_path):
    """Conflicting overlapping retrofits must block into NEEDS_EVIDENCE with zero draft."""
    store = tmp_path / "conflict.sqlite"
    with closing(adapters.open_store(store)) as conn:
        asset_context.ensure(conn, seed=True)
        # Insert a second active retrofit for A1-SYN-02 with overlapping effective window
        now = "2026-08-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO asset_retrofit_record ("
            " retrofit_id, asset_id, title, assembly_number, bom_position,"
            " from_option_code, to_option_code, from_part_number, target_part_number,"
            " effective_from, effective_to, status, evidence_ref, approved_by,"
            " source_kind, note, synthetic, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
            (
                "RF-2026-CONFLICT", "A1-SYN-02", "冲突改装记录", "2523930-0100", "130",
                "0150S", "0200B", "2523928-0000", "2543074-0000",
                now, None, "active", "SYN-ECO-CONFLICT", "eng:demo",
                "synthetic_retrofit_record", "并发生效测试", now, now,
            ),
        )
        conn.commit()
    out = adapters.run_request(
        store, text=ROLLER_QUERY, thread="R10-CONF", principal_id="eng:demo",
        version="issue-B", asset_id="A1-SYN-02", quantity=1,
    )
    assert out["status"] == "NEEDS_EVIDENCE"
    assert out["reasons"][0]["code"] == "retrofit_binding_conflict"
    assert out["request"] is None
    assert counts(store, DRAFT + DELIVERY)["part_request"] == 0

# ================================================================= HTTP + UI contract
def test_http_workbench_asset_endpoints_and_ui_serving(server):
    """Verify /index.html, /api/assets, /api/asset, drawing/BOM pages, and case-state reload."""
    store = server
    with _OPENER.open(BASE + "/", timeout=READ_TIMEOUT) as r:
        html = r.read().decode("utf-8")
        assert r.status == 200
        assert 'id="asset"' in html
        assert "A1-SYN-01" in html and "A1-SYN-02" in html
        assert "btnResumeCase" in html

    s, b = get("/api/assets", principal="tech:demo")
    assert s == 200 and b["ok"]
    ids = [a["asset_id"] for a in b["result"]["assets"]]
    assert {"A1-SYN-01", "A1-SYN-02", "A1-SYN-03-PENDING"} <= set(ids)

    s, a1 = get("/api/asset", asset_id="A1-SYN-01", text=ROLLER_QUERY, version="issue-B", principal="tech:demo")
    s2, a2 = get("/api/asset", asset_id="A1-SYN-02", text=ROLLER_QUERY, version="issue-B", principal="tech:demo")
    assert s == s2 == 200
    assert a1["result"]["effective_part_number"] == "2523928-0000"
    assert a2["result"]["effective_part_number"] == "2543086-0000"
    assert a1["result"]["fact_digest"] != a2["result"]["fact_digest"]

    # Drawing and BOM pages for 2523930-0100 pos 130 (page 182 & 183)
    s, dwg = get("/api/drawing", assembly="2523930-0100", version="issue-B",
                 occurrence=a2["result"]["target_record"]["occurrence_id"], principal="tech:demo")
    assert s == 200 and dwg["result"]["found"] is True
    assert dwg["result"]["drawing_pdf_page"] == 182
    assert dwg["result"]["occurrence_pdf_page"] == 183
    assert dwg["result"]["verification"] == "verified"

    # Draft, approve, submit, and reload case-state for A1-SYN-02
    s_search, b_search = get("/api/search", text=ROLLER_QUERY, version="issue-B",
                             asset_id="A1-SYN-02", principal="eng:demo")
    cand = b_search["result"]["candidates"][0]
    s, draft = post("/api/case", {
        "principal_id": "eng:demo",
        "thread": "R10-HTTP-A02",
        "text": ROLLER_QUERY,
        "version": "issue-B",
        "asset_id": "A1-SYN-02",
        "position": "130",
        "quantity": 1,
        "occurrence_id": cand["occurrence_id"],
        "evidence_id": cand["evidence_id"],
        "document_version_id": cand["document_version_id"],
        "confirmed_by": "eng:demo",
    })
    assert s == 200 and draft["result"]["status"] == "REQUEST_DRAFTED"
    req_id = draft["result"]["request"]["request_id"]
    case_id = draft["result"]["case_id"]

    # Reload via /api/case-state preserves asset_id and asset_context
    s, cs = get("/api/case-state", case_id=case_id, principal="auditor:demo")
    assert s == 200 and cs["result"]["asset_id"] == "A1-SYN-02"
    assert cs["result"]["asset_context"]["basis_id"] == "RF-2026-0200S"

    # Approve and submit succeeds
    s, apr = post("/api/approve", {"principal_id": "eng:demo", "request_id": req_id})
    assert s == 200 and apr["result"]["decision"] == "APPROVED"
    s, sub = post("/api/submit", {"principal_id": "eng:demo", "request_id": req_id})
    assert s == 200 and sub["result"]["submitted"] is True
    wo_id = sub["result"]["result"]["work_order_id"]
    s, wo = get("/api/workorder", work_order_id=wo_id, principal="auditor:demo")
    assert s == 200 and wo["result"]["work_order"]["part_number"] == "2543086-0000"


def test_r10_preserves_p01_and_f01_compatibility(server):
    """Gate 4: P01 & F01 work without specifying asset_id."""
    s, b = get("/api/search", text="进料机构更换垫圈 495765-0000 位号 100",
               version="issue-B", configuration="630451-0200", principal="tech:demo")
    assert s == 200 and len(b["result"]["candidates"]) == 1
    assert b["result"]["candidates"][0]["part_number"] == "495765-0000"
    assert b["result"].get("asset_context") is None

    s2, b2 = get("/api/search", text="标牌 359241-0228 损坏，请确认备件",
                 version="issue-B", principal="tech:demo")
    assert s2 == 200 and b2["result"]["status"] == "clarify"
    assert any(p["bom_position"] == "A022.1" for p in b2["result"]["position_options"])

def test_explicit_wrong_option_part_for_asset_is_blocked_with_zero_draft(tmp_path):
    """Querying an obsolete/wrong option part for an asset must block at both adapter & graph with zero draft."""
    from runtime import graph as rgraph
    store = tmp_path / "mismatch.sqlite"
    with pytest.raises(adapters.WorkbenchRefused) as exc_info:
        adapters.run_request(
            store, text="2543086-0000 Pos 130", thread="R10-MISMATCH-ADAPTER",
            principal_id="eng:demo", version="issue-B", asset_id="A1-SYN-01",
            position="130", quantity=1,
            occurrence_id="OCCV:e42eb7544ba22affb596",
            evidence_id="EVV:586df210620f739b5e38",
            document_version_id="DV:34102060932f22cc3714",
            confirmed_by="eng:demo",
        )
    assert exc_info.value.code == "asset_option_mismatch"
    assert counts(store, DRAFT + DELIVERY)["part_request"] == 0

    out = rgraph.build_graph(None, str(store)).invoke({
        "thread_id": "R10-MISMATCH-GRAPH",
        "principal_id": "eng:demo",
        "requested_text": "2543086-0000 Pos 130",
        "requested_version": "issue-B",
        "asset_id": "A1-SYN-01",
        "budget_left": 8,
        "confirmed_by": "eng:demo",
        "selected_position": "130",
        "request_quantity": 1,
        "occurrence_id": "OCCV:e42eb7544ba22affb596",
    })
    assert out["status"] == "HUMAN_REVIEW"
    assert out["reasons"][0]["code"] == "asset_option_mismatch"
    assert out.get("request") is None
    assert counts(store, DRAFT + DELIVERY)["part_request"] == 0

# ================================================================= rework gates
def test_conflicting_option_code_and_part_refused_with_zero_writes(server, tmp_path):
    """Rework #1: 0200S + 2543074-0000 (which is 0200B on PDF p.183) must be refused cleanly."""
    store = tmp_path / "opt_conflict.sqlite"
    adapters.open_store(store).close()

    before_ctx = adapters.resolve_asset(store, "A1-SYN-01", text=ROLLER_QUERY, version="issue-B", principal_id="eng:demo")
    assert before_ctx["effective_option_code"] == "0150S"
    assert before_ctx["effective_part_number"] == "2523928-0000"

    s, b = post("/api/asset/retrofit", {
        "principal_id": "eng:demo",
        "asset_id": "A1-SYN-01",
        "retrofit_id": "RF-BAD-OPT",
        "to_option_code": "0200S",
        "target_part_number": "2543074-0000",
        "effective_from": "2026-03-01T00:00:00+00:00",
        "status": "active",
        "evidence_ref": "SYN-ECO-BAD",
        "approved_by": "eng:demo",
    })
    assert s == 400 and b["ok"] is False and b["code"] == "asset_retrofit_refused"

    with pytest.raises(adapters.WorkbenchRefused):
        adapters.update_asset_retrofit(store, {
            "asset_id": "A1-SYN-01",
            "retrofit_id": "RF-BAD-OPT",
            "to_option_code": "0200S",
            "target_part_number": "2543074-0000",
            "effective_from": "2026-03-01T00:00:00+00:00",
            "status": "active",
            "evidence_ref": "SYN-ECO-BAD",
            "approved_by": "eng:demo",
        }, principal_id="eng:demo")

    after_ctx = adapters.resolve_asset(store, "A1-SYN-01", text=ROLLER_QUERY, version="issue-B", principal_id="eng:demo")
    assert after_ctx["effective_option_code"] == "0150S"
    assert after_ctx["effective_part_number"] == "2523928-0000"
    assert after_ctx["basis_id"] == "SYN-COMMISSION-A1-01"
    assert counts(store, DRAFT + DELIVERY) == {t: 0 for t in DRAFT + DELIVERY}


def test_inverted_or_empty_effective_window_preserves_existing_retrofit(tmp_path):
    """Rework #2: inverted (end < start) or zero-width (end == start) window must refuse before superseding."""
    store = tmp_path / "window.sqlite"
    adapters.open_store(store).close()

    before = adapters.resolve_asset(store, "A1-SYN-02", text=ROLLER_QUERY, version="issue-B", principal_id="eng:demo")
    assert before["effective_option_code"] == "0200S"
    assert before["effective_part_number"] == "2543086-0000"
    assert before["basis_id"] == "RF-2026-0200S"

    for bad_from, bad_to in (
        ("2026-08-01T00:00:00+00:00", "2026-07-01T00:00:00+00:00"),
        ("2026-08-01T00:00:00+00:00", "2026-08-01T00:00:00+00:00"),
    ):
        with pytest.raises(adapters.WorkbenchRefused) as exc_info:
            adapters.update_asset_retrofit(store, {
                "asset_id": "A1-SYN-02",
                "retrofit_id": "RF-INVERTED",
                "to_option_code": "V065",
                "target_part_number": "2543085-0000",
                "effective_from": bad_from,
                "effective_to": bad_to,
                "status": "active",
                "evidence_ref": "SYN-ECO-INV",
                "approved_by": "eng:demo",
            }, principal_id="eng:demo")
        assert exc_info.value.code == "asset_retrofit_refused"

    after = adapters.resolve_asset(store, "A1-SYN-02", text=ROLLER_QUERY, version="issue-B", principal_id="eng:demo")
    assert after["effective_option_code"] == "0200S"
    assert after["effective_part_number"] == "2543086-0000"
    assert after["basis_id"] == "RF-2026-0200S"
    assert after["fact_digest"] == before["fact_digest"]


def test_cross_asset_case_isolation_and_ui_unique_thread_wiring(server, tmp_path):
    """Rework #3: same query for two assets uses separate Cases; cross-asset thread reuse is blocked;
    opening a second asset's draft does not block submitting the first asset's approved request.
    """
    with _OPENER.open(BASE + "/", timeout=READ_TIMEOUT) as r:
        html = r.read().decode("utf-8")
        assert "newTaskThread(" in html
        assert 'WB-" + (S.query' not in html

    store = tmp_path / "isolation.sqlite"
    adapters.open_store(store).close()

    s1 = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                    asset_id="A1-SYN-01", store_path=store)
    c1 = s1["candidates"][0]
    d1 = adapters.run_request(
        store, text=ROLLER_QUERY, thread="WB-A1-SYN-01-T1", principal_id="eng:demo",
        confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-01",
        position="130", quantity=1,
        occurrence_id=c1["occurrence_id"], evidence_id=c1["evidence_id"],
        document_version_id=c1["document_version_id"],
    )
    assert d1["status"] == "REQUEST_DRAFTED"
    req1 = d1["request"]["request_id"]
    adapters.approve(store, req1, "eng:demo")

    s2 = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                    asset_id="A1-SYN-02", store_path=store)
    c2 = s2["candidates"][0]
    with pytest.raises(adapters.WorkbenchRefused):
        adapters.run_request(
            store, text=ROLLER_QUERY, thread="WB-A1-SYN-01-T1", principal_id="eng:demo",
            confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-02",
            position="130", quantity=1,
            occurrence_id=c2["occurrence_id"], evidence_id=c2["evidence_id"],
            document_version_id=c2["document_version_id"],
        )

    d2 = adapters.run_request(
        store, text=ROLLER_QUERY, thread="WB-A1-SYN-02-T2", principal_id="eng:demo",
        confirmed_by="eng:demo", version="issue-B", asset_id="A1-SYN-02",
        position="130", quantity=1,
        occurrence_id=c2["occurrence_id"], evidence_id=c2["evidence_id"],
        document_version_id=c2["document_version_id"],
    )
    assert d2["status"] == "REQUEST_DRAFTED"
    assert d2["case_id"] != d1["case_id"]

    sub1 = adapters.submit(store, req1, "eng:demo")
    assert sub1["submitted"] is True
    assert counts(store, ("part_request", "work_order", "dispatch_receipt")) == {
        "part_request": 2, "work_order": 1, "dispatch_receipt": 1
    }

# ============================================================ second rework
def test_plain_bom_row_without_option_annotation_cannot_be_registered(tmp_path):
    """Rework-2 P0: a Common-Parts row with no original option annotation must be refused.

    issue-B p.183 lists pos 020 = 1036328-0000 LID under "Common Parts"; there is no
    0200S annotation there. Registering it as the installed 0200S option produced a
    real engineering confirmation in the previous round.
    """
    store = tmp_path / "plain_row.sqlite"
    adapters.open_store(store).close()

    with pytest.raises(adapters.WorkbenchRefused) as exc_info:
        adapters.update_asset_retrofit(store, {
            "asset_id": "A1-SYN-01",
            "retrofit_id": "RF-PLAIN-LID",
            "title": "把普通盖板登记为滚轮选件（反例）",
            "assembly_number": "2523930-0100",
            "bom_position": "020",
            "from_option_code": "0150S",
            "to_option_code": "0200S",
            "from_part_number": "2523928-0000",
            "target_part_number": "1036328-0000",
            "effective_from": "2026-03-01T00:00:00+00:00",
            "status": "active",
            "evidence_ref": "SYN-ECO-PLAIN",
            "approved_by": "eng:demo",
        }, principal_id="eng:demo")
    assert exc_info.value.code == "asset_retrofit_refused"

    # The asset keeps its real installed baseline and nothing was written anywhere.
    ctx = adapters.resolve_asset(store, "A1-SYN-01", text=ROLLER_QUERY,
                                 version="issue-B", principal_id="eng:demo")
    assert ctx["effective_option_code"] == "0150S"
    assert ctx["effective_part_number"] == "2523928-0000"
    assert ctx["basis_id"] == "SYN-COMMISSION-A1-01"
    assert counts(store, DRAFT + DELIVERY) == {t: 0 for t in DRAFT + DELIVERY}

    # Roller lookup must not recommend the LID.
    search = adapters.search_candidates(ROLLER_QUERY, "630451-0200", "issue-B", "eng:demo",
                                        asset_id="A1-SYN-01", store_path=store)
    assert [c["part_number"] for c in search["candidates"]] == ["2523928-0000"]


def test_genuinely_common_part_still_works_without_option_code(tmp_path):
    """A common part remains usable through the normal path (no option code claimed)."""
    store = tmp_path / "common.sqlite"
    adapters.open_store(store).close()
    # P01 washer: normal case path, no asset/option involvement.
    # The workbench contract still requires an evidence-bound confirmation.
    found = adapters.search_candidates("进料机构更换垫圈 495765-0000 位号 100",
                                       "630451-0200", "issue-B", "eng:demo",
                                       store_path=store)
    cand, = found["candidates"]
    draft = adapters.run_request(
        store, text="进料机构更换垫圈 495765-0000 位号 100",
        thread="R10-COMMON-P01", principal_id="eng:demo", confirmed_by="eng:demo",
        version="issue-B", configuration="630451-0200", position="100", quantity=1,
        occurrence_id=cand["occurrence_id"], evidence_id=cand["evidence_id"],
        document_version_id=cand["document_version_id"],
    )
    assert draft["status"] == "REQUEST_DRAFTED"
    line, = draft["readback"]["lines"]
    assert line["part_number"] == "495765-0000"
    assert line["asset_id"] is None


def test_retrofit_id_cannot_move_between_assets(tmp_path):
    """Rework-2 P1: an existing retrofit id must keep its owner; asset_id is immutable."""
    store = tmp_path / "owner.sqlite"
    adapters.open_store(store).close()
    before = adapters.resolve_asset(store, "A1-SYN-02", text=ROLLER_QUERY,
                                    version="issue-B", principal_id="eng:demo")
    assert before["effective_option_code"] == "0200S"
    assert before["basis_id"] == "RF-2026-0200S"

    # Device 01 claims device 02's retrofit id with otherwise valid parameters.
    with pytest.raises(adapters.WorkbenchRefused) as exc_info:
        adapters.update_asset_retrofit(store, {
            "asset_id": "A1-SYN-01",
            "retrofit_id": "RF-2026-0200S",
            "title": "跨资产复用已有改装编号（反例）",
            "from_option_code": "0150S",
            "to_option_code": "0200S",
            "from_part_number": "2523928-0000",
            "target_part_number": "2543086-0000",
            "effective_from": "2026-06-01T00:00:00+00:00",
            "status": "active",
            "evidence_ref": "SYN-ECO-2026-014",
            "approved_by": "eng:demo",
        }, principal_id="eng:demo")
    assert exc_info.value.code == "asset_retrofit_refused"

    # Device 02 is untouched; device 01 was not silently converted.
    after2 = adapters.resolve_asset(store, "A1-SYN-02", text=ROLLER_QUERY,
                                     version="issue-B", principal_id="eng:demo")
    assert after2["effective_option_code"] == "0200S"
    assert after2["effective_part_number"] == "2543086-0000"
    assert after2["basis_id"] == "RF-2026-0200S"
    assert after2["fact_digest"] == before["fact_digest"]

    after1 = adapters.resolve_asset(store, "A1-SYN-01", text=ROLLER_QUERY,
                                    version="issue-B", principal_id="eng:demo")
    assert after1["effective_option_code"] == "0150S"
    assert after1["effective_part_number"] == "2523928-0000"
    assert after1["basis_id"] == "SYN-COMMISSION-A1-01"

    # A legitimate in-place update of the SAME owner still works and bumps the facts.
    with closing(adapters.open_store(store)) as conn:
        from partresolver import asset_context
        updated = asset_context.upsert_retrofit(
            conn, asset_id="A1-SYN-02", retrofit_id="RF-2026-0200S",
            title="A1-SYN-02 0200S 重新核验", to_option_code="0200S",
            target_part_number="2543086-0000",
            effective_from="2026-06-01T00:00:00+00:00", status="active",
            evidence_ref="SYN-ECO-2026-014-R2", approved_by="eng:demo",
            principal_id="eng:demo",
        )
    assert updated["effective_option_code"] == "0200S"
    assert updated["active_retrofit"]["evidence_ref"] == "SYN-ECO-2026-014-R2"
    assert updated["fact_digest"] != before["fact_digest"]

def test_retrofit_ownership_is_immutable_even_at_the_database_layer(tmp_path):
    """The ownership rule is enforced by SQLite too, not only by the service."""
    store = tmp_path / "trigger.sqlite"
    with closing(adapters.open_store(store)) as conn:
        asset_context.ensure(conn, seed=True)
        owner = conn.execute(
            "SELECT asset_id FROM asset_retrofit_record WHERE retrofit_id='RF-2026-0200S'"
        ).fetchone()[0]
        assert owner == "A1-SYN-02"
        with pytest.raises(sqlite3.Error):
            conn.execute("UPDATE asset_retrofit_record SET asset_id='A1-SYN-01'"
                         " WHERE retrofit_id='RF-2026-0200S'")
            conn.commit()
        conn.rollback()
        still = conn.execute(
            "SELECT asset_id FROM asset_retrofit_record WHERE retrofit_id='RF-2026-0200S'"
        ).fetchone()[0]
        assert still == "A1-SYN-02"
