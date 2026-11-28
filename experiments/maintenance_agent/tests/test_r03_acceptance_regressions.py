"""Independent regressions for the locked R03 acceptance conditions."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest


APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from partresolver import bom, case, evidence, policy, retrieve  # noqa: E402
from run import main as cli_main  # noqa: E402
from runtime import checkpoint, graph, provider  # noqa: E402


CASE_ID = "CASE-R03-REGRESSION"
THREAD_ID = "THREAD-R03-REGRESSION"
CONFIGURATION = "630451-0200"
PART_QUERY = "495765-0000 Pos 100"
BOM_QUERY = "1349775-0101 BOM list"
P01_OCCURRENCE = "OCCV:14a9a04489879fe06e0d"
P01_EVIDENCE = "EVV:062a85ca63e33785ed8c"


def _payload(**overrides):
    return {
        "case_id": CASE_ID,
        "thread_id": THREAD_ID,
        "principal_id": "tech:demo",
        "requested_text": PART_QUERY,
        "requested_configuration": CONFIGURATION,
        "requested_version": "issue-B",
        "budget_left": 6,
        **overrides,
    }


def _cli(capsys, *args):
    code = cli_main(["case-flow", *(str(arg) for arg in args)])
    out = capsys.readouterr().out
    return code, json.loads(out)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _seed_cli(capsys, store, checkpoint_path=None, version="issue-B"):
    saved = ["--checkpoint", checkpoint_path] if checkpoint_path is not None else []
    code, result = _cli(
        capsys, "--store", store, *saved, "--thread", THREAD_ID, "--case-id", CASE_ID,
        "--principal", "eng:demo", "--text", PART_QUERY,
        "--configuration", CONFIGURATION, "--version", version,
    )
    assert code == 0
    assert result["case_id"] == CASE_ID
    assert result["applied_revision"] == 1


def test_resume_rejects_other_store_even_when_case_and_thread_ids_match(tmp_path, capsys):
    original = tmp_path / "original.sqlite"
    other = tmp_path / "other.sqlite"
    saved = tmp_path / "checkpoint.sqlite"
    _seed_cli(capsys, original, saved)
    _seed_cli(capsys, other, version="2003")
    before = tuple(map(_digest, (original, other, saved)))

    code, result = _cli(
        capsys, "--store", other, "--checkpoint", saved, "--thread", THREAD_ID,
        "--resume", "--principal", "eng:demo", "--text", "supplement from another case store",
    )

    assert code != 0
    assert "resumed_from" not in result
    assert tuple(map(_digest, (original, other, saved))) == before
    code, result = _cli(
        capsys, "--store", original, "--checkpoint", saved, "--thread", THREAD_ID,
        "--resume", "--principal", "eng:demo", "--text", PART_QUERY,
    )
    assert code == 0
    assert result["after"]["case_id"] == CASE_ID
    assert result["after"]["revision"] == 2


def test_resume_rejects_independent_store_replacing_the_original_path(tmp_path, capsys):
    store = tmp_path / "case.sqlite"
    replacement = tmp_path / "replacement.sqlite"
    saved = tmp_path / "checkpoint.sqlite"
    _seed_cli(capsys, store, saved)
    _seed_cli(capsys, replacement, version="2003")
    replacement.replace(store)
    before = _digest(store), _digest(saved)

    code, result = _cli(
        capsys, "--store", store, "--checkpoint", saved, "--thread", THREAD_ID,
        "--resume", "--principal", "eng:demo", "--text", PART_QUERY,
    )

    assert code != 0
    assert "resumed_from" not in result
    assert (_digest(store), _digest(saved)) == before


def test_wrong_case_for_bound_thread_does_not_create_checkpoint(tmp_path, capsys):
    store = tmp_path / "case.sqlite"
    saved = tmp_path / "new-checkpoint.sqlite"
    _seed_cli(capsys, store)
    before = _digest(store)

    code, result = _cli(
        capsys, "--store", store, "--checkpoint", saved, "--thread", THREAD_ID,
        "--case-id", "DIFFERENT-CASE", "--principal", "eng:demo", "--text", PART_QUERY,
    )

    assert code != 0
    assert "resumed_from" not in result
    assert not saved.exists()
    assert _digest(store) == before


def test_refused_unbound_thread_preserves_existing_checkpoint(tmp_path, capsys):
    store = tmp_path / "case.sqlite"
    saved = tmp_path / "checkpoint.sqlite"
    _seed_cli(capsys, store, saved)
    before = _digest(store), _digest(saved)

    code, result = _cli(
        capsys, "--store", store, "--checkpoint", saved, "--thread", "UNBOUND-THREAD",
        "--case-id", CASE_ID, "--principal", "eng:demo", "--text", PART_QUERY,
    )

    assert code != 0
    assert "resumed_from" not in result
    assert (_digest(store), _digest(saved)) == before


def test_start_does_not_initialize_unrelated_sqlite_as_checkpoint(tmp_path, capsys):
    foreign = tmp_path / "unrelated.sqlite"
    store = tmp_path / "new-case.sqlite"
    with closing(sqlite3.connect(foreign)) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
    before = _digest(foreign)

    code, result = _cli(
        capsys, "--store", store, "--checkpoint", foreign, "--thread", THREAD_ID,
        "--principal", "eng:demo", "--text", PART_QUERY,
    )

    assert code != 0
    assert "resumed_from" not in result
    assert _digest(foreign) == before
    assert not store.exists()


def test_checkpoint_and_case_store_support_hash_in_legal_path(tmp_path, capsys):
    store = tmp_path / "case#data.sqlite"
    saved = tmp_path / "checkpoint#state.sqlite"
    _seed_cli(capsys, store, saved)

    code, result = _cli(
        capsys, "--store", store, "--checkpoint", saved, "--thread", THREAD_ID,
        "--resume", "--principal", "eng:demo", "--text", PART_QUERY,
    )

    assert code == 0
    assert result["resumed_from"]["case_id"] == CASE_ID
    assert result["after"]["case_id"] == CASE_ID
    assert result["after"]["revision"] == 2


@pytest.mark.parametrize("text", (PART_QUERY, BOM_QUERY + " Pos 100"))
def test_part_and_positioned_bom_use_the_same_evidence(tmp_path, text):
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload(requested_text=text))

    assert result["status"] == "REVIEW_PENDING"
    assert result["check"]["verdict"] == "passed"
    assert [(ref["occurrence_id"], ref["evidence_id"]) for ref in result["candidate_refs"]] == [
        (P01_OCCURRENCE, P01_EVIDENCE)
    ]
    lookups = [
        call["arguments"]["occurrence_id"]
        for call in result["tool_calls"]
        if call["tool"] == "get_evidence"
    ]
    assert lookups == [P01_OCCURRENCE]


def test_explicit_version_in_text_reaches_engineering_read(tmp_path):
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload(requested_text=PART_QUERY + " issue-B", requested_version=None))

    assert result["status"] == "REVIEW_PENDING"
    assert result["check"]["verdict"] == "passed"
    lookups = [
        (call["arguments"]["occurrence_id"], call["arguments"]["version"])
        for call in result["tool_calls"]
        if call["tool"] == "get_evidence"
    ]
    assert lookups == [(P01_OCCURRENCE, evidence.VISSUEB)]


@pytest.mark.parametrize(
    ("text", "row_count", "requires_position"),
    ((BOM_QUERY, 35, True), (BOM_QUERY + " Pos 100", 1, False)),
)
def test_bom_browse_metadata_distinguishes_list_and_position(
    tmp_path, text, row_count, requires_position,
):
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload(requested_text=text))

    assert result["browsable_rows"] == row_count
    assert result["requires_position_selection"] is requires_position


@pytest.mark.parametrize(
    ("overrides", "answerable"),
    (
        pytest.param({}, True, id="valid-control"),
        pytest.param({"document_version_id": evidence.V2003}, False, id="wrong-evv-version"),
        pytest.param({"document_id": "DOC:SYNTHETIC-OTHER"}, False, id="wrong-evv-document"),
        pytest.param({"pdf_page": None}, False, id="missing-evv-page"),
        pytest.param({"pdf_page": 5}, False, id="wrong-evv-page"),
    ),
)
def test_citation_guard_checks_raw_metadata_from_sqlite(monkeypatch, overrides, answerable):
    version = evidence.VISSUEB
    document = "DOC:SYNTHETIC"
    occurrence = "OCCV:SYNTHETIC"
    sha = "a" * 64
    raw_evidence = {"document_version_id": version, "document_id": document, "pdf_page": 4}
    raw_evidence.update(overrides)

    database = sqlite3.connect(":memory:")
    database.executescript(
        """
        CREATE TABLE source_document_version (
            document_version_id TEXT, document_id TEXT, source_sha256 TEXT
        );
        CREATE TABLE bom_occurrence_v (
            occurrence_id TEXT, document_version_id TEXT, document_id TEXT,
            part_number TEXT, description TEXT, assembly_number TEXT, bom_pos TEXT,
            quantity REAL, unit TEXT, configuration_id TEXT, pdf_page INTEGER,
            printed_page TEXT
        );
        CREATE TABLE bom_evidence_v (
            evidence_id TEXT, occurrence_id TEXT, document_version_id TEXT,
            document_id TEXT, pdf_page INTEGER, printed_page TEXT, pdf_sha256 TEXT,
            evidence_kind TEXT, text_raw TEXT
        );
        """
    )
    database.execute("INSERT INTO source_document_version VALUES (?, ?, ?)", (version, document, sha))
    database.execute(
        "INSERT INTO bom_occurrence_v VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (occurrence, version, document, "SYNTHETIC-PART", "synthetic washer",
         "SYNTHETIC-ASSEMBLY", "010", 1, "ea", CONFIGURATION, 4, "4"),
    )
    database.execute(
        "INSERT INTO bom_evidence_v VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("EVV:SYNTHETIC", occurrence, raw_evidence["document_version_id"],
         raw_evidence["document_id"], raw_evidence["pdf_page"], "4", sha,
         "bom_row", "synthetic row"),
    )
    monkeypatch.setattr(bom, "_connect", lambda: database)

    record = bom.record_by_occurrence(occurrence, version)
    assert record is not None
    result = retrieve.evidence_verdict([record], sha, "search", expected_version=version)

    assert result["answerable"] is answerable
    if not answerable:
        assert result["status"].startswith("evidence_")


@pytest.mark.parametrize("text", (PART_QUERY, BOM_QUERY))
@pytest.mark.parametrize(
    ("field", "replacement", "guard"),
    (
        ("document_version_id", None, "evidence_missing"),
        ("document_id", None, "evidence_missing"),
        ("occurrence_id", None, "evidence_missing"),
        ("evidence_id", None, "evidence_missing"),
        ("pdf_page", None, "evidence_missing"),
        ("pdf_sha256", None, "evidence_unbound"),
        ("document_version_id", evidence.V2003, "evidence_version_conflict"),
        ("pdf_sha256", "0" * 64, "evidence_sha_conflict"),
    ),
)
def test_r02_evidence_failure_survives_both_live_routes(
    tmp_path, monkeypatch, text, field, replacement, guard,
):
    if text == BOM_QUERY:
        original = evidence.full_bom

        def inject_bom(*args, **kwargs):
            payload = original(*args, **kwargs)
            rows = payload["lines"]
            return dict(payload, lines=[dict(rows[0], **{field: replacement}), *rows[1:]])

        monkeypatch.setattr(evidence, "full_bom", inject_bom)
    else:
        original = bom.record_by_occurrence

        def inject_lookup(*args, **kwargs):
            return dict(original(*args, **kwargs), **{field: replacement})

        monkeypatch.setattr(bom, "record_by_occurrence", inject_lookup)

    retrieved = retrieve.search(text, "issue-B", CONFIGURATION)
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload(requested_text=text))
    assert retrieved["status"] == guard
    assert result["retrieval_status"] == guard
    assert result["status"] == "NEEDS_EVIDENCE"
    assert result["reasons"][0]["code"] == retrieved["verdict_reason"]
    assert result.get("check") is None
    assert not result.get("candidate_refs")


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("document_version_id", None),
        ("document_id", "DOC:OTHER"),
        ("occurrence_id", "OCCV:OTHER"),
        ("evidence_id", "EVV:OTHER"),
    ),
)
def test_reread_must_bind_to_the_retrieved_source(
    tmp_path, monkeypatch, field, replacement,
):
    original = graph.TOOLS["get_evidence"]

    def corrupt_evidence(**kwargs):
        return dict(original(**kwargs), **{field: replacement})

    monkeypatch.setitem(graph.TOOLS, "get_evidence", corrupt_evidence)
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload())

    assert result["status"] == "NEEDS_EVIDENCE"
    assert (result.get("check") or {}).get("verdict") != "passed"
    assert result["reasons"]


def test_bom_missing_one_reread_requires_evidence(tmp_path, monkeypatch):
    original = graph.TOOLS["get_evidence"]

    def omit_washer(**kwargs):
        if kwargs["occurrence_id"] == P01_OCCURRENCE:
            return {"found": False, "occurrence_id": P01_OCCURRENCE}
        return original(**kwargs)

    monkeypatch.setitem(graph.TOOLS, "get_evidence", omit_washer)
    app = graph.build_graph(store_path=str(tmp_path / "case.sqlite"))
    result = app.invoke(_payload(requested_text=BOM_QUERY))

    assert result["status"] == "NEEDS_EVIDENCE"
    assert (result.get("check") or {}).get("verdict") != "passed"
    assert any(
        call["tool"] == "get_evidence" and call["arguments"]["occurrence_id"] == P01_OCCURRENCE
        for call in result["tool_calls"]
    )


def test_durable_thread_isolates_tool_faults_and_both_budget_stops(tmp_path, monkeypatch):
    store = tmp_path / "case.sqlite"
    cfg = {"configurable": {"thread_id": THREAD_ID}}

    def outage(**kwargs):
        raise RuntimeError("synthetic evidence service outage")

    with checkpoint.make_saver(tmp_path / "checkpoint.sqlite") as saver:
        app = graph.build_graph(saver, str(store))
        first = app.invoke(_payload(), cfg)
        with monkeypatch.context() as patcher:
            patcher.setitem(graph.TOOLS, "search_candidates", outage)
            search_bad = app.invoke(_payload(), cfg)
        gather_budget = app.invoke(_payload(budget_left=1), cfg)
        with monkeypatch.context() as patcher:
            patcher.setitem(graph.TOOLS, "get_evidence", outage)
            evidence_bad = app.invoke(_payload(), cfg)
        check_budget = app.invoke(_payload(budget_left=3), cfg)
        retried = app.invoke(_payload(), cfg)

    assert first["status"] == retried["status"] == "REVIEW_PENDING"
    assert search_bad["status"] == evidence_bad["status"] == "NEEDS_EVIDENCE"
    assert gather_budget["status"] == check_budget["status"] == "HUMAN_REVIEW"
    assert gather_budget["reasons"][0]["at"] == "gather"
    assert check_budget["reasons"][0]["at"] == "check"
    assert not gather_budget.get("tool_failed")
    for blocked in (search_bad, gather_budget, evidence_bad, check_budget):
        assert not blocked.get("candidate_refs")
        assert blocked.get("check") is None
    with closing(case.open_store_readonly(store)) as conn:
        observations = case.observations(conn, CASE_ID)
    assert [row["revision"] for row in observations] == [1, 2, 3, 4, 5, 6]
    assert observations[0]["check"]["verdict"] == observations[5]["check"]["verdict"] == "passed"
    assert all(row["check"] is None for row in observations[1:5])
    assert [call["tool"] for call in observations[1]["tool_calls"]] == ["search_candidates"]
    assert observations[2]["tool_calls"] == []
    evidence_trace = observations[3]["tool_calls"]
    assert evidence_trace[0]["tool"] == "search_candidates"
    assert [call["tool"] for call in evidence_trace if not call["ok"]] == ["get_evidence"]
    assert sum(call["tool"] == "search_candidates" for call in evidence_trace) == 1
    assert sum(call["tool"] == "get_evidence" for call in evidence_trace) == 1
    assert [call["tool"] for call in observations[4]["tool_calls"]] == ["search_candidates"]
    assert [call["tool"] for call in observations[5]["tool_calls"]] == [
        call["tool"] for call in observations[0]["tool_calls"]
    ]
    assert all(call["ok"] for call in observations[5]["tool_calls"])


def test_stale_observation_does_not_carry_into_a_durable_retry(tmp_path):
    store = tmp_path / "case.sqlite"
    cfg = {"configurable": {"thread_id": THREAD_ID}}
    with checkpoint.make_saver(tmp_path / "checkpoint.sqlite") as saver:
        app = graph.build_graph(saver, str(store))
        first = app.invoke(_payload(), cfg)
        stale = app.invoke(_payload(incoming_revision=1, requested_text="late observation"), cfg)
        retried = app.invoke(_payload(requested_text=PART_QUERY + " issue-B"), cfg)

    assert first["status"] == "REVIEW_PENDING"
    assert first["applied_revision"] == 1
    assert stale["status"] == "NEEDS_EVIDENCE"
    assert stale["applied_revision"] == 1
    assert any(reason["code"] == "observation_out_of_order" for reason in stale["reasons"])
    assert stale.get("check") is None
    assert not stale.get("candidate_refs")
    assert not stale.get("tool_calls")
    assert retried["status"] == "REVIEW_PENDING"
    assert retried["applied_revision"] == 2
    assert retried["check"]["verdict"] == "passed"
    with closing(case.open_store_readonly(store)) as conn:
        observations = case.observations(conn, CASE_ID)
    assert [(row["revision"], row["text_raw"]) for row in observations] == [
        (1, PART_QUERY), (2, PART_QUERY + " issue-B"),
    ]
    assert observations[0]["check"]["verdict"] == "passed"


def test_check_time_version_basis_failure_is_recorded(tmp_path, monkeypatch):
    original_search = graph.TOOLS["search_candidates"]
    original_hash = evidence.version_sha
    search_completed = False

    def mark_search(**kwargs):
        nonlocal search_completed
        payload = original_search(**kwargs)
        search_completed = True
        return payload

    def fail_after_search(*args, **kwargs):
        if search_completed:
            raise RuntimeError("synthetic check-time version basis outage")
        return original_hash(*args, **kwargs)

    monkeypatch.setitem(graph.TOOLS, "search_candidates", mark_search)
    monkeypatch.setattr(evidence, "version_sha", fail_after_search)
    store = tmp_path / "case.sqlite"
    result = graph.build_graph(store_path=str(store)).invoke(_payload())

    assert result["status"] == "NEEDS_EVIDENCE"
    assert not result.get("candidate_refs")
    assert (result.get("check") or {}).get("verdict") != "passed"
    with closing(case.open_store_readonly(store)) as conn:
        revision = case.latest_observation(conn, CASE_ID)
    assert any(
        not call["ok"] and "version basis outage" in (call.get("error") or "")
        for call in revision["tool_calls"]
    )


@pytest.mark.parametrize(("field", "value"), (("note", 42), ("confidence", True), ("confidence", None)))
def test_invalid_scripted_value_does_not_run_tools_bind_or_read_approval(
    tmp_path, monkeypatch, field, value,
):
    original = provider.scripted
    store = tmp_path / "case.sqlite"
    actions = []

    def forbid_action(*args, **kwargs):
        actions.append((args, kwargs))
        raise AssertionError("an invalid suggestion reached an action")

    monkeypatch.setattr(provider, "scripted", lambda text: dict(original(text), **{field: value}))
    monkeypatch.setattr(case, "set_binding", forbid_action)
    monkeypatch.setattr(policy, "approval_state", forbid_action)
    monkeypatch.setitem(graph.TOOLS, "search_candidates", forbid_action)
    result = graph.build_graph(store_path=str(store)).invoke(_payload(principal_id="eng:demo"))

    assert result["status"] == "NEEDS_EVIDENCE"
    assert result["reasons"][0]["code"] == "provider_schema_invalid"
    assert actions == []
    if store.exists():
        with closing(case.open_store_readonly(store)) as conn:
            assert case.get_case(conn, CASE_ID) is None


def test_initial_technician_claim_does_not_create_a_trusted_binding(tmp_path):
    store = tmp_path / "case.sqlite"
    app = graph.build_graph(store_path=str(store))
    result = app.invoke(_payload(approval={"approved": True, "source": "request"}))

    with closing(case.open_store_readonly(store)) as conn:
        row = case.get_case(conn, CASE_ID)
        observation = case.latest_observation(conn, CASE_ID)
    assert observation["reporter_principal"] == "tech:demo"
    assert row["pending_configuration"] == CONFIGURATION
    assert row["bound_configuration"] is None
    assert row["bound_version"] is None
    assert result["approval"]["approved"] is False
    assert result["approval"]["source"] != "request"


@pytest.mark.parametrize("principal_id", ("eng:demo", "tech:demo"))
def test_unknown_requested_version_does_not_change_trusted_binding(tmp_path, principal_id):
    store = tmp_path / "case.sqlite"
    app = graph.build_graph(store_path=store)
    assert app.invoke(_payload(principal_id="eng:demo"))["status"] == "REVIEW_PENDING"

    result = app.invoke(_payload(principal_id=principal_id, requested_version="unknown-edition"))

    assert result["status"] == "NEEDS_EVIDENCE"
    assert result["reasons"][0]["code"] == "unknown_document_version"
    assert result["tool_calls"] == []
    assert result["candidate_refs"] == []
    with closing(case.open_store_readonly(store)) as conn:
        assert case.get_case(conn, CASE_ID)["bound_version"] == "issue-B"
        assert case.latest_observation(conn, CASE_ID)["status"] == "NEEDS_EVIDENCE"
