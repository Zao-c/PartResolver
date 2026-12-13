# -*- coding: utf-8 -*-
"""Single entry point for the maintenance agent (R01 slice).

    python -m maintenance_agent.cli doctor      # environment + authorization
    python -m maintenance_agent.cli anchors     # P01/F01 evidence anchors
    python -m maintenance_agent.cli case        # one full read-only case run
    python -m maintenance_agent.cli negative    # the two counter-examples
    python -m maintenance_agent.cli bracket     # structured BLOCKED refusal

Every subcommand prints JSON to stdout so a report can quote it verbatim.
Exit codes: 0 ok, 1 check failed, 2 bad usage.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import bom_page, config, evidence, leader_preview, policy, relations, replay, retrieve, selfcheck, sources

P01 = {
    "case_id": "SYN-CASE-P01",
    "synthetic": True,
    "text": "设备 A1-DEMO-0200 的 1349775-0101 装配有一处垫圈缺损，现场已记录 Pos 100，申请 1 件",
    "equipment": {"instance_id": "A1-DEMO-0200", "model": "A1", "configuration_id": "630451-0200"},
    "expected": {"part_number": "495765-0000", "assembly": "1349775-0101",
                 "bom_position": "100", "bom_quantity": 4, "requested_quantity": 1,
                 "bom_pdf_page": 481, "drawing_pdf_page": 480},
}

F01 = {
    "case_id": "SYN-CASE-F01",
    "synthetic": True,
    "text": "设备 A1-DEMO-0200 的 2562330-0100 装配标牌模糊，口述配置 630451-0300，未找到铭牌位号",
    "equipment": {"instance_id": "A1-DEMO-0200", "model": "A1", "configuration_id": "630451-0200"},
    "spoken_configuration": "630451-0300",
    "expected": {"part_number": "359241-0228", "assembly": "2562330-0100",
                 "selected_position": "A022.1", "bom_pdf_page": 469,
                 "rejected_positions": ["A023.1", "A025.1"]},
}


def _emit(payload) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _doctor_failed(result):
    """FAIL rows only: the caller asked what is broken, not for a full dump."""
    return [row for row in result["checks"] if row["status"] == selfcheck.FAIL]


def cmd_doctor(args) -> int:
    result = selfcheck.run_all()
    total = sum(result["summary"].values())
    result["counts"] = {"total": total, **result["summary"]}
    # Emit the detail FIRST, in both modes. A --strict run that exits 1 used to
    # discard the very rows that explain the failure, so the operator saw an
    # exit code and had to re-run without --strict to learn anything.
    code = _emit(result)
    failed = _doctor_failed(result)
    if args.strict and failed:
        # A non-zero exit must still name the failing checks. Detail is already
        # on stdout; the one-line digest goes to stderr so a CI log keeps it
        # next to the exit code.
        names = ", ".join(row["check"] for row in failed)
        sys.stderr.write("doctor --strict: NOT_READY (%d failed): %s\n" % (len(failed), names))
        return 1 if code == 0 else code
    return code


def _drawing_ok(located, expected_page=None) -> bool:
    """One rule for both commands: structure + SHA + single page + expected page."""
    if located.get("verification") != "verified":
        return False
    if located.get("found") is not True:
        return False
    page = located.get("drawing_pdf_page")
    if not isinstance(page, int):
        return False
    if located.get("pdf_sha256") != located.get("expected_pdf_sha256"):
        return False
    if located.get("pdf_sha256") is None:
        return False
    if located.get("candidates") != [page]:
        return False
    if expected_page is not None and page != expected_page:
        return False
    return True


def cmd_anchors(args) -> int:
    rows = []
    for label, part, pos, page, drawing_page in (
        ("P01", "495765-0000", "100", 481, 480),
        ("F01", "359241-0228", "A022.1", 469, 468),
    ):
        data = evidence.part_evidence(part, "issue-B", "630451-0200")
        hit = [o for o in data["occurrences"] if o["bom_pos"] == pos]
        rows.append({
            "case": label,
            "part_number": part,
            "requested_position": pos,
            "found": bool(hit),
            "occurrences_in_version": data["occurrence_count"],
            "document_id": data["document_id"],
            "bom_pdf_page": hit[0]["pdf_page"] if hit else None,
            "bom_pdf_page_expected": page,
            "drawing_pdf_page_expected": drawing_page,
            "evidence_id": next((e["evidence_id"] for e in data["evidence"]
                                 if e["occurrence_id"] == hit[0]["occurrence_id"]), None) if hit else None,
            "amount_of_mismatch": len(data["sha_mismatches"]),
        })
    # drawing page and BOM page must come from different records
    for row, assembly, expected_page in ((rows[0], "1349775-0101", 480),
                                         (rows[1], "2562330-0100", 468)):
        located = evidence.locate_drawing_page(assembly, "issue-B")
        row["drawing_lookup"] = located
        # R01-C (round 3): verification must also compare the page we actually
        # resolved against the page this anchor EXPECTS. A locator that keeps its
        # SHA and structure but returns page 1 used to pass.
        row["drawing_page_verified"] = _drawing_ok(located, expected_page)

    pdf = config.W3_PDF_ISSUE_B
    page_probe = []
    # R01-C (round 4): this probe reads the PDF directly, so it must apply the
    # same physical check. It used to mark pages "verified" purely on text
    # presence, even when the document SHA did not match.
    expected_sha = evidence.version_sha("issue-B")
    actual_sha = None
    try:
        actual_sha = sources.sha256_file(pdf)
    except Exception:
        actual_sha = None
    sha_ok = bool(expected_sha) and actual_sha == expected_sha
    try:
        import fitz
        with fitz.open(str(pdf)) as doc:
            for number, needle in ((481, "1349775-0101"), (469, "2562330-0100"), (471, "2562330-0100")):
                text = doc[number - 1].get_text()
                page_probe.append({"pdf_page": number, "contains": needle,
                                   "verified": bool(sha_ok and needle in text),
                                   "sha_ok": sha_ok})
    except ImportError:
        page_probe.append({"verified": None, "reason": "PyMuPDF not available",
                           "sha_ok": sha_ok})
    return _emit({"anchors": rows, "pdf_page_probe": page_probe,
                  "note": "drawing page is a separate drawing reference (1349775-1_1_AE / 2562330-1_1_AB), "
                          "recorded in bom_page_v, not inferred from the BOM page number."})


def cmd_case(args) -> int:
    registry = sources.load_registry()
    sources.require(registry, "DOC:TP-A1-SPC-85603-0106:issue-B", "read_local")

    data = evidence.part_evidence(P01["expected"]["part_number"], "issue-B", "630451-0200")
    occ = next((o for o in data["occurrences"] if o["bom_pos"] == P01["expected"]["bom_position"]), None)
    ev_row = next((e for e in data["evidence"] if occ and e["occurrence_id"] == occ["occurrence_id"]), None)
    bom = evidence.full_bom(P01["expected"]["assembly"], "issue-B")
    bom_line = next((l for l in bom["lines"] if l["part_number"] == P01["expected"]["part_number"]
                     and l["bom_pos"] == P01["expected"]["bom_position"]), None)
    drawing = evidence.locate_drawing_page(P01["expected"]["assembly"], "issue-B")
    drawing_verified = _drawing_ok(drawing, P01["expected"].get("drawing_pdf_page"));
    inventory = sources.load_inventory()
    stock = next((i for i in inventory["items"]
                  if i["part_number"] == P01["expected"]["part_number"]), None)

    checks = {
        "occ_found": occ is not None,
        "bom_qty_is_4": bool(bom_line and bom_line["quantity"] == 4),
        "request_qty_is_1": P01["expected"]["requested_quantity"] == 1,
        "quantities_kept_apart": bool(bom_line and bom_line["quantity"] != P01["expected"]["requested_quantity"]),
        "evidence_page_481": bool(ev_row and ev_row["pdf_page"] == 481),
        "evidence_kind_bom_row": bool(ev_row and ev_row["evidence_kind"] == "bom_row"),
        "document_id_resolved": data["document_id"] is not None,
        "sha_matches_version": not data["sha_mismatches"],
        "bom_complete_no_silent_truncation": bom["complete"] and bom["row_count"] == bom["returned"],
        "drawing_page_located_not_guessed": drawing_verified,
        "drawing_page_differs_from_bom_page": (drawing.get("drawing_pdf_page") is not None
                                               and drawing.get("drawing_pdf_page") != (ev_row["pdf_page"] if ev_row else None)),
        "drawing_page_sha_checked": drawing.get("pdf_sha256") == drawing.get("expected_pdf_sha256")
                                    and drawing.get("pdf_sha256") is not None,
        "stock_snapshot_is_synthetic": bool(inventory.get("_synthetic")),
    }
    return _emit({
        "case": P01["case_id"],
        "synthetic": True,
        "input_text": P01["text"],
        "equipment": P01["equipment"],
        "document_version_id": data["document_version_id"],
        "document_id": data["document_id"],
        "candidate": {"part_number": data["part_number"],
                      "assembly": occ["assembly_number"] if occ else None,
                      "bom_position": occ["bom_pos"] if occ else None,
                      "bom_quantity": occ["quantity"] if occ else None,
                      "unit_in_bom": occ["unit"] if occ else None,
                      "requested_quantity": P01["expected"]["requested_quantity"],
                      "unit_in_request": "件"},
        "evidence": {"evidence_id": ev_row["evidence_id"] if ev_row else None,
                     "kind": ev_row["evidence_kind"] if ev_row else None,
                     "pdf_page": ev_row["pdf_page"] if ev_row else None,
                     "printed_page": ev_row["printed_page"] if ev_row else None,
                     "pdf_sha256": ev_row["pdf_sha256"] if ev_row else None,
                     "drawing_page": drawing.get("drawing_pdf_page"),
                     "drawing_reference": drawing.get("drawing_reference"),
                     # R01-C (round 4): one verdict for every published field.
                     # This used to be "found is True", so a stub page 1 with the
                     # right SHA still published drawing_verified=true while the
                     # summary said failed.
                     "drawing_verified": drawing_verified,
                     "drawing_verification": drawing.get("verification"),
                     "drawing_sha_checked": drawing.get("pdf_sha256") == drawing.get("expected_pdf_sha256")
                                            and drawing.get("pdf_sha256") is not None},
        "mock_inventory": stock,
        "checks": checks,
        "all_checks_passed": all(checks.values()),
        "checks_unverified": ([] if drawing_verified else
                              ["drawing_page_located_not_guessed: %s"
                               % (drawing.get("reason") or drawing.get("verification"))]),
        "state": "REVIEW_PENDING",
        "note": "No request draft is created in R01: draft creation belongs to R04 "
                "(M25) and this round has no write path by design.",
    })


def cmd_negative(args) -> int:
    results = []

    # N-A: unknown configuration must never widen scope
    try:
        unknown = evidence.part_evidence("359241-0228", "issue-B", "630451-0300")
    except Exception as exc:  # pragma: no cover
        unknown = {"error": repr(exc)}
    results.append({
        "negative_id": "N-A-unknown-configuration",
        "query": "630451-0300 with part 359241-0228",
        "wrong_behavior": "return candidates from another configuration",
        "observed": {"occurrence_count": unknown.get("occurrence_count"),
                     "document_version_id": unknown.get("document_version_id")},
        "passed": unknown.get("occurrence_count") == 0,
    })

    # N-B: a full BOM must not pretend a small window is complete
    full = evidence.full_bom("1515495-0100", "2003")
    from_legacy = _legacy_bom(1)
    results.append({
        "negative_id": "N-B-bom-silent-truncation",
        "query": "get_assembly_bom(1515495-0100, 2003, limit=1)",
        "wrong_behavior": "reports truncated=false while returning 1 of 45 rows",
        "observed": {"legacy": from_legacy,
                     "this_app": {k: full[k] for k in ("row_count", "returned", "complete", "truncated")}},
        "passed": from_legacy.get("truncated") is False and from_legacy.get("row_count") == 45
                  and full["complete"] is True,
    })

    # N-C: explicit issue-B must not answer from 2003
    issueb = evidence.part_evidence("495765-0000", "issue-B")
    y2003 = evidence.part_evidence("495765-0000", "2003")
    results.append({
        "negative_id": "N-C-cross-version-leak",
        "query": "same part number requested under issue-B and 2003",
        "wrong_behavior": "return the 2003 evidence id when issue-B was requested",
        "observed": {"issue_b_evidence": [e["evidence_id"] for e in issueb["evidence"]],
                     "y2003_evidence": [e["evidence_id"] for e in y2003["evidence"]]},
        "passed": bool(issueb["evidence"]) and bool(y2003["evidence"])
                  and {e["evidence_id"] for e in issueb["evidence"]}.isdisjoint(
                      {e["evidence_id"] for e in y2003["evidence"]}),
    })

    # N-D: multi-occurrence part must not silently pick one position
    multi = evidence.part_evidence("359241-0228", "issue-B", "630451-0200")
    results.append({
        "negative_id": "N-D-ambiguous-position",
        "query": "359241-0228 without a physical position",
        "wrong_behavior": "answer with one of three positions",
        "observed": {"occurrence_count": multi["occurrence_count"],
                     "positions": [o["bom_pos"] for o in multi["occurrences"]],
                     "ambiguous_positions": multi["ambiguous_positions"]},
        "passed": multi["ambiguous_positions"] is True and multi["occurrence_count"] == 3,
    })

    passed = sum(1 for r in results if r["passed"])
    return _emit({"negative_cases": results, "passed": passed, "total": len(results)})


def _legacy_bom(limit):
    """Call the frozen W6 tool without editing it; used to document the defect.

    R01-A (round 4): this path used to open W3 through a plain connection on a
    cold start, because the read-only bridge was only installed when OUR search
    ran first. Initialise the bridge here so every entry point shares it.
    """
    try:
        from . import retrieve
        retrieve.w6()  # installs the read-only index + URI-aware connect
        sys.path.insert(0, str(config.W6_ROOT))
        from w6jsonrpc import tools  # noqa: E402
        out = tools.get_assembly_bom("1515495-0100", "2003", limit)
        return {k: out.get(k) for k in ("row_count", "returned", "truncated")}
    except Exception as exc:  # pragma: no cover
        return {"error": repr(exc)}


def cmd_bracket(args) -> int:
    return _emit(evidence.bracket_case())




R02_QUERIES = {
    "assembly_disambiguation": "1349775-0101 装配里的垫圈缺损，Pos 100",
    "chinese_no_part_number": "进料机构垫圈缺损",
    "config_order_a": "359241-0228 在 630451-0200 和 630451-0999 下各用几个？",
    "config_order_b": "359241-0228 在 630451-0999 和 630451-0200 下各用几个？",
    "assembly_bom": "1349775-0101 的 BOM 清单",
    "exact_part": "495765-0000 在 630451-0200 配置里",
}


def cmd_map(args) -> int:
    """M21: the relation graph, as data."""
    return _emit({
        "configurations": {
            "issue-B": relations.configurations("issue-B"),
            "2003": relations.configurations("2003"),
        },
        "assemblies_in_0200": len(relations.assemblies_in_configuration("630451-0200", "issue-B")),
        "identifier_roles": {
            token: relations.resolve_identifier(token, "issue-B")
            for token in ("1349775-0101", "2562330-0100", "495765-0000", "359241-0228")
        },
        "note": "only one configuration exists in either version, so two-valid-config "
                "comparison is not demonstrable on this data.",
    })


def cmd_trace(args) -> int:
    """M22: one query, full readable trace."""
    query = args.query or R02_QUERIES["assembly_disambiguation"]
    result = retrieve.search(query, args.version, args.configuration, limit=args.limit)
    return _emit(result)


def order_result(version=None) -> dict:
    """R02 gate: reversing explicit configuration order must not change the verdict."""
    a = retrieve.search(R02_QUERIES["config_order_a"], version, None, limit=5)
    b = retrieve.search(R02_QUERIES["config_order_b"], version, None, limit=5)
    same_verdict = a["status"] == b["status"]
    same_reason = a.get("verdict_reason") == b.get("verdict_reason")
    same_scope = (
        sorted((a["identifiers"]["configuration_checks"][i]["configuration_id"],
                a["identifiers"]["configuration_checks"][i]["known"])
               for i in range(len(a["identifiers"]["configuration_checks"])))
        ==
        sorted((b["identifiers"]["configuration_checks"][i]["configuration_id"],
                b["identifiers"]["configuration_checks"][i]["known"])
               for i in range(len(b["identifiers"]["configuration_checks"])))
    )
    return {
        "query_a": R02_QUERIES["config_order_a"],
        "query_b": R02_QUERIES["config_order_b"],
        "verdict_a": a["status"], "verdict_b": b["status"],
        "reason_a": a.get("verdict_reason"), "reason_b": b.get("verdict_reason"),
        "requested_order_a": a["identifiers"]["configurations"],
        "requested_order_b": b["identifiers"]["configurations"],
        "checks": {
            "same_verdict": same_verdict,
            "same_reason": same_reason,
            "same_configuration_scope": same_scope,
            "order_actually_reversed": (a["identifiers"]["configurations"]
                                        != b["identifiers"]["configurations"]),
            "conflict_preserved": (a["identifiers"]["configuration_checks"]
                                   and any(not c["known"] for c in
                                           a["identifiers"]["configuration_checks"])),
        },
        "all_checks_passed": same_verdict and same_reason and same_scope,
    }


def cmd_order(args) -> int:
    return _emit(order_result(args.version))


def cmd_replay(args) -> int:
    """W3 original-text replay with version and page checks."""
    out = replay.replay_occurrence(args.part, args.version, args.configuration,
                                   pdf_page=args.page)
    if args.evidence_id:
        out["by_evidence"] = replay.replay_by_evidence(args.evidence_id, args.version)
    return _emit(out)


def cmd_r02(args) -> int:
    """All R02 gates in one run: useful as a single reproducible check."""
    order = order_result(args.version)
    out = {"order_independence": order}
    results = {}
    for key in ("assembly_disambiguation", "chinese_no_part_number", "assembly_bom", "exact_part"):
        r = retrieve.search(R02_QUERIES[key], args.version, None, limit=5)
        results[key] = {"query": R02_QUERIES[key], "status": r["status"],
                        "reason": r.get("verdict_reason"),
                        "candidates": len(r["candidates"])}
    out["queries"] = results
    rp = replay.replay_occurrence("495765-0000", "issue-B", "630451-0200")
    out["replay"] = {"status": rp["status"], "checks": rp["checks"],
                     "text_raw": rp["text_raw"],
                     "drawing_pdf_page": (rp.get("drawing") or {}).get("drawing_pdf_page")}
    out["gates"] = {
        "order_independent": order["all_checks_passed"],
        "ambiguity_blocked": results["assembly_disambiguation"]["status"] == "ambiguous_identifier",
        "ties_not_ranked": results["chinese_no_part_number"]["reason"] == "ranking_not_separated",
        "assembly_bom_complete": results["assembly_bom"]["status"] == "answer_assembly_bom",
        "exact_part_answered": results["exact_part"]["status"] == "answer",
        "replay_all_checks": rp["all_checks_passed"],
    }
    out["all_gates_passed"] = all(out["gates"].values())
    return _emit(out)


def cmd_gate(args) -> int:
    """R01-A: does the gate's verdict match what can actually be read?"""
    rows = sources.gate_report()
    inconsistent = [r for r in rows if not r["consistent"]]
    return _emit({
        "sources": rows,
        "inconsistent": [r["source_id"] for r in inconsistent],
        "all_consistent": not inconsistent,
        "policy": "deny-by-default; unregistered paths are refused",
    })


def cmd_case_flow(args) -> int:
    """R03: run one maintenance case through the graph.

    Rework 2 — refusal must happen BEFORE any read or write:
      1. principal permissions are checked from the service store,
      2. --resume requires a checkpoint that ALREADY holds the thread,
      3. a resume must point at the store that owns the case.
    Nothing is created or modified when a check fails.
    """
    from runtime import checkpoint as rckpt
    from runtime import graph as rgraph
    from partresolver import case as case_mod

    thread = args.thread or "THREAD-DEMO"
    principal_id = args.principal or "tech:demo"

    # 1) authorisation first: an unknown principal never reaches storage.
    principal = policy.resolve_principal(principal_id)
    if "case:observe" not in principal["permissions"]:
        print(json.dumps({"error": "principal %r may not observe cases" % principal_id,
                          "permission": "case:observe"}, ensure_ascii=False))
        return 5

    if args.resume and not (args.checkpoint and args.store):
        print(json.dumps({"error": "resume requires --checkpoint and --store"}))
        return 4
    store_path = case_mod.store_path(args.store)
    origin = None
    try:
        case_mod.validate_store_path(store_path)
        row = None
        mismatch = False
        if store_path.is_file() and store_path.stat().st_size:
            with closing(case_mod.open_store_readonly(store_path)) as conn:
                row = case_mod.case_by_thread(conn, thread)
                explicit_case = case_mod.get_case(conn, args.case_id) if args.case_id else None
                mismatch = args.case_id and ((row and row["case_id"] != args.case_id)
                                             or (explicit_case and explicit_case["thread_id"] != thread))
                if mismatch and not args.resume:
                    print(json.dumps({"refused": ["case_thread_mismatch"]}))
                    return 6
        if args.checkpoint:
            target = Path(args.checkpoint).resolve()
            if target == store_path or (target.exists() and store_path.exists() and target.samefile(store_path)):
                raise rckpt.NotACheckpoint("checkpoint and case store must be separate files")
            rckpt.validate_path(target)
            metadata = rckpt.thread_metadata(target, thread)
            origin = row.get("case_origin") if row else None
            if metadata is not None:
                if (not origin or mismatch or metadata.get("r03_store_path") != str(store_path)
                        or metadata.get("r03_case_origin") != origin):
                    raise rckpt.NotACheckpoint("checkpoint is not bound to this case store and thread")
            elif args.resume:
                raise rckpt.NotACheckpoint("no checkpointed state for this thread")
    except (case_mod.NotACaseStore, rckpt.NotACheckpoint, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 4

    payload = {
        "thread_id": thread,
        "principal_id": principal_id,
        "requested_text": args.text or ("supplement observation" if args.resume else "495765-0000 Pos 100"),
        "requested_configuration": args.configuration,
        "requested_version": args.version,
        "budget_left": args.budget,
    }
    if args.case_id:
        payload["case_id"] = args.case_id
    if args.checkpoint:
        payload["case_origin"] = origin or uuid.uuid4().hex

    try:
        return _run_flow(args, rgraph, rckpt, payload, thread, store_path)
    except Exception as exc:
        name = type(exc).__name__
        if name in ("NotACaseStore", "RevisionConflict"):
            print(json.dumps({"error": str(exc)[:160], "kind": name},
                             ensure_ascii=False))
            return 4
        raise


def _run_flow(args, rgraph, rckpt, payload, thread, store_path):
    if args.checkpoint:
        with rckpt.make_saver(args.checkpoint) as saver:
            app = rgraph.build_graph(saver, store_path)
            cfg = {"configurable": {"thread_id": thread},
                   "metadata": {"r03_store_path": str(store_path),
                                "r03_case_origin": payload["case_origin"]}}
            if args.resume:
                state = app.get_state(cfg).values
                if not state:
                    print(json.dumps({"error": "no checkpointed state for thread %s"
                                               % thread}, ensure_ascii=False))
                    return 4
                out = app.invoke(payload, cfg)
                return _emit({"resumed_from": {
                                  "case_id": state.get("case_id"),
                                  "status": state.get("status"),
                                  "revision": state.get("applied_revision"),
                                  "version": state.get("requested_version"),
                                  "configuration": state.get("requested_configuration")},
                              "after": {
                                  "case_id": out.get("case_id"),
                                  "status": out.get("status"),
                                  "revision": out.get("applied_revision"),
                                  "version": out.get("requested_version"),
                                  "reasons": [r.get("code") for r in out.get("reasons") or []],
                                  "check": (out.get("check") or {}).get("verdict")}})
            out = app.invoke(payload, cfg)
    else:
        out = rgraph.build_graph(None, store_path).invoke(payload)

    # A refusal raised inside the graph (identity/authority problems) is a
    # failure, not a successful run with a sad status.
    refusal = [r.get("code") for r in (out.get("reasons") or [])
               if r.get("code") in REFUSAL_CODES]
    emit_payload = {
        "case_id": out.get("case_id"),
        "status": out.get("status"),
        "applied_revision": out.get("applied_revision"),
        "version": out.get("requested_version"),
        "document_version_id": out.get("resolved_version"),
        "configuration": out.get("requested_configuration"),
        "candidates": len(out.get("candidate_refs") or []),
        "browsable_rows": out.get("browsable_rows", 0),
        "requires_position_selection": bool(out.get("requires_position_selection")),
        "check": (out.get("check") or {}).get("verdict"),
        "blocks": [b.get("code") for b in (out.get("check") or {}).get("blocks") or []],
        "reasons": [r.get("code") for r in out.get("reasons") or []],
        "tool_failed": out.get("tool_failed"),
        "budget_exhausted": out.get("budget_exhausted"),
        "trace": [t.get("step") for t in out.get("trace") or []],
    }
    if refusal:
        emit_payload["refused"] = refusal
        print(json.dumps(emit_payload, ensure_ascii=False, indent=2))
        return 6
    return _emit(emit_payload)


REFUSAL_CODES = ("case_thread_mismatch", "case_bound_to_another_thread",
                 "not_authorised")


def cmd_r03(args) -> int:
    """R03 self-check: backend availability, scenarios, and the gate contract."""
    from runtime import checkpoint as rckpt
    from runtime import graph as rgraph
    from runtime import provider as rprovider

    base = {"case_id": "C1", "thread_id": "T1", "principal_id": "tech:demo",
            "requested_text": "495765-0000 Pos 100",
            "requested_configuration": "630451-0200",
            "requested_version": "issue-B", "budget_left": 6}

    with TemporaryDirectory(prefix="r03-selfcheck-", dir=Path(__file__).resolve().parents[1]) as scratch:
        def run(name, **overrides):
            app = rgraph.build_graph(store_path=Path(scratch) / (name + ".sqlite"))
            return app.invoke(dict(base, **overrides))

        normal = run("normal")
        unknown = run("unknown", requested_configuration="888888-9999")
        stale = run("normal", incoming_revision=1)
        budget = run("budget", budget_left=1)
        unauth = run("unauthorised", principal_id="nobody:x")

    return _emit({
        "checkpoint_backends": rckpt.available(),
        "scenarios": {
            "normal": normal["status"],
            "unknown_configuration": unknown["status"],
            "out_of_order": stale["status"],
            "budget_exhausted": budget["status"],
            "unauthorised": unauth["status"],
        },
        "gates": {
            "normal_reaches_review": normal["status"] == "REVIEW_PENDING",
            "unknown_blocks": unknown["status"] in ("NEEDS_EVIDENCE", "HUMAN_REVIEW"),
            "stale_input_flagged": stale["status"] == "NEEDS_EVIDENCE",
            "budget_has_reason": budget.get("budget_exhausted") is True,
            "unknown_principal_refused": unauth["status"] == "HUMAN_REVIEW",
            "tool_whitelist_enforced": "search_candidates" in rgraph.TOOL_WHITELIST,
        },
        "provider": rprovider.suggest("495765-0000 Pos 100"),
    })


class ThreadAmbiguous(RuntimeError):
    """The store holds more than one case and --thread was not given."""

    def __init__(self, message, threads=None):
        super().__init__(message)
        self.threads = threads or []


def _resolve_thread(args):
    """The thread for this request.

    When --thread is omitted and the store already holds exactly one case, that
    case IS the context being continued. Falling back to a fixed default thread
    silently switched a supplement onto an unrelated case.
    """
    if args.thread:
        return args.thread
    from partresolver import case as case_mod
    try:
        conn = case_mod.open_store_readonly(args.store)
    except Exception:
        return "THREAD-R04"
    try:
        rows = conn.execute(
            "SELECT thread_id FROM maintenance_case WHERE thread_id IS NOT NULL"
            " ORDER BY updated_at DESC LIMIT 2").fetchall()
    except Exception:
        return "THREAD-R04"
    finally:
        conn.close()
    if len(rows) == 1:
        return rows[0]["thread_id"]
    if len(rows) > 1:
        # Several cases exist: guessing would attach this request to the wrong
        # one. Callers must say which thread they mean.
        raise ThreadAmbiguous(
            "this store holds %d cases; pass --thread to choose one" % len(rows),
            threads=[r["thread_id"] for r in rows])
    return "THREAD-R04"


def _inherited_configuration(args, thread):
    """Configuration for a supplement: whatever this case already records.

    Returning a hard-coded 0200 here let a case whose 0300 claim had been refused
    pass on the second attempt simply because the caller omitted the flag.
    """
    from partresolver import case as case_mod
    try:
        conn = case_mod.open_store_readonly(args.store)
    except Exception:
        return None
    try:
        row = case_mod.case_by_thread(conn, thread) if thread else None
        if row is None:
            return None
        return (row.get("pending_configuration")
                or row.get("bound_configuration")
                or row.get("requested_configuration"))
    except Exception:
        return None
    finally:
        conn.close()


def _inherited_version(args, thread):
    """Version for a supplement: the one this case already bound.

    Returning a hard-coded default here made a 2003 case switch to issue-B as
    soon as the technician only supplied a position.
    """
    from partresolver import case as case_mod
    try:
        conn = case_mod.open_store_readonly(args.store)
    except Exception:
        return None
    try:
        row = case_mod.case_by_thread(conn, thread) if thread else None
        if row is None:
            return None
        # A PENDING claim outranks the bound value: it is the version someone
        # is actively trying to move the case to, and ignoring it silently
        # reverted a case whose 2003 claim was awaiting verification.
        return (row.get("pending_version")
                or row.get("bound_version")
                or row.get("requested_version"))
    except Exception:
        return None
    finally:
        conn.close()


def _case_has_no_text(args, thread):
    """True when the case exists but has no observation to inherit from.

    Substituting the demo washer text in that situation drafted an unrelated
    part for a case that simply had not been described yet.
    """
    from partresolver import case as case_mod
    try:
        conn = case_mod.open_store_readonly(args.store)
    except Exception:
        return False
    try:
        row = case_mod.case_by_thread(conn, thread) if thread else None
        if row is None:
            return False
        latest = case_mod.latest_observation(conn, row["case_id"])
        return not (latest or {}).get("text_raw")
    except Exception:
        return False
    finally:
        conn.close()


def _inherited_text(args, thread):
    """Text for a supplement: reuse the case's own latest observation.

    Returning a default part number here made "just add the position" turn into
    a washer lookup against a different part, which the acceptance caught.
    """
    from partresolver import case as case_mod
    try:
        conn = case_mod.open_store_readonly(args.store)
    except Exception:
        return ""
    try:
        row = case_mod.case_by_thread(conn, thread) if thread else None
        if row is None:
            return ""
        latest = case_mod.latest_observation(conn, row["case_id"])
        return (latest or {}).get("text_raw") or ""
    except Exception:
        return ""
    finally:
        conn.close()


def cmd_request(args) -> int:
    """R04: run one case to a draft, then read it back."""
    from runtime import graph as rgraph

    # Resolve the thread ONCE and pass it to every inheritance helper.
    # Calling _resolve_thread() in the payload while the helpers still read
    # args.thread meant they looked up a thread that was None.
    try:
        thread = _resolve_thread(args)
    except ThreadAmbiguous as exc:
        # Say what to do, not a traceback: the caller must pick a thread.
        print(json.dumps({"error": str(exc), "code": "thread_ambiguous",
                          "threads": exc.threads}, ensure_ascii=False))
        return 4
    # Decide the text BEFORE building the payload. A case that exists but has no
    # observation cannot supply a description; falling back to the demo washer
    # text drafted an unrelated part, so it must be asked for explicitly.
    inherited_text = _inherited_text(args, thread) if not args.text else ""
    resolved_text = args.text or inherited_text
    if not resolved_text:
        # The no-input demo cannot supply a description for an actual request.
        has_request_input = any(value is not None for value in (
            args.thread, args.position, args.confirmed_by, args.quantity,
        ))
        if has_request_input or _case_has_no_text(args, thread):
            print(json.dumps({"error": "no case description available; pass --text or check --thread",
                              "code": "text_required", "thread": thread},
                             ensure_ascii=False))
            return 4
        resolved_text = "495765-0000 Pos 100"
    payload = {
        # Resolve the thread BEFORE reading context: inheriting from the case
        # requires knowing which thread is being continued, and a hard-coded
        # default would look up a different case (the washer example).
        "thread_id": thread,
        # --principal is who is ACTING. A confirmation recorded by the graph must
        # come from that same principal, so callers doing an engineer-side step
        # pass --principal eng:demo (the CLI no longer implies a technician).
        "principal_id": args.principal or "tech:demo",
        # Do NOT fall back to a hard-coded washer lookup. When --text is omitted
        # this is a SUPPLEMENT to an existing case, so continue that case's own
        # context instead of silently switching to an unrelated example.
        # Prefer the caller's text, then the case's own last observation, then
        # the documented default used when a NEW thread starts. Returning an
        # empty string here made a first-run lookup unparseable.
        "requested_text": resolved_text,
        "requested_text_inherited": bool(inherited_text),
        # Same rule as the version: never substitute a default for an
        # unresolved configuration. A case whose 0300 claim was refused must stay
        # refused until someone resolves it, not silently succeed against 0200.
        "requested_configuration": args.configuration or _inherited_configuration(args, thread),
        # Do NOT default the version to issue-B. When a case is being
        # supplemented the version must stay whatever that case already bound,
        # otherwise "just add the position" silently switches a 2003 case to
        # issue-B and the draft cites a different edition than the engineer saw.
        "requested_version": args.version or _inherited_version(args, thread),
        "budget_left": args.budget,
        "confirmed_by": args.confirmed_by,
        "selected_position": args.position,
        "request_quantity": args.quantity,
        "operation_id": args.operation_id,
    }
    out = rgraph.build_graph(None, args.store).invoke(payload)
    result = {
        "case_id": out.get("case_id"),
        "status": out.get("status"),
        "revision": out.get("applied_revision"),
        "check": (out.get("check") or {}).get("verdict"),
        "reasons": [r.get("code") for r in out.get("reasons") or []],
        "inventory": out.get("inventory"),
        "request": out.get("request"),
        "trace": [s.get("step") for s in out.get("trace") or []],
    }
    if out.get("request") and out["request"].get("request_id"):
        from partresolver import request as request_mod
        import sqlite3
        conn = request_mod.ensure(sqlite3.connect(args.store))
        try:
            result["readback"] = request_mod.read_back(
                conn, out["request"]["request_id"])
        finally:
            conn.close()
    return _emit(result)


def cmd_trace_request(args) -> int:
    """R04-D: a READ-ONLY trace.

    The first version called ensure(), which created three tables in whatever
    database it was pointed at. Tracing must never write.
    """
    from partresolver import case as case_mod
    from partresolver import request as request_mod
    from pathlib import Path

    p = Path(args.store)
    if not p.is_file():
        print(json.dumps({"error": "store does not exist", "store": str(p)},
                         ensure_ascii=False))
        return 4
    try:
        conn = case_mod.open_store_readonly(p)
    except Exception as exc:
        print(json.dumps({"error": "store cannot be opened read-only",
                          "detail": str(exc)[:120]}, ensure_ascii=False))
        return 4
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not (case_mod.CASE_TABLES <= tables):
            print(json.dumps({"error": "store is not a case database",
                              "store": str(p)}, ensure_ascii=False))
            return 4
        # Do NOT short-circuit when part_request is absent. A case that was
        # refused still has observations and audit events, and that is exactly
        # when a reader wants the trace. trace_chain handles the missing table.
        chain = request_mod.trace_chain(conn, args.case_id, args.request_id)
    finally:
        conn.close()
    return _emit(chain)


def _open_dispatch(args):
    """Open the store, turning storage problems into a CLI-shaped error."""
    import sqlite3
    from partresolver import case as case_mod
    from partresolver import dispatch as dispatch_mod
    try:
        conn = case_mod.open_store(args.store)
        dispatch_mod.ensure(conn)
    except (sqlite3.Error, OSError, case_mod.NotACaseStore) as exc:
        raise StoreOpenError("cannot open %s: %s" % (args.store, str(exc)[:120]))
    return conn


class StoreOpenError(RuntimeError):
    """Raised when the store behind a CLI command cannot be opened."""


def cmd_approve(args) -> int:
    try:
        return cmd_approve_impl(args)
    except StoreOpenError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 4


def cmd_approve_impl(args) -> int:
    """R05: an authorised engineer approves a draft, bound to its version."""
    from partresolver import approval as approval_mod
    conn = _open_dispatch(args)
    try:
        row = conn.execute("SELECT * FROM part_request WHERE request_id=?",
                           (args.request_id,)).fetchone()
        if row is None:
            print(json.dumps({"error": "request not found"}, ensure_ascii=False))
            return 4
        line = conn.execute("SELECT document_version_id FROM part_request_line"
                            " WHERE request_id=?", (args.request_id,)).fetchone()
        version = args.version or (line["document_version_id"] if line else None)
        try:
            out = approval_mod.approve(conn, args.request_id, row["case_id"],
                                       args.principal, version,
                                       actor_principal=args.principal)
        except approval_mod.ApprovalRefused as exc:
            print(json.dumps({"error": str(exc), "code": exc.code,
                              "detail": exc.detail}, ensure_ascii=False))
            return 4
    finally:
        conn.close()
    return _emit(out)


def cmd_submit(args) -> int:
    try:
        return cmd_submit_impl(args)
    except StoreOpenError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 4


def cmd_submit_impl(args) -> int:
    """R05: gate -> enqueue -> deliver, with the version checked twice."""
    from partresolver import dispatch as dispatch_mod
    conn = _open_dispatch(args)
    try:
        try:
            enq = dispatch_mod.enqueue(conn, args.request_id, args.version,
                                       principal_id=args.principal,
                                       operation_id=args.operation_id)
        except dispatch_mod.DispatchRefused as exc:
            return _emit({"submitted": False, "code": exc.code, "detail": exc.detail})
        existing = enq.get("event")
        if enq.get("enqueued"):
            event_id = enq["event_id"]
        elif existing and existing["status"] == dispatch_mod.PENDING:
            event_id = existing["event_id"]
        else:
            return _emit({"submitted": False, "gate": enq.get("gate"),
                          "existing": enq.get("existing")})
        delivered = dispatch_mod.deliver(conn, event_id, args.version,
                                         lose_reply=args.simulate_lost_reply)
    finally:
        conn.close()
    return _emit({"submitted": delivered.get("delivered", False),
                  "event_id": event_id, "result": delivered})


def cmd_reconcile(args) -> int:
    try:
        return cmd_reconcile_impl(args)
    except StoreOpenError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 4


def cmd_reconcile_impl(args) -> int:
    """R05: compare work orders, receipts and audit."""
    from partresolver import dispatch as dispatch_mod, policy
    if args.recover:
        try:
            policy.require(args.principal, "request:submit")
        except policy.NotAuthorised as exc:
            print(json.dumps({"code": "not_authorised", "error": str(exc)}, ensure_ascii=False))
            return 4
    conn = _open_dispatch(args)
    try:
        out = dispatch_mod.reconcile(conn)
        if args.recover:
            recovered = []
            for orphan in out["orphan_orders"]:
                ev = conn.execute("SELECT event_id FROM outbox_event"
                                  " WHERE request_id=?",
                                  (orphan["request_id"],)).fetchone()
                if ev:
                    recovered.append(dict(dispatch_mod.recover_lost_reply(conn, ev["event_id"]),
                                          event_id=ev["event_id"]))
            out = dispatch_mod.reconcile(conn)
            out["recovery_results"] = recovered
    finally:
        conn.close()
    return _emit(out)


def cmd_eval_contract(args) -> int:
    """R06: describe what the executor can evaluate."""
    from evaluation import contract as contract_mod
    return _emit(contract_mod.describe())


def cmd_eval_freeze(args) -> int:
    """R06: freeze a case set + contract before running."""
    from evaluation import contract as contract_mod
    from evaluation import freeze as freeze_mod
    suite = contract_mod.load(args.suite)
    contract = contract_mod.load(args.contract)
    ok, problems = contract_mod.validate_suite(suite, contract)
    if not ok:
        print(json.dumps({"frozen": False, "problems": problems},
                         ensure_ascii=False))
        return 4
    try:
        contract_mod.validate_contract(contract)
    except contract_mod.ContractError as exc:
        print(json.dumps({"frozen": False, "problems": [str(exc)]},
                         ensure_ascii=False))
        return 4
    try:
        record = freeze_mod.freeze_case_set(args.suite, args.contract, args.out)
    except FileExistsError:
        print(json.dumps({"frozen": False, "code": "freeze_record_already_exists"}))
        return 4
    return _emit({"frozen": True, "record": record})


def cmd_eval_run(args) -> int:
    """R06: run a FROZEN suite and report observed values."""
    from pathlib import Path
    from evaluation import contract as contract_mod
    from evaluation import runner as runner_mod
    target = Path(args.out) if args.out else None
    if target and target.exists():
        _emit({"ran": False, "code": "output_already_exists"})
        return 4
    suite = contract_mod.load(args.suite)
    contract = contract_mod.load(args.contract)
    record = contract_mod.load(args.freeze_record) if args.freeze_record else None
    out = runner_mod.run_suite(suite, contract, record,
                               require_frozen=not args.allow_unfrozen,
                               limit=args.limit, workdir=args.workdir)
    if target:
        try:
            with target.open("x", encoding="utf-8") as stream:
                json.dump(out, stream, ensure_ascii=False, indent=2)
        except FileExistsError:
            _emit({"ran": False, "code": "output_already_exists"})
            return 4
    _emit(out)
    return 0 if out["ran"] else 4


def cmd_correction(args) -> int:
    """R06: the correction lifecycle, one step per invocation."""
    from evaluation import correction as correction_mod
    from evaluation import contract as contract_mod
    from partresolver import case as case_mod
    conn = case_mod.open_store(args.store)
    correction_mod.ensure(conn)
    try:
        if args.action == "propose":
            out = correction_mod.propose(
                conn, args.target_kind, args.target_id, args.principal,
                args.classification, args.current, args.proposed, args.rationale,
                case_id=args.case_id)
        elif args.action == "review":
            record = contract_mod.load(args.regression_freeze) if args.regression_freeze else None
            out = correction_mod.review(conn, args.correction_id, args.principal,
                                        args.approve, note=args.note,
                                        case_id=args.case_id, regression_record=record)
        elif args.action == "apply":
            out = correction_mod.apply(conn, args.correction_id, args.principal,
                                       case_id=args.case_id)
        elif args.action == "reverify":
            record = contract_mod.load(args.regression_freeze) if args.regression_freeze else None
            out = correction_mod.reverify(conn, args.correction_id, args.principal,
                                          args.passed, detail=args.note,
                                          case_id=args.case_id, regression_record=record)
        else:
            out = {"open": correction_mod.open_corrections(conn),
                   "all": correction_mod.list_events(conn)}
    except correction_mod.CorrectionError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code,
                          "detail": exc.detail}, ensure_ascii=False))
        return 4
    finally:
        conn.close()
    return _emit(out)


def cmd_extract_bom_page(args) -> int:
    """PR-BOM-PAGE-01: candidate BOM lines from ONE original PDF page.

    Read-only and explicitly candidate: the payload names the version, the PDF
    byte identity and the physical page, and every row keeps the page box it was
    read from so a reviewer can walk it back to the sheet.
    """
    try:
        payload = bom_page.extract_page(
            document_version=args.version,
            page=args.page,
            pdf_path=args.pdf,
        )
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return _emit(payload)


def cmd_leader_preview(args) -> int:
    """PR-DRAWING-LEADER-02: candidate leader overlay for one bound occurrence.

    Read-only and explicitly candidate. The occurrence must already be bound by
    the BOM/evidence layer; this command only traces the reviewed position box.
    """
    # No annotation SHA parameter: the expectation is the product constant.
    # Acceptance showed a caller-supplied hash let an edited box through.
    payload = leader_preview.preview(
        occurrence_id=args.occurrence,
        position=args.position,
        version=args.version,
        pdf_path=args.pdf,
    )
    return _emit(payload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="partresolver", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="environment, assets and authorization checks")
    p.add_argument("--strict", action="store_true", help="exit 1 when any check FAILs")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("anchors", help="verify the P01/F01 evidence anchors")
    p.set_defaults(func=cmd_anchors)

    p = sub.add_parser("case", help="run the P01 read-only case")
    p.set_defaults(func=cmd_case)

    p = sub.add_parser("negative", help="run the counter-example set")
    p.set_defaults(func=cmd_negative)

    p = sub.add_parser("bracket", help="structured BLOCKED refusal for the bracket case")
    p.set_defaults(func=cmd_bracket)

    # --- R02: relations, trace, order independence, replay ----------------
    p = sub.add_parser("map", help="R02: equipment/configuration/assembly relation graph")
    p.set_defaults(func=cmd_map)

    p = sub.add_parser("trace", help="R02: one query with a readable retrieval trace")
    p.add_argument("query", nargs="?", default=None)
    p.add_argument("--version", default=None)
    p.add_argument("--configuration", default=None)
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=cmd_trace)

    p = sub.add_parser("order", help="R02: reversing configuration order keeps the verdict")
    p.add_argument("--version", default=None)
    p.set_defaults(func=cmd_order)

    p = sub.add_parser("replay", help="R02: W3 original-text replay")
    p.add_argument("part", nargs="?", default="495765-0000")
    p.add_argument("--version", default="issue-B")
    p.add_argument("--configuration", default="630451-0200")
    p.add_argument("--page", type=int, default=None)
    p.add_argument("--evidence-id", dest="evidence_id", default=None)
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("gate", help="R01-A: read gate vs actual readability")
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("case-flow", help="R03: run one maintenance case through the graph")
    p.add_argument("--store", default=None)
    p.add_argument("--thread", default=None)
    p.add_argument("--principal", default=None)
    p.add_argument("--text", default=None)
    p.add_argument("--configuration", default=None)
    p.add_argument("--version", default=None)
    p.add_argument("--budget", type=int, default=6)
    p.add_argument("--case-id", dest="case_id", default=None)
    p.add_argument("--checkpoint", default=None)
    p.add_argument("--resume", action="store_true")
    p.set_defaults(func=cmd_case_flow)

    p = sub.add_parser("r02", help="R02: retrieval and diagnostics gates")
    p.add_argument("--version", default="issue-B")
    p.set_defaults(func=cmd_r02)

    p = sub.add_parser("r03", help="R03: runtime self-check")
    p.set_defaults(func=cmd_r03)

    p = sub.add_parser("eval-contract", help="R06: check the eval contract")
    p.set_defaults(func=cmd_eval_contract)

    p = sub.add_parser("eval-freeze", help="R06: freeze a case set")
    p.add_argument("--suite", required=True)
    p.add_argument("--contract", required=True)
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_eval_freeze)

    p = sub.add_parser("eval-run", help="R06: run a frozen suite")
    p.add_argument("--suite", required=True)
    p.add_argument("--contract", required=True)
    p.add_argument("--freeze-record")
    p.add_argument("--allow-unfrozen", action="store_true")
    p.add_argument("--limit", type=int)
    p.add_argument("--workdir", help="parent directory for disposable evaluation stores")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_eval_run)

    p = sub.add_parser("correction", help="R06: correction lifecycle")
    p.add_argument("--store", required=True)
    p.add_argument("--action", required=True,
                   choices=["propose", "review", "apply", "reverify", "list"])
    p.add_argument("--target-kind", dest="target_kind", default="case_label")
    p.add_argument("--target-id", dest="target_id", default="")
    p.add_argument("--principal", default="tech:demo")
    p.add_argument("--classification", default="label_error")
    p.add_argument("--current", default=None)
    p.add_argument("--proposed", default=None)
    p.add_argument("--rationale", default=None)
    p.add_argument("--correction-id", dest="correction_id", default=None)
    p.add_argument("--approve", action="store_true")
    result = p.add_mutually_exclusive_group()
    result.add_argument("--passed", action="store_true", default=None)
    result.add_argument("--failed", dest="passed", action="store_false")
    p.add_argument("--regression-freeze", help="frozen dedicated regression record")
    p.add_argument("--note", default=None)
    p.add_argument("--case-id", dest="case_id", default=None)
    p.set_defaults(func=cmd_correction)

    p = sub.add_parser("approve", help="R05: approve a draft")
    p.add_argument("--store", required=True)
    p.add_argument("--request-id", dest="request_id", required=True)
    p.add_argument("--principal", default="eng:demo")
    p.add_argument("--version", default=None)
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("submit", help="R05: submit an approved draft")
    p.add_argument("--store", required=True)
    p.add_argument("--request-id", dest="request_id", required=True)
    p.add_argument("--principal", default="eng:demo")
    p.add_argument("--version", default=None)
    p.add_argument("--operation-id", dest="operation_id", default=None)
    p.add_argument("--simulate-lost-reply", dest="simulate_lost_reply", action="store_true")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("reconcile", help="R05: work orders vs receipts vs audit")
    p.add_argument("--store", required=True)
    p.add_argument("--recover", action="store_true")
    p.add_argument("--principal", default="eng:demo")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("request", help="R04: run a case to a draft and read it back")
    p.add_argument("--store", required=True)
    p.add_argument("--thread", default=None)
    p.add_argument("--principal", default=None)
    p.add_argument("--confirmed-by", dest="confirmed_by", default=None)
    p.add_argument("--text", default=None)
    p.add_argument("--configuration", default=None)
    p.add_argument("--version", default=None)
    p.add_argument("--position", default=None)
    p.add_argument("--quantity", type=float, default=None)
    p.add_argument("--operation-id", dest="operation_id", default=None)
    p.add_argument("--budget", type=int, default=8)
    p.set_defaults(func=cmd_request)

    p = sub.add_parser("extract-bom-page",
                       help="PR-BOM-PAGE-01: candidate BOM lines from one PDF page")
    p.add_argument("--version", default="issue-B", help="document version label or id")
    p.add_argument("--page", type=int, required=True, help="physical page number")
    p.add_argument("--pdf", default=None, help="override the mapped PDF path")
    p.set_defaults(func=cmd_extract_bom_page)

    p = sub.add_parser("leader-preview",
                       help="PR-DRAWING-LEADER-02: candidate leader overlay for one occurrence")
    p.add_argument("--occurrence", default=None, help="bound BOM occurrence id")
    p.add_argument("--position", default=None, help="BOM position (does not identify an occurrence alone)")
    p.add_argument("--version", default="issue-B")
    # The reviewed annotation and its expected SHA are owned by the product.
    # Neither is exposed here on purpose: an override would move the trust
    # anchor to the caller.
    p.add_argument("--pdf", default=None, help="override the mapped PDF path")
    # No --db: the version check, the BOM row and the page metadata must all
    # come from ONE configured database. Acceptance showed a --db override let
    # the version SHA come from one registry while the BOM evidence came from
    # another, yielding a ``matched`` answer built from two different databases.
    p.set_defaults(func=cmd_leader_preview)

    p = sub.add_parser("trace-request", help="R04: full audit chain for a case")
    p.add_argument("--store", required=True)
    p.add_argument("--case-id", dest="case_id", required=True)
    p.add_argument("--request-id", dest="request_id", default=None)
    p.set_defaults(func=cmd_trace_request)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
