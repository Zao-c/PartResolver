"""TASK-05: one query normalisation, model-free confirmation, full row identity.

Three coupled domain defects are pinned here, one test group each:

* ARC-01 -- the workbench pre-check and the graph execution used to parse the
  query text themselves, so an explicit "装配 X 位号 Y" was answered before the
  draft and refused during it.
* ARC-02 -- the confirmation pre-check reused the browsing entry point, which
  calls model_routing.plan(). Confirmation runs while the store lock is held, so
  a remote model could sit on the write path.
* PRD-01 -- the candidate list deduped on "position" alone, so the same position
  in two assemblies (two physical rows) collapsed into one and one row could
  never be drafted.

Every test builds its own synthetic catalogue, so this file runs in the public
tier (no licensed corpus required).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]

from partresolver import config, evidence, retrieve, sources  # noqa: E402
from runtime import model_routing  # noqa: E402
from workbench import adapters  # noqa: E402

CONFIGURATION = "630451-0200"
SLOT_ASSEMBLY = "7700033-0100"
SERVICE_LABEL = "359241-0228"
WASHER = "495765-0000"

_SCHEMA = """
CREATE TABLE source_document_version (
    document_version_id TEXT, document_id TEXT, issue TEXT, lifecycle_state TEXT,
    source_sha256 TEXT, page_count INTEGER);
CREATE TABLE bom_occurrence_v (
    document_version_id TEXT, document_id TEXT, occurrence_id TEXT,
    part_number TEXT, description TEXT, assembly_number TEXT, bom_pos TEXT,
    quantity REAL, unit TEXT, pdf_page INTEGER, printed_page TEXT,
    configuration_id TEXT, drawing_reference TEXT, page_reference_raw TEXT,
    row_ordinal INTEGER);
CREATE TABLE bom_evidence_v (
    document_version_id TEXT, document_id TEXT, occurrence_id TEXT,
    evidence_id TEXT, pdf_page INTEGER, printed_page TEXT, evidence_kind TEXT,
    pdf_sha256 TEXT, text_raw TEXT);
CREATE TABLE bom_page_v (
    document_version_id TEXT, document_id TEXT, pdf_page INTEGER,
    printed_page TEXT, assembly_number TEXT, drawing_reference TEXT,
    rows_parsed INTEGER);
"""


@contextmanager
def _catalogue(folder, rows):
    """A synthetic BOM projection; retrieval and every guard stay live."""
    with TemporaryDirectory(prefix="t05-bom-", dir=folder) as directory:
        path = Path(directory).resolve() / "versions.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(_SCHEMA)
            for issue, lifecycle in (("2003", "superseded"), ("issue-B", "active")):
                version = evidence.resolve_version(issue)
                document = "T05-SYNTHETIC-CATALOGUE"
                sha = hashlib.sha256(("%s:%s" % (document, issue)).encode()).hexdigest()
                db.execute("INSERT INTO source_document_version VALUES (?,?,?,?,?,?)",
                           (version, document, issue, lifecycle, sha, 1))
                db.execute("INSERT INTO bom_page_v VALUES (?,?,?,?,?,?,?)",
                           (version, document, 1, "1", rows[0][0], None, len(rows)))
                for ordinal, (assembly, position, part, description) in enumerate(rows, 1):
                    occurrence = "OCCV:T05-%s-%d" % (issue, ordinal)
                    db.execute(
                        "INSERT INTO bom_occurrence_v VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (version, document, occurrence, part, description, assembly,
                         position, 1, "件", 1, "1", CONFIGURATION, None, None, ordinal))
                    db.execute(
                        "INSERT INTO bom_evidence_v VALUES (?,?,?,?,?,?,?,?,?)",
                        (version, document, occurrence,
                         "EVV:T05-%s-%d" % (issue, ordinal), 1, "1", "bom_row", sha,
                         "Synthetic row %s %s %s" % (assembly, position, part)))
            db.commit()

        registry = sources.ActiveRegistry.get()
        source = {"source_id": "T05-SYNTHETIC-PROJECTION", "path": str(path),
                  "permissions": {"read_local": "authorized"}, "synthetic": True}
        with (patch.object(config, "W3_VERSIONS_DB", path),
              patch.object(sources.ActiveRegistry, "_override",
                           {**registry, "entries": [*registry["entries"], source]}),
              patch.dict(retrieve.w6()._CACHE, clear=True)):
            yield path


#: One assembly whose position 100 is the washer, plus a label at three positions.
_SINGLE_ASSEMBLY = [
    (SLOT_ASSEMBLY, "100", WASHER, "WASHER"),
    (SLOT_ASSEMBLY, "A022.1", SERVICE_LABEL, "SERVICE LABEL"),
    (SLOT_ASSEMBLY, "A023.1", SERVICE_LABEL, "SERVICE LABEL"),
]

#: TWO assemblies that both use position A022.1 for the same part -- the exact
#: shape PRD-01 is about: two physical rows, one position string.
_TWO_ASSEMBLIES = [
    ("2562330-0100", "A022.1", SERVICE_LABEL, "SERVICE LABEL"),
    ("2599900-0100", "A022.1", SERVICE_LABEL, "SERVICE LABEL"),
    ("2562330-0100", "A023.1", SERVICE_LABEL, "SERVICE LABEL"),
    ("2599900-0100", "A023.1", SERVICE_LABEL, "SERVICE LABEL"),
]


# ---------------------------------------------------------------- ARC-01
def test_normalize_structured_query_is_pure_and_role_aware():
    """The shared normaliser is a pure function: no DB, no model, no writes."""
    slot = retrieve.normalize_structured_query("装配 %s 位号 100" % SLOT_ASSEMBLY)
    assert slot["assembly"] == SLOT_ASSEMBLY
    assert slot["position"] == "100"
    assert slot["structured"] is True
    # A slot inside ONE assembly has exactly one answer, so the text enumerates
    # that assembly and filters to the position.
    assert "BOM" in slot["query_text"].upper()
    assert SLOT_ASSEMBLY in slot["query_text"]

    part = retrieve.normalize_structured_query("料号 %s 位号 100" % WASHER)
    assert part["part_no"] == WASHER
    assert part["position"] == "100"
    assert part["assembly"] is None

    # A BARE "<token> 位号 <pos>" names a PART and its position, not an assembly
    # slot. Reading the role without the catalogue would rewrite a part into an
    # assembly and enumerate nothing, so it is deliberately left unstructured.
    bare = retrieve.normalize_structured_query("%s 位号 A023.1" % SERVICE_LABEL)
    assert bare["assembly"] is None and bare["structured"] is False
    assert bare["query_text"] == "%s 位号 A023.1" % SERVICE_LABEL

    plain = retrieve.normalize_structured_query("查 %s" % SERVICE_LABEL)
    assert plain["structured"] is False
    assert plain["query_text"] == "查 %s" % SERVICE_LABEL


def test_precheck_and_execution_agree_on_a_unique_slot(tmp_path):
    """AC-1: the pre-check and the real draft reach the SAME conclusion."""
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        slot_text = "装配 %s 位号 100" % SLOT_ASSEMBLY
        precheck = adapters._search_deterministic(slot_text, CONFIGURATION)
        executed = retrieve.search(
            retrieve.normalize_structured_query(slot_text,
                                                configuration=CONFIGURATION)["query_text"],
            None, CONFIGURATION)

        # The two paths agree on the verdict ...
        assert precheck["status"] == executed["status"] == "answer_assembly_bom"
        assert precheck["decision"] == executed["decision"] == "answer"
        # ... and on the row that verdict is about.
        assert [c["occurrence_id"] for c in precheck["candidates"]] == \
               [c["occurrence_id"] for c in executed["candidates"]]
        assert precheck["candidates"][0]["bom_position"] == "100"
        assert precheck["candidates"][0]["part_number"] == WASHER

        # The part-number formulation of the same row must ALSO be answerable, so
        # the pair of controls cannot drift apart.
        part_text = "料号 %s 位号 100" % WASHER
        part_pre = adapters._search_deterministic(part_text, CONFIGURATION)
        part_exe = retrieve.search(
            retrieve.normalize_structured_query(part_text,
                                                configuration=CONFIGURATION)["query_text"],
            None, CONFIGURATION)
        assert part_pre["status"] == part_exe["status"] == "answer"
        assert part_pre["candidates"][0]["occurrence_id"] == \
               part_exe["candidates"][0]["occurrence_id"]
        assert part_pre["candidates"][0]["occurrence_id"] == \
               precheck["candidates"][0]["occurrence_id"]


def test_slot_query_reaches_an_answer_instead_of_a_bom_cue_clarification(tmp_path):
    """ARC-01 regression: raw execution used to demand a BOM cue for a slot query."""
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        raw = retrieve.search("装配 %s 位号 100" % SLOT_ASSEMBLY, None, CONFIGURATION)
        # The un-normalised text is genuinely ambiguous to retrieval (this is the
        # behaviour that used to leak into the draft), ...
        assert raw["verdict_reason"] == "assembly_without_bom_intent"
        # ... but the shared normaliser is what both callers now feed it.
        structured = retrieve.normalize_structured_query(
            "装配 %s 位号 100" % SLOT_ASSEMBLY, configuration=CONFIGURATION)
        normalized = retrieve.search(structured["query_text"], None, CONFIGURATION)
        assert normalized["status"] == "answer_assembly_bom"
        assert normalized["decision"] == "answer"


# ---------------------------------------------------------------- ARC-02
def _forbid_model(monkeypatch):
    """Make any model transport an immediate, unambiguous failure."""
    calls = []

    def explode(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("model_routing.plan() called on the confirmation path")

    monkeypatch.setattr(model_routing, "plan", explode)
    return calls


@pytest.mark.parametrize("scenario", [
    "exact_slot",       # explicit "装配 X 位号 Y"
    "part_no",          # "料号 P 位号 Y"
    "browse_then_slot",  # plain part lookup, then the selected position
    "ambiguous_part",   # a part at several positions (still a pre-check)
])
def test_confirmation_prechecks_never_call_the_model(tmp_path, monkeypatch, scenario):
    """AC-2: every confirmation pre-check performs ZERO model calls."""
    calls = _forbid_model(monkeypatch)
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        if scenario == "exact_slot":
            adapters._search_deterministic("装配 %s 位号 100" % SLOT_ASSEMBLY,
                                           CONFIGURATION)
        elif scenario == "part_no":
            adapters._search_deterministic("料号 %s 位号 100" % WASHER, CONFIGURATION)
        elif scenario == "browse_then_slot":
            adapters._search_deterministic("查 %s" % SERVICE_LABEL, CONFIGURATION)
            adapters._search_deterministic(
                "%s 位号 A022.1" % SERVICE_LABEL, CONFIGURATION, position="A022.1")
        else:
            adapters._search_deterministic("查 %s" % SERVICE_LABEL, CONFIGURATION)

        # The prediction helper is what run_request() uses to decide whether the
        # submitted row is the row retrieval will confirm. It must be model-free.
        verdict, value = adapters._predict_confirmed_occurrence(
            "装配 %s 位号 100" % SLOT_ASSEMBLY, None, CONFIGURATION, "100", "tech:demo")
    assert calls == []
    assert verdict == "ok" and value


def test_confirmation_and_draft_are_consistent_for_the_slot(tmp_path):
    """The pre-check's predicted occurrence is the occurrence the draft confirms."""
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        verdict, value = adapters._predict_confirmed_occurrence(
            "装配 %s 位号 100" % SLOT_ASSEMBLY, None, CONFIGURATION, "100", "tech:demo")
        assert verdict == "ok"
        candidates = adapters._search_deterministic(
            "装配 %s 位号 100" % SLOT_ASSEMBLY, CONFIGURATION)["candidates"]
        assert [c["occurrence_id"] for c in candidates] == [value]


def test_browse_entry_point_may_still_ask_the_model_but_is_not_a_precheck(tmp_path,
                                                                        monkeypatch):
    """Decoupling is explicit: browsing consults the model, confirmation does not."""
    calls = _forbid_model(monkeypatch)
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        with pytest.raises(AssertionError):
            adapters.search_candidates("查 %s" % SERVICE_LABEL, CONFIGURATION,
                                       None, "tech:demo")
        assert calls, "browse path is expected to consult the routing model"
        # ... and the deterministic entry point stays clean in the same process.
        calls.clear()
        adapters._search_deterministic("查 %s" % SERVICE_LABEL, CONFIGURATION)
        assert calls == []


# ---------------------------------------------------------------- PRD-01
def test_dual_assembly_same_position_keeps_every_row(tmp_path):
    """AC-3: two assemblies sharing A022.1 stay TWO options, not one."""
    with _catalogue(tmp_path, _TWO_ASSEMBLIES):
        result = adapters._search_deterministic("查 %s" % SERVICE_LABEL, CONFIGURATION)
        assert result["status"] == "clarify"
        assert result["verdict_reason"] == "part_exists_at_multiple_positions"

        options = result["position_options"]
        # Four complete position combinations -- the defect returned two, having
        # merged each pair that shared a position string.
        assert len(options) == 4

        combos = {(o["assembly_number"], o["bom_position"]) for o in options}
        assert combos == {
            ("2562330-0100", "A022.1"), ("2599900-0100", "A022.1"),
            ("2562330-0100", "A023.1"), ("2599900-0100", "A023.1"),
        }
        # Both same-position rows survive, each with its own identity.
        a022 = [o for o in options if o["bom_position"] == "A022.1"]
        assert len(a022) == 2
        assert {o["assembly_number"] for o in a022} == {"2562330-0100", "2599900-0100"}
        assert len({o["occurrence_id"] for o in a022}) == 2
        # Each option names its part and a citable occurrence.
        for option in options:
            assert option["part_number"] == SERVICE_LABEL
            assert option["occurrence_id"].startswith("OCCV:")
            assert option["assembly_number"] and option["bom_position"]


def test_position_options_never_merge_across_assemblies():
    """The dedupe key is the full row identity, not the position."""
    payload = {
        "positions": [("ASSY-A", "A022.1"), ("ASSY-B", "A022.1")],
        "constraints": {},
    }
    options = adapters._position_options(payload)
    assert [(o["assembly_number"], o["bom_position"]) for o in options] == [
        ("ASSY-A", "A022.1"), ("ASSY-B", "A022.1")]


def test_position_options_still_refuse_a_supplied_position_claim():
    """A supplied position claim is NOT re-expanded into options (unchanged guard)."""
    payload = {
        "positions": [("ASSY-A", "A022.1"), ("ASSY-B", "A022.1")],
        "constraints": {"position_claim": "A022.1"},
    }
    assert adapters._position_options(payload) == []


def test_row_identity_is_the_composite_not_the_position():
    """retrieve.row_identity: the shared notion of "which row is this"."""
    first = {"assembly_number": "ASSY-A", "bom_position": "A022.1",
             "part_number": SERVICE_LABEL, "occurrence_id": "OCCV:1"}
    same = dict(first)
    other_assembly = dict(first, assembly_number="ASSY-B", occurrence_id="OCCV:2")
    other_occurrence = dict(first, occurrence_id="OCCV:3")

    assert retrieve.row_identity(first) == retrieve.row_identity(same)
    assert retrieve.row_identity(first) != retrieve.row_identity(other_assembly)
    assert retrieve.row_identity(first) != retrieve.row_identity(other_occurrence)
    # bom_pos is accepted as the row's position field too.
    assert retrieve.row_identity({"bom_pos": "A022.1", "assembly_number": "ASSY-A",
                                 "part_number": SERVICE_LABEL,
                                 "occurrence_id": "OCCV:1"}) == \
           retrieve.row_identity(first)


def test_ambiguous_position_alone_still_writes_nothing(tmp_path, monkeypatch):
    """AC-3: naming only A022.1 (or contradictory evidence) must stay zero-write."""
    calls = _forbid_model(monkeypatch)
    store = tmp_path / "business.sqlite"

    with _catalogue(tmp_path, _TWO_ASSEMBLIES):
        # Supplying ONLY "A022.1" is ambiguous across two assemblies: the
        # pre-check cannot prove which row would be confirmed, so it must refuse
        # rather than predict. Retrieval refuses first (the position claim still
        # matches two rows, so it returns no candidate at all), which surfaces as
        # "no_candidates" -- a refusal either way, never a guess.
        verdict, reason = adapters._predict_confirmed_occurrence(
            "%s 位号 A022.1" % SERVICE_LABEL, None, CONFIGURATION, "A022.1", "tech:demo")
        assert verdict == "unpredictable"
        assert reason in ("no_candidates", "retrieval_refused")

        # Retrieval itself refuses the ambiguous claim: a position alone is not a
        # row, so neither a candidate nor an option is offered for it.
        ambiguous = adapters._search_deterministic(
            "%s 位号 A022.1" % SERVICE_LABEL, CONFIGURATION, position="A022.1")
        assert ambiguous["status"] == "clarify"
        assert ambiguous["candidates"] == []
        assert ambiguous["position_options"] == []

        # A confirmation that names no bound evidence is refused before any write.
        with pytest.raises(adapters.WorkbenchRefused) as refused:
            adapters.run_request(store, text="%s 位号 A022.1" % SERVICE_LABEL,
                                 thread="T05-AMBIGUOUS", principal_id="tech:demo",
                                 confirmed_by="eng:demo", configuration=CONFIGURATION,
                                 position="A022.1")
        assert refused.value.code in ("confirmation_requires_bound_evidence",
                                      "citation_row_unresolved",
                                      "citation_row_mismatch")
    assert calls == []
    # Zero writes: the business store was never created by a refused request.
    assert not store.is_file() or _request_rows(store) == 0


def _request_rows(store):
    """How many draft requests the business store holds (0 when absent)."""
    if not store.is_file():
        return 0
    with closing(sqlite3.connect(str(store))) as db:
        present = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='part_request'").fetchone()
        if not present:
            return 0
        return db.execute("SELECT COUNT(*) FROM part_request").fetchone()[0]



def test_checkpointed_draft_does_not_leak_into_later_turns(tmp_path):
    from partresolver import case, request
    from runtime import checkpoint, graph

    store = tmp_path / "business.sqlite"
    thread = "T05-CHECKPOINT"
    config = {"configurable": {"thread_id": thread}}
    payload = {
        "thread_id": thread, "principal_id": "eng:demo",
        "requested_text": "料号 %s 位号 100" % WASHER,
        "requested_configuration": CONFIGURATION, "requested_version": "issue-B",
        "budget_left": 8, "selected_position": "100",
    }
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        with checkpoint.make_saver(tmp_path / "checkpoint.sqlite") as saver:
            app = graph.build_graph(saver, store)
            first = app.invoke(dict(payload, confirmed_by="eng:demo", request_quantity=1,
                                    operation_id="first-order", request_unit="pcs"), config)
            assert first["status"] == "REQUEST_DRAFTED", first.get("reasons")
            first_id = first["request"]["request_id"]

        # Reopen both graph and checkpoint to exercise real persisted state.
        with checkpoint.make_saver(tmp_path / "checkpoint.sqlite") as saver:
            app = graph.build_graph(saver, store)
            browse = app.invoke(dict(payload, principal_id="tech:demo"), config)
            assert browse.get("request") is None
            assert browse.get("inventory") is None
            assert _request_rows(store) == 1

            second = app.invoke(dict(payload, confirmed_by="eng:demo", request_quantity=1,
                                     supersedes_request_id=first_id), config)
            assert second["status"] == "REQUEST_DRAFTED", second.get("reasons")
            second_id = second["request"]["request_id"]
            assert second_id != first_id

    with closing(case.open_store(store)) as conn:
        previous = request.read_back(conn, first_id)
        current = request.read_back(conn, second_id)
        assert previous["lines"][0]["unit"] == "pcs"
        assert current["lines"][0]["unit"] == "件"
        assert current["request"]["operation_id"] is None
        assert current["request"]["supersedes_request_id"] == first_id
        assert _request_rows(store) == 2


@pytest.mark.parametrize("changed_field, changed_value, refusal", [
    ("occurrence_id", "OCCV:other", "server_citation_diverged"),
    ("evidence_id", "EVV:other", "server_citation_diverged"),
    ("document_version_id", "DV:other", "server_version_diverged"),
    (None, None, None),
])
def test_submitted_citation_is_bound_before_any_draft_commit(tmp_path, changed_field, changed_value, refusal):
    from partresolver import bom, case, request
    from runtime import graph

    store = tmp_path / "business.sqlite"
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        occurrence = "OCCV:T05-issue-B-1"
        row = bom.record_by_occurrence(occurrence, "issue-B")
        submitted = {key: row[key] for key in ("occurrence_id", "evidence_id", "document_version_id")}
        if changed_field:
            submitted[changed_field] = changed_value
        result = graph.build_graph(None, store).invoke({
            "thread_id": "T05-ATOMIC", "principal_id": "eng:demo",
            "requested_text": "料号 %s 位号 100" % WASHER,
            "requested_configuration": CONFIGURATION, "requested_version": "issue-B",
            "budget_left": 8, "selected_position": "100",
            "confirmed_by": "eng:demo", "request_quantity": 1,
            "occurrence_id": occurrence, "expected_citation": submitted,
            "operation_id": "atomic-test",
        })
        with closing(case.open_store(store)) as db:
            if refusal:
                assert result["status"] == "NEEDS_EVIDENCE", result.get("reasons")
                assert result["reasons"][0]["code"] == refusal
                assert result.get("request") is None
                for table in ("part_request", "part_request_line", "inventory_reservation"):
                    assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM audit_event WHERE event_kind='request_drafted'").fetchone()[0] == 0
            else:
                assert result["status"] == "REQUEST_DRAFTED", result.get("reasons")
                request_id = result["request"]["request_id"]
                line = request.read_back(db, request_id)["lines"][0]
                assert {key: line[key] for key in submitted} == submitted
                assert db.execute("SELECT COUNT(*) FROM inventory_reservation WHERE request_id=?",
                                  (request_id,)).fetchone()[0] == 1


def test_evidence_only_submission_binds_the_resolved_occurrence(tmp_path):
    from partresolver import bom

    store = tmp_path / "business.sqlite"
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        row = bom.record_by_occurrence("OCCV:T05-issue-B-1", "issue-B")
        result = adapters.run_request(
            store, thread="T05-EVIDENCE-ONLY", principal_id="eng:demo", confirmed_by="eng:demo",
            text="料号 %s 位号 100" % WASHER, configuration=CONFIGURATION, version="issue-B",
            position="100", quantity=1, evidence_id=row["evidence_id"],
            document_version_id=row["document_version_id"])
        assert result["status"] == "REQUEST_DRAFTED", result.get("reasons")
        line = result["readback"]["lines"][0]
        assert line["occurrence_id"] == row["occurrence_id"]
        assert line["evidence_id"] == row["evidence_id"]


def test_w6_uses_local_readonly_connections_and_rechecks_cached_permission(tmp_path):
    original_connect = sqlite3.connect
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY) as path:
        engine = retrieve.w6()
        version = evidence.resolve_version("issue-B")
        before = hashlib.sha256(path.read_bytes()).hexdigest()

        index = engine.get_index(version)
        assert index.exact_part(WASHER)[0]["occurrence_id"] == "OCCV:T05-issue-B-1"
        assert engine.get_index(version, db_path=path) is index
        assert sqlite3.connect is original_connect
        with closing(index.connect()) as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("DELETE FROM bom_occurrence_v")
        legacy = engine.retrieve(WASHER, version, mode="w5_raw")
        assert legacy["candidates"][0]["occurrence_id"] == "OCCV:T05-issue-B-1"
        assert engine._drawing_page(index, SLOT_ASSEMBLY)[0]["pdf_page"] == 1
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
        for suffix in ("-wal", "-shm", "-journal"):
            assert not Path(str(path) + suffix).exists()

        # Revoking the source applies even when the index is already cached.
        registry = sources.ActiveRegistry.get()
        denied = {**registry, "entries": [
            {**item, "permissions": {"read_local": "denied"}}
            if item["source_id"] == "T05-SYNTHETIC-PROJECTION" else item
            for item in registry["entries"]
        ]}
        with patch.object(sources.ActiveRegistry, "_override", denied):
            with pytest.raises(sources.SourceNotAuthorized):
                engine.get_index(version)
            with pytest.raises(sources.SourceNotAuthorized):
                index.connect()
            with pytest.raises(sources.SourceNotAuthorized):
                engine.VersionIndex(version, db_path=path)

        missing = tmp_path / "unregistered.sqlite"
        with pytest.raises(sources.SourceNotAuthorized):
            engine.get_index(version, db_path=missing)
        assert not missing.exists()

    # Normal writable business connections retain standard SQLite behavior.
    with closing(sqlite3.connect(tmp_path / "business.sqlite")) as conn:
        conn.execute("CREATE TABLE business (id INTEGER)")
        conn.execute("INSERT INTO business VALUES (1)")
        assert conn.execute("SELECT id FROM business").fetchone() == (1,)
    assert sqlite3.connect is original_connect


@pytest.mark.parametrize("entry", ["cli", "web", "graph"])
def test_pending_scope_is_inherited_until_engineer_resolves_it(tmp_path, capsys, entry):
    from partresolver import case, cli
    from runtime import graph

    store = tmp_path / "business.sqlite"
    thread = "T05-PENDING"
    text = "料号 %s 位号 100" % WASHER
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        with closing(case.open_store(store)) as db:
            cid = case.create_case(db, owner_principal="eng:demo", thread_id=thread)
            case.add_observation(db, cid, "eng:demo", text)
            case.set_binding(db, cid, bound_configuration=CONFIGURATION, bound_version="issue-B")
            case.set_pending_binding(db, cid, requested_version="2003")

        if entry == "cli":
            assert cli.main(["request", "--store", str(store), "--thread", thread,
                             "--principal", "tech:demo"]) == 0
            import json
            result = json.loads(capsys.readouterr().out)
            reasons = result["reasons"]
        elif entry == "web":
            result = adapters.run_request(store, text="", thread=thread, principal_id="tech:demo")
            reasons = [r["code"] for r in result["reasons"]]
        else:
            result = graph.build_graph(None, store).invoke({
                "thread_id": thread, "principal_id": "tech:demo", "requested_text": text,
                "budget_left": 8,
            })
            reasons = [r["code"] for r in result["reasons"]]
        assert result["status"] == "NEEDS_EVIDENCE", result
        assert "binding_requires_engineer" in reasons
        assert _request_rows(store) == 0

        with closing(case.open_store(store)) as db:
            row = case.get_case(db, cid)
            assert row["bound_version"] == "issue-B"
            assert row["pending_version"] == "2003"

        # An engineer can explicitly retain the trusted edition and resolve the claim.
        resolved = graph.build_graph(None, store).invoke({
            "thread_id": thread, "principal_id": "eng:demo", "requested_text": text,
            "requested_version": "issue-B", "requested_configuration": CONFIGURATION,
            "budget_left": 8,
        })
        assert resolved["status"] == "REVIEW_PENDING", resolved.get("reasons")
        with closing(case.open_store(store)) as db:
            row = case.get_case(db, cid)
            assert row["bound_version"] == "issue-B"
            assert row["pending_version"] is None
        assert case.thread_context(store, thread)["version"] == "issue-B"


def test_confirmation_query_distinguishes_fresh_and_inherited_positions():
    text = "料号 359241-0228 位号 A023.1"
    fresh, claims = retrieve.confirmation_query(text, "A022.1")
    assert claims == ["A022.1", "A023.1"]
    inherited, claims = retrieve.confirmation_query(text, "A022.1", inherited=True)
    assert claims == ["A022.1"]
    assert "A023.1" not in inherited
    assert "359241-0228" in fresh and "359241-0228" in inherited


def test_confirm_requires_claimed_occurrence_and_selected_position_to_agree(tmp_path):
    from partresolver import case
    from runtime import graph

    store = tmp_path / "business.sqlite"
    with closing(case.open_store(store)) as db:
        cid = case.create_case(db, thread_id="T05-CONTRADICTORY")
        revision = case.add_observation(db, cid, "eng:demo", "service label")["revision"]
        state = {
            "case_id": cid, "obs_revision": revision, "confirmation_revision": revision,
            "principal_id": "eng:demo", "confirmed_by": "eng:demo",
            "confirmation_fields": ["confirmed_by", "request_quantity", "selected_position"],
            "request_quantity": 1, "budget_left": 5,
            "selected_position": "A022.1", "requested_occurrence_id": "OCCV:other",
            "candidate_refs": [
                {"occurrence_id": "OCCV:chosen", "bom_position": "A022.1"},
                {"occurrence_id": "OCCV:other", "bom_position": "A023.1"},
            ],
        }
        result = graph.node_confirm(state, store)
        assert result["status"] == "NEEDS_EVIDENCE"
        assert result["reasons"][0]["code"] == "selected_position_not_found"
        assert result["confirmed"] is None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='revision_confirmation'").fetchone():
            assert db.execute("SELECT COUNT(*) FROM revision_confirmation").fetchone()[0] == 0


def test_precheck_exposes_internal_programming_error(monkeypatch):
    from workbench import adapter_requests

    def broken(*args, **kwargs):
        raise TypeError("internal retrieval implementation defect")

    monkeypatch.setattr(adapter_requests, "_search_deterministic", broken)
    with pytest.raises(TypeError, match="internal retrieval implementation defect"):
        adapters._predict_confirmed_occurrence("料号 495765-0000", None, CONFIGURATION,
                                               "100", "eng:demo")


def test_configuration_claims_propagate_catalogue_failure(tmp_path, monkeypatch):
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        text = "料号 %s 配置 %s" % (WASHER, CONFIGURATION)
        assert retrieve.configurations_from_text(text, [CONFIGURATION]) == [CONFIGURATION]

        def broken(*args, **kwargs):
            raise TypeError("identifier resolution defect")

        monkeypatch.setattr(retrieve.relations, "resolve_identifier", broken)
        with pytest.raises(TypeError, match="identifier resolution defect"):
            retrieve.configurations_from_text(text, [CONFIGURATION])


def test_workflow_tool_distinguishes_data_unavailability_from_programming_error(monkeypatch):
    from runtime import graph

    def unavailable(**kwargs):
        raise sqlite3.OperationalError("catalogue unavailable")

    monkeypatch.setitem(graph.TOOLS, "search_candidates", unavailable)
    state = {"budget_left": 5}
    result, calls, ok = graph.call_tool("search_candidates", state)
    assert result is None and not ok
    assert calls[0]["tool"] == "search_candidates"
    assert not calls[0]["ok"]

    def broken(**kwargs):
        raise TypeError("retrieval implementation defect")

    monkeypatch.setitem(graph.TOOLS, "search_candidates", broken)
    with pytest.raises(TypeError, match="retrieval implementation defect"):
        graph.call_tool("search_candidates", state)


@pytest.mark.parametrize("issue", ["2003", "issue-B"])
@pytest.mark.parametrize("query", ["part", "assembly"])
def test_candidate_version_survives_tool_and_workbench_projection(tmp_path, issue, query):
    from runtime import graph

    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        text = ("料号 %s 位号 100" % WASHER if query == "part"
                else "装配 %s BOM" % SLOT_ASSEMBLY)
        raw = retrieve.search(text, issue, CONFIGURATION)
        tool, _, ok = graph.call_tool("search_candidates", {"budget_left": 5},
                                      text=text, version=issue, configuration=CONFIGURATION)
        web = adapters._search_deterministic(text, CONFIGURATION, issue)
        assert ok and raw["candidates"]
        assert raw["document_version_id"] == tool["document_version_id"] == web["document_version_id"]
        fields = ("document_version_id", "document_id", "occurrence_id", "evidence_id", "pdf_page", "pdf_sha256")
        expected = [tuple(row[key] for key in fields) for row in raw["candidates"]]
        assert [tuple(row[key] for key in fields) for row in tool["candidates"]] == expected
        assert [tuple(row[key] for key in fields) for row in web["candidates"]] == expected
        assert all(row["document_version_id"] == evidence.resolve_version(issue) for row in web["candidates"])


@pytest.mark.parametrize("configuration", [None, CONFIGURATION])
def test_part_evidence_reads_only_the_requested_edition_with_bounded_queries(
        tmp_path, monkeypatch, configuration):
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY) as path:
        version = evidence.resolve_version("issue-B")
        older = evidence.resolve_version("2003")
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "UPDATE bom_evidence_v SET occurrence_id=? WHERE document_version_id=? AND evidence_id=?",
                ("OCCV:T05-issue-B-2", older, "EVV:T05-2003-2"))
            db.commit()
        statements = []
        connect = evidence._connect

        def traced_connect(db_path=None):
            conn = connect(db_path)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(evidence, "_connect", traced_connect)
        result = evidence.part_evidence(SERVICE_LABEL, version, configuration)
        assert result["occurrence_count"] == result["evidence_count"] == 2
        assert {row["evidence_id"] for row in result["evidence"]} == {
            "EVV:T05-issue-B-2", "EVV:T05-issue-B-3",
        }
        assert result["sha_mismatches"] == []
        assert len([sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]) == 3

        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE bom_evidence_v SET pdf_sha256='wrong' WHERE evidence_id=?",
                       ("EVV:T05-issue-B-3",))
            db.commit()
        assert evidence.part_evidence(SERVICE_LABEL, version, configuration)["sha_mismatches"] == [
            "EVV:T05-issue-B-3",
        ]


def test_configuration_constraints_reuse_classified_version_scope(tmp_path, monkeypatch):
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        queries = []
        configurations = retrieve.relations.configurations

        def counted(version, *args, **kwargs):
            queries.append(version)
            return configurations(version, *args, **kwargs)

        monkeypatch.setattr(retrieve.relations, "configurations", counted)
        result = retrieve.resolve_constraints(
            "料号 %s 配置 %s" % (WASHER, CONFIGURATION), "issue-B", "888888-9999")
        assert result["known_configurations"] == [CONFIGURATION]
        assert result["unknown_configurations"] == ["888888-9999"]
        assert queries == [evidence.resolve_version("issue-B")]


def test_conflicting_citation_position_is_refused_before_case_creation(tmp_path):
    from partresolver import bom

    store = tmp_path / "business.sqlite"
    with _catalogue(tmp_path, _SINGLE_ASSEMBLY):
        row = bom.record_by_occurrence("OCCV:T05-issue-B-1", "issue-B")
        with pytest.raises(adapters.WorkbenchRefused) as refused:
            adapters.run_request(
                store, thread="T05-CITATION-POSITION", principal_id="eng:demo",
                confirmed_by="eng:demo", text="料号 %s 位号 100" % WASHER,
                configuration=CONFIGURATION, version="issue-B",
                position="A022.1", quantity=1,
                occurrence_id=row["occurrence_id"], evidence_id=row["evidence_id"],
                document_version_id=row["document_version_id"])
        assert refused.value.code == "citation_identity_mismatch"
        assert refused.value.detail["problems"] == [
            {"field": "bom_position", "expected": "A022.1", "found": "100"},
        ]
        assert not store.exists()
