# -*- coding: utf-8 -*-
"""Run the repair walkthrough using disposable local SQLite stores."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "backend" / "run.py"
ENGINEER = ("--principal", "eng:demo", "--confirmed-by", "eng:demo", "--quantity", "1")
DRAFT_TABLES = ("part_request", "part_request_line", "audit_event")
DELIVERY_TABLES = ("outbox_event", "work_order", "dispatch_receipt", "submission_review_task")
STEPS = []


class DemoFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise DemoFailure(message)


def call(*args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run([sys.executable, "-B", str(RUN), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8",
                          cwd=ROOT, env=env, timeout=60)
    require(proc.returncode == 0,
            "%s 退出 %d：%s" % (args[0], proc.returncode, (proc.stderr or proc.stdout).strip()[-500:]))
    try:
        body = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DemoFailure("%s 未返回 JSON" % args[0]) from exc
    require(isinstance(body, dict) and bool(body), "%s 未返回有效结果" % args[0])
    return body


def row_counts(store, tables):
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return tuple(conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                     if name in present else 0 for name in tables)


def trace(store, case_id, request_id=None):
    before = hashlib.sha256(store.read_bytes()).digest()
    args = ["trace-request", "--store", store, "--case-id", case_id]
    if request_id:
        args.extend(["--request-id", request_id])
    result = call(*args)
    require(before == hashlib.sha256(store.read_bytes()).digest(), "追踪读取改变了业务库")
    require(result.get("found") is True and (result.get("case") or {}).get("case_id") == case_id,
            "追踪未返回正确的维修单")
    return result


def step(title):
    def register(fn):
        STEPS.append((title, fn))
        return fn
    return register


@step("1. 检查本机环境")
def _health(state):
    counts = call("doctor", "--strict").get("counts") or {}
    require(counts.get("FAIL") == 0 and counts.get("total", 0) > 0, "环境自检结果缺失或失败")
    print("   检查 %s 项，PASS %s / FAIL %s / UNVERIFIED %s"
          % (counts["total"], counts["PASS"], counts["FAIL"], counts.get("UNVERIFIED", 0)))


@step("2. 回查原厂证据锚点")
def _anchors(state):
    rows = call("anchors").get("anchors")
    require(isinstance(rows, list) and len(rows) == 2, "应当回查两个证据锚点")
    expected = {"P01": ("495765-0000", "100", 481, 480),
                "F01": ("359241-0228", "A022.1", 469, 468)}
    observed = {}
    for row in rows:
        name = row["case"]
        drawing = row["drawing_lookup"]
        require(row.get("found") is True and drawing.get("found") is True,
                "%s 未找到 BOM 或装配图" % name)
        observed[name] = (row["part_number"], row["requested_position"],
                          row["bom_pdf_page"], drawing["drawing_pdf_page"])
        print("   %s %s 位号 %s，BOM 第 %s 页，装配图第 %s 页" % (name, *observed[name]))
    require(observed == expected, "锚点的料号、位号或授权资料页发生变化")


@step("3. P01 垫圈从查件走到模拟工单")
def _success(state):
    store = state["store"]
    out = call("request", "--store", store, "--thread", "DEMO-P01", *ENGINEER,
               "--text", "进料机构更换垫圈 495765-0000 位号 100", "--version", "issue-B")
    require(out.get("status") == "REQUEST_DRAFTED", "P01 未生成待审核单")
    line, = out["readback"]["lines"]
    expected = ("495765-0000", "100", 481, 4, 1, "件")
    fields = ("part_number", "bom_position", "pdf_page", "bom_quantity", "request_quantity", "unit")
    require(tuple(line.get(field) for field in fields) == expected, "P01 明细与授权锚点不符")
    rid = out["request"]["request_id"]
    denied = call("submit", "--store", store, "--request-id", rid)
    require(denied.get("submitted") is False and denied.get("gate", {}).get("code") == "not_approved",
            "未经批准的草稿应在提报前阻断")
    require(row_counts(store, DELIVERY_TABLES) == (0, 0, 0, 0), "未经批准发生了投递写入")
    approved = call("approve", "--store", store, "--request-id", rid)
    require(approved.get("decision") == "APPROVED"
            and approved.get("document_version_id") == line["document_version_id"], "审批未绑定草稿版次")
    result = call("submit", "--store", store, "--request-id", rid)
    require(result.get("submitted") is True, "已批准的 P01 未生成模拟工单")
    delivery = result["result"]
    require(delivery.get("work_order_id") and delivery.get("receipt_id"), "模拟工单或回执缺失")
    reconciled = call("reconcile", "--store", store)
    require(reconciled.get("consistent") is True and row_counts(store, DELIVERY_TABLES) == (1, 1, 1, 1),
            "工单、回执和复核任务没有对账一致")
    state["p01"] = {"case_id": out["case_id"], "request_id": rid, "line": line, "delivery": delivery}
    print("   BOM 用量 4，本次 1 件。未批零投递，批准后 1 工单 / 1 回执 / 1 复核任务")
    print("   工单 %s，回执 %s" % (delivery["work_order_id"], delivery["receipt_id"]))


@step("4. F01 缺位号，停在待补证")
def _blocked(state):
    store = state["recovery_store"]
    out = call("request", "--store", store, "--thread", "DEMO-F01", *ENGINEER,
               "--text", "标牌 359241-0228 损坏，请确认备件", "--version", "issue-B")
    require(out.get("status") == "NEEDS_EVIDENCE" and "part_exists_at_multiple_positions" in out.get("reasons", []),
            "F01 没有报告多位号待澄清")
    require(out.get("check") is None and out.get("request") is None, "待补证时出现了核验结论或草稿")
    require(row_counts(store, DRAFT_TABLES + DELIVERY_TABLES) == (0,) * 7, "补证前出现业务写入")
    case_id = out["case_id"]
    observed = trace(store, case_id)
    first, = observed["observations"]
    require(first["revision"] == out["revision"] == 1 and first.get("check") is None
            and any(c["tool"] == "search_candidates" and c["ok"] for c in first["tool_calls"])
            and observed.get("requests") == [], "零草稿时无法完整回放拒绝记录")
    state["f01_case"] = case_id
    print("   %s rev 1，%s，草稿和提报均零新增" % (case_id, out["status"]))


@step("5. 补上位号，恢复同一维修单")
def _resume(state):
    store = state["recovery_store"]
    out = call("request", "--store", store, "--thread", "DEMO-F01", *ENGINEER, "--position", "A022.1")
    require(out.get("status") == "REQUEST_DRAFTED" and out.get("case_id") == state["f01_case"]
            and out.get("revision") == 2, "F01 补证没有恢复同一维修单")
    line, = out["readback"]["lines"]
    require((line["part_number"], line["bom_position"], line["pdf_page"],
             line["document_version_id"]) == ("359241-0228", "A022.1", 469,
                                              state["p01"]["line"]["document_version_id"]),
            "F01 补证没有保留料号、版次或确认位号")
    require(row_counts(store, DRAFT_TABLES) == (1, 1, 1), "补证后草稿、明细或审计数量不符")
    print("   同一维修单 rev 2，位号 A022.1，BOM 第 469 页，单据待审核")


@step("6. 回放草稿证据和工单审计")
def _audit(state):
    p01 = state["p01"]
    rid = p01["request_id"]
    out = trace(state["store"], p01["case_id"], rid)
    obs, = out["observations"]
    saved, = out["requests"]
    line, = saved["lines"]
    require(saved["request"]["status"] == "DELIVERED" and line == p01["line"], "归档草稿与送达记录不一致")
    tools = {c["tool"] for c in obs["tool_calls"] if c["ok"]}
    require({"search_candidates", "get_evidence"} <= tools and obs.get("check") == "passed",
            "追踪没有检索、取证和核验记录")
    require(line["occurrence_id"] in obs["approved_occurrences"] and line["evidence_digest"]
            and line["evidence_digest"] == obs["evidence_digest"], "草稿与核验证据绑定不一致")
    events = {a["event_kind"]: a["payload"] for a in out["audit"] if a["request_id"] == rid}
    kinds = ("request_drafted", "request_approved", "submission_enqueued", "submission_delivered")
    require(all(kind in events for kind in kinds), "工单审计缺少审批或投递记录")
    require(all(events["submission_delivered"].get(key) == p01["delivery"][key]
                for key in ("work_order_id", "receipt_id")), "审计工单或回执 ID 无法互校")
    recovered = trace(state["recovery_store"], state["f01_case"])
    require([(o["revision"], o["check"]) for o in recovered["observations"]] == [(1, None), (2, "passed")],
            "F01 的阻断和恢复不能在同一审计中回放")
    print("   P01 证据摘要与 occurrence 一致，草稿 / 审批 / 入队 / 送达审计齐全")
    print("   F01 两次观察可回放，第一次缺位号，第二次核验通过")


def main():
    runtime = ROOT / ".artifacts" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="partresolver-demo-", dir=runtime) as folder:
        state = {"store": Path(folder) / "p01.sqlite", "recovery_store": Path(folder) / "f01.sqlite"}
        print("PartResolver · 维修备件五分钟演示（本地模拟）")
        for title, run in STEPS:
            print("\n" + title)
            try:
                run(state)
            except (DemoFailure, OSError, sqlite3.Error, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                print("   失败：%s" % exc)
                return 1
    print("\nAll six steps behaved as documented.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
