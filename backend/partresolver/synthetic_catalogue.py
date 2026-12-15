"""Build original synthetic industrial data without reading any retained corpus."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import config

SOURCE_ID = "SYN:INDUSTRIAL:CATALOGUE@1"
DEVICES = (("SYN-PUMP", "PUMP-STD", 200, 400),
           ("SYN-VALVE", "VALVE-STD", 150, 300),
           ("SYN-CONVEYOR", "CONVEYOR-STD", 150, 300))
ISSUES = ("A", "B")
FAULTS = ("QTY_EXCEEDS_BOM", "ISSUE_OUTDATED", "SPEC_MISMATCH", "PART_NOT_FOUND")
SCHEMA = """
CREATE TABLE source_document_version (
    document_version_id TEXT PRIMARY KEY, document_id TEXT NOT NULL, issue TEXT NOT NULL,
    lifecycle_state TEXT NOT NULL, superseded_by TEXT, source_filename TEXT NOT NULL,
    page_count INTEGER NOT NULL, source_bytes INTEGER NOT NULL, source_sha256 TEXT NOT NULL
);
CREATE TABLE bom_occurrence_v (
    occurrence_id TEXT PRIMARY KEY, part_number TEXT NOT NULL, part_number_raw TEXT NOT NULL,
    description TEXT NOT NULL, assembly_number TEXT NOT NULL, bom_pos TEXT NOT NULL,
    quantity INTEGER NOT NULL, unit TEXT NOT NULL, pdf_page INTEGER NOT NULL, printed_page TEXT NOT NULL,
    document_version_id TEXT NOT NULL REFERENCES source_document_version(document_version_id),
    configuration_id TEXT NOT NULL
);
CREATE TABLE bom_evidence_v (
    occurrence_id TEXT NOT NULL REFERENCES bom_occurrence_v(occurrence_id),
    document_version_id TEXT NOT NULL REFERENCES source_document_version(document_version_id),
    evidence_id TEXT PRIMARY KEY, pdf_sha256 TEXT NOT NULL, text_raw TEXT NOT NULL,
    evidence_kind TEXT NOT NULL, printed_page TEXT NOT NULL, row_ordinal INTEGER NOT NULL
);
CREATE INDEX bom_scope ON bom_occurrence_v(document_version_id, configuration_id, part_number);
CREATE INDEX evidence_occurrence ON bom_evidence_v(occurrence_id, document_version_id);
"""


def version_id(document, issue):
    return document + "-" + issue


def pdf_name(document, issue):
    return version_id(document, issue) + ".pdf"


def workbook_name(document):
    return document + "-purchase.xlsx"


def device_for(document):
    return next((item for item in DEVICES if item[0] == document), None)


def _json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _parts(device_index, device, issue):
    document, configuration, count, _ = device
    for i in range(count):
        yield ("SYN-%d-%05d" % (device_index + 1, i + 1),
               "Washer %d MM STEEL" % (10 + i % 20),
               document + "-ASM-%02d" % (i // 40 + 1), str(i % 40 + 1),
               2 + i % 5 + int(issue == "A" and i % 7 == 0), configuration)


def _pdf(path, document, issue, parts):
    import fitz

    lines = []
    per_page = (len(parts) + 4) // 5
    with fitz.open() as pdf:
        for p in range(5):
            page = pdf.new_page(width=595, height=842)
            page.insert_text((32, 40), "SYNTHETIC TRAINING CATALOGUE - NOT OEM DATA", fontsize=13)
            page.insert_text((32, 61), "%s | ISSUE %s | PAGE %d" % (document, issue, p + 1), fontsize=11)
            for j, row in enumerate(parts[p * per_page:(p + 1) * per_page]):
                part, desc, assembly, pos, qty, _ = row
                line = "%s | %s | %s | %s | %d" % (part, desc, assembly, pos, qty)
                page.insert_text((32, 103 + j * 16), line, fontsize=8)
                lines.append((p + 1, line))
        pdf.set_metadata({"title": document + " issue " + issue, "author": "PartResolver synthetic fixtures"})
        pdf.save(str(path), garbage=4, deflate=True)
    return lines


def _purchase(path, parts, count):
    from openpyxl import Workbook

    truth = []
    book = Workbook()
    sheet = book.active
    sheet.title = "Procurement"
    sheet.append(("Part number", "Description", "Assembly", "Position", "Revision", "Qty"))
    for i in range(count):
        part, desc, assembly, pos, qty, _ = parts[i % len(parts)]
        issue = "B"
        if i % 10 == 0:
            fault = FAULTS[(i // 10) % len(FAULTS)]
            if fault == "QTY_EXCEEDS_BOM":
                qty += 3
            elif fault == "ISSUE_OUTDATED":
                issue = "A"
            elif fault == "SPEC_MISMATCH":
                desc = "Valve 999999 MM BRASS"
            else:
                part = "UNREGISTERED-%08d-UNKNOWN" % (i + 1)
            truth.append({"sheet": sheet.title, "row": i + 2, "code": fault})
        sheet.append((part, desc, assembly, pos, issue, qty))
    book.save(path)
    book.close()
    return truth


def _build(root):
    inventory, orders, samples = [], [], []
    with closing(sqlite3.connect(root / "catalogue.sqlite")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(SCHEMA)
        for device_index, device in enumerate(DEVICES):
            document, configuration, _, count = device
            for issue in ("B", "A"):
                version = version_id(document, issue)
                parts = list(_parts(device_index, device, issue))
                filename = pdf_name(document, issue)
                path = root / filename
                lines = _pdf(path, document, issue, parts)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                db.execute("INSERT INTO source_document_version VALUES (?,?,?,?,?,?,?,?,?)",
                           (version, document, issue, "active" if issue == "B" else "superseded",
                            None if issue == "B" else version_id(document, "B"),
                            filename, 5, path.stat().st_size, digest))
                for i, (part, desc, assembly, pos, qty, _) in enumerate(parts):
                    page, line = lines[i]
                    occurrence = version + "-O%04d" % (i + 1)
                    db.execute("INSERT INTO bom_occurrence_v VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                               (occurrence, part, part, desc, assembly, pos, qty,
                                "pc", page, str(page), version, configuration))
                    db.execute("INSERT INTO bom_evidence_v VALUES (?,?,?,?,?,?,?,?)",
                               (occurrence, version, occurrence + "-E", digest, line,
                                "synthetic_pdf_text", str(page), i + 1))
            current = list(_parts(device_index, device, "B"))
            name = workbook_name(document)
            samples.append({"document_id": document, "document_version_id": version_id(document, "B"),
                            "configuration_id": configuration, "workbook": name,
                            "rows": count, "findings": _purchase(root / name, current, count)})
            for i, row in enumerate(current):
                inventory.append({"part_number": row[0], "site": "SYN-SITE",
                                  "on_hand": 10 + i % 20, "reserved": i % 3, "unit": "pc",
                                  "configuration_id": configuration})
            for row in current[:(20 if device_index == 0 else 15)]:
                orders.append({"work_order_id": "SYN-WO-%04d" % (len(orders) + 1),
                               "configuration_id": configuration, "part_number": row[0],
                               "quantity": 1, "status": "planned"})
        db.commit()
    _json(root / "inventory.json", {"synthetic": True, "items": inventory})
    _json(root / "work_orders.json", {"synthetic": True, "items": orders})
    _json(root / "truth.json", {"synthetic": True, "schema": "partresolver.synthetic_audit/1", "samples": samples})


def build(root=None):
    """Publish a fresh bundle after generation succeeds; preserve existing data."""
    root = Path(root or config.SYNTHETIC_AUDIT_DIR).resolve()
    if root.exists():
        raise FileExistsError("Synthetic bundle already exists; choose a fresh destination")
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".synthetic-audit-", dir=root.parent) as tmp:
        staged = Path(tmp) / "bundle"
        staged.mkdir()
        _build(staged)
        if root.exists():
            raise FileExistsError("Synthetic bundle already exists")
        staged.rename(root)
    return root


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=config.SYNTHETIC_AUDIT_DIR)
    args = parser.parse_args(argv)
    print(build(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
