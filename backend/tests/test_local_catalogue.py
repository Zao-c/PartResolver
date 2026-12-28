"""Exercise the loopback authorization boundary without requiring any real PDFs."""

from http.client import HTTPConnection
from threading import Thread
import json
import sqlite3

import pytest

from partresolver import catalogue, sources
from workbench.server import build_server


def test_filter_before_pagination_and_preserve_ambiguity(tmp_path, monkeypatch):
    source_file = tmp_path / "fixture.pdf"
    source_file.write_bytes(b"fixture")
    entry = {"configuration": "fixture", "sha256": sources.sha256_file(source_file)}
    monkeypatch.setattr(catalogue, "source", lambda version: (source_file, entry))

    def fake_index(entry):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(catalogue.SCHEMA)
        db.executemany(
            "INSERT INTO item(page,pos,part,bounds) VALUES (?,?,'123456-7890','[]')",
            [(i, "001") for i in range(1, 27)] + [(27, "A001.2"), (28, "A001.2"), (28, "A001.2")],
        )
        db.execute("UPDATE item SET assembly='PUMP UNIT' WHERE page IN (26,28)")
        db.execute("UPDATE item SET parent_group='111111-2222',section='PORT A' WHERE page=26")
        return db

    monkeypatch.setattr(catalogue, "open_index", fake_index)

    def find(**filters):
        return catalogue.lookup("123456-7890", "fixture", **filters)

    assert len(find()["candidates"]) == 25
    assert find(position="001", assembly="pump   unit")["candidates"][0]["pdf_page"] == 26
    assert find(assembly="PUMP UNIT")["status"] == "answer_with_options"
    assert find(assembly="PUMP %")["status"] == "constraint_conflict"
    assert find(parent_group="111111-2222", section="port   A")["total"] == 1
    assert find(section="port A (Cont'd)")["total"] == 1
    partial = find(section_mode="fragment", section="port")
    assert partial["total"] == 1 and partial["status"] == "answer_with_options"
    assert find(section_mode="fragment",section="wrong")["status"] == "constraint_conflict"
    for word in ("", "X", "ABC", "A%BC", "A_BC"):
        with pytest.raises(catalogue.Problem):
            find(section_mode="fragment",section=word)
    for invalid in (dict(drawing="123"),dict(parent_position="1"),dict(section_mode="fuzzy")):
        with pytest.raises(catalogue.Problem):
            find(**invalid)
    with pytest.raises(catalogue.Problem):
        find(section="(Cont'd)")
    assert find(parent_group="111111-2222", section="Port B")["status"] == "constraint_conflict"
    with pytest.raises(catalogue.Problem):
        find(parent_group="111111")
    with pytest.raises(catalogue.Problem):
        find(assembly="X"*121)
    assert find(position="a001.2")["total"] == 3
    assert find(position="A001.2", pdf_page=27)["status"] == "answer"
    unresolved = find(position="A001.2", pdf_page=28)
    assert unresolved["total"] == 2 and unresolved["clarification"]
    conflict = find(position="001", pdf_page=28)
    assert conflict["status"] == "constraint_conflict" and not conflict["candidates"]
    assert catalogue.lookup("000000-0000", "fixture", position="001")["status"] == "not_found"
    with pytest.raises(catalogue.Problem):
        find(position="1")


def test_whole_model_tokens_only():
    from partresolver.assembly import fragment_matcher
    term = fragment_matcher("0200S")
    assert term("A3/FLEX TBA 0200S, PT19")
    assert not term("0200SQ OR X0200S")
    assert not fragment_matcher("0200S OR TBA")("TBA 0200S, TBA 0300S")


def test_distinct_drawing_and_upper_position():
    from partresolver.assembly import drawing_from_words, parent_position_from_words
    words = [(51,43,80,55,"Drawing:"),(91,43,150,55,"123456-1_2_AA"),
             (521,562,560,580,"111111-0000"),(564,562,590,580,"Pos."),(595,562,621,580,"020")]
    assert drawing_from_words(words,595) == "123456-1_2_AA"
    assert not drawing_from_words(words+[(155,43,220,55,"123456-2_2_AA")],595)
    assert parent_position_from_words(words,595,"111111-0000") == "020"
    assert not parent_position_from_words(words,595,"111111-0001")


def test_avoid_inventing_a_parent_and_strip_drawing_hints():
    from partresolver.assembly import parent_from_words, section_label

    words = [(510, 520, 0, 0, "Used-In"), (630, 520, 0, 0, "Group"),
             (631, 565, 0, 0, "111111-0000")]
    assert not parent_from_words(words, 595)
    words.append((511, 561, 0, 0, "222222-0000"))
    assert parent_from_words(words, 595) == "222222-0000"
    words.append((511, 572, 0, 0, "333333-0000"))
    assert not parent_from_words(words, 595)
    assert section_label("A3  LIQUID (See drawing on page: 1-10)") == "A3 LIQUID"


def test_section_resets_across_bold_headers_and_page_boundaries():
    import fitz
    from partresolver.assembly import sections_for_rows

    with fitz.open() as doc:
        page = doc.new_page(width=842, height=595)
        for x in [14, 423]:
            page.insert_text((x, 62), "Pos")
        page.insert_text((14, 100), "Variant A", fontname="hebo")
        page.insert_text((14, 130), "Common Parts", fontname="hebo")
        rows = [{"row_bbox": [14, 71]}, {"row_bbox": [14, 108]}, {"row_bbox": [423, 77]}]
        assert sections_for_rows(page, page.get_text("words"), rows) == ["", "VARIANT A", "COMMON PARTS"]


def test_isolate_only_bounded_introduction_and_read_footer():
    from partresolver.assembly import introduction_pages, title_from_words

    toc = [[1, "i Introduction", 3], [2, "Chapter", 5], [1, "Assemblies", 7]]
    assert list(introduction_pages(toc)) == [3, 4, 5, 6]
    assert not introduction_pages(toc[:-1])
    words = [(200, 520, 0, 0, "Group"), (218, 520, 0, 0, "Description"),
             (510, 520, 0, 0, "Used-In"), (200, 560, 0, 0, "Pump"),
             (250, 560, 0, 0, "Unit"), (510, 560, 0, 0, "123")]
    assert title_from_words(words, 595) == "PUMP UNIT"
    assert title_from_words(words + words, 595) == ""
    assert title_from_words(words[1:], 595) == ""


def test_private_registry_is_opt_in_and_cannot_grant_public_access(monkeypatch, tmp_path):
    path = tmp_path / "local.json"
    path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "source_id": "private:fixture",
                        "kind": "industrial_manual_pdf",
                        "catalogue_version": "fixture",
                        "path": "data/private/fictional.pdf",
                        "sha256": "0" * 64,
                        "permissions": {"read_local": "authorized", "public_demo": "authorized"},
                    }
                ]
            }
        ),
        encoding="utf8",
    )
    monkeypatch.setattr(sources, "LOCAL_CATALOGUES", path)
    monkeypatch.delenv("PR_RUNTIME_MODE", raising=False)
    assert "fixture" not in catalogue.registered()
    monkeypatch.setenv("PR_RUNTIME_MODE", "authorized")
    entry = catalogue.registered()["fixture"]
    assert entry["permissions"]["public_demo"] == "denied"
    with pytest.raises(catalogue.Problem, match="授权"):
        catalogue.source("fixture")


def test_private_http_controls(tmp_path, monkeypatch):
    server = build_server(tmp_path / "store.sqlite", port=0)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        for mode, user, headers in [
            ("public", "eng:demo", {}),
            ("authorized", "tech:demo", {}),
            ("authorized", "eng:demo", {"Host": "example.com"}),
            ("authorized", "eng:demo", {"Sec-Fetch-Site": "cross-site"}),
        ]:
            monkeypatch.setenv("PR_RUNTIME_MODE", mode)
            for endpoint in (
                "search?scope=local_catalogue&",
                "product/local-catalogues?",
                "product/local-catalogues/page?",
            ):
                conn = HTTPConnection(*server.server_address, timeout=5)
                try:
                    conn.request("GET", "/api/" + endpoint + "principal=" + user, headers=headers)
                    response = conn.getresponse()
                    assert response.status == 403
                    assert "result" not in json.loads(response.read())
                finally:
                    conn.close()
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
