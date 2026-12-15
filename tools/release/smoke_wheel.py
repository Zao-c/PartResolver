"""Verify the installed ChatBI core against a caller-supplied SQLite snapshot."""
import hashlib
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import partresolver
from partresolver.chatbi import ChatBI
from partresolver.sql_guard import load_semantics


def main():
    if not Path(partresolver.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("Expected PartResolver from the wheel-installed virtual environment")

    semantics = load_semantics()
    with TemporaryDirectory(prefix="partresolver-wheel-") as directory:
        snapshot = Path(directory) / "snapshot.sqlite"
        with closing(sqlite3.connect(snapshot)) as db, db:
            db.execute(
                "CREATE TABLE bom_occurrence (site TEXT, assembly TEXT, revision TEXT, "
                "part_number TEXT, position TEXT, description TEXT, installed_quantity INTEGER)"
            )
            db.executemany("INSERT INTO bom_occurrence VALUES (?, ?, ?, ?, ?, ?, ?)", [
                ("A", "ASM-10", "B", "P1", "10", "Washer", 14),
                ("A", "ASM-20", "B", "P2", "20", "Screw", 13),
                ("B", "ASM-30", "B", "P3", "30", "Nut", 99),
            ])
        before = hashlib.sha256(snapshot.read_bytes()).digest()
        service = ChatBI(snapshot, model_enabled=False)
        question = "按装配统计装机总量 Top 2"
        technician = service.query(question, role="technician")
        auditor = service.query(question, role="auditor")
        assert technician["status"] == auditor["status"] == "ok", (technician, auditor)
        assert technician["semantics_version"] == semantics["version"]
        assert technician["rows"] == [
            {"assembly": "ASM-10", "installed_total": 14},
            {"assembly": "ASM-20", "installed_total": 13},
        ]
        assert auditor["rows"] == [
            {"assembly": "ASM-30", "installed_total": 99},
            {"assembly": "ASM-10", "installed_total": 14},
        ]
        refused = service.query("按装配统计高频更换备件 Top 5", role="technician")
        assert refused["status"] == "refused" and refused["refusal_code"] == "UNAUTHORIZED_TABLE"
        assert not refused["rows"]
        assert hashlib.sha256(snapshot.read_bytes()).digest() == before
    print("Installed wheel: ChatBI query, role scope, refusal and read-only snapshot verified")


if __name__ == "__main__":
    main()
