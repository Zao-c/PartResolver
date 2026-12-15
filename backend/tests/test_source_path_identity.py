"""Local reads must use the same filesystem path that passed source authorization."""
import sqlite3
from contextlib import closing

import pytest

from partresolver import config, sources


def test_private_manual_location_preserves_permissions(monkeypatch):
    alias = "data/private/manuals/DOC-W3-issue-B.pdf"
    local = "data/private/site/edition.pdf"
    monkeypatch.setattr(config, "PRIVATE_PATHS", {alias: local})
    registry = sources.load_registry()
    assert sources.source_id_for_path(config.ROOT / local, registry) == "DOC:W3:issue-B"
    assert sources.source_id_for_path(config.ROOT / alias, registry) is None
    assert sources.entry(registry, "DOC:W3:issue-B")["permissions"]["model_processing"] == "pending"
    with pytest.raises(sources.SourceNotAuthorized):
        sources.require(registry, "DOC:W3:issue-B", "model_processing")


def test_private_manual_path_cannot_escape_repository(monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_PATHS", {"manual": "../outside.pdf"})
    with pytest.raises(ValueError, match="outside repository"):
        config.manual_path("manual")


def _create_database(path, marker):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("INSERT INTO marker VALUES (?)", (marker,))


@pytest.mark.parametrize("encoded, decoded", [
    ("catalogue%23.sqlite", "catalogue#.sqlite"),
    ("catalogue%20.sqlite", "catalogue .sqlite"),
    ("catalogue%25.sqlite", "catalogue%.sqlite"),
])
def test_guarded_uri_opens_the_authorized_file(tmp_path, monkeypatch, encoded, decoded):
    authorized = tmp_path / encoded
    other = tmp_path / decoded
    _create_database(authorized, "authorized")
    _create_database(other, "other")
    monkeypatch.setattr(sources.ActiveRegistry, "_override", {"entries": [{
        "source_id": "SYN:AUTHORIZED",
        "path": str(authorized),
        "permissions": {"read_local": "authorized"},
    }]})

    with pytest.raises(sources.SourceNotAuthorized):
        config.guarded_uri(other)

    with closing(sqlite3.connect(config.guarded_uri(authorized), uri=True)) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("authorized",)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("UPDATE marker SET value = 'changed'")


def test_readonly_uri_handles_unicode_and_literal_reserved_characters(tmp_path):
    path = tmp_path / "证据 # 100%.sqlite"
    _create_database(path, "expected")
    with closing(sqlite3.connect(config.readonly_uri(path), uri=True)) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("expected",)
