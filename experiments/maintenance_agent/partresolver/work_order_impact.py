"""Read the confirmed work orders that reference a part in one source version."""
import re
from contextlib import closing

from . import case, dispatch, evidence


PART_NUMBER = re.compile(r"[0-9]{3,7}-[0-9]{4}")
LIMIT = 100
REQUIRED_TABLES = {"work_order", "dispatch_receipt", "outbox_event", "part_request_line"}
IMPACT_SQL = """
SELECT w.work_order_id, w.request_id, w.case_id, w.quantity, w.document_version_id,
       r.receipt_id, r.received_at, l.assembly_number, l.bom_position, l.pdf_page,
       l.occurrence_id, l.evidence_id, l.unit, COUNT(*) OVER () AS match_count
FROM work_order w
JOIN outbox_event e ON e.request_id = w.request_id AND e.case_id = w.case_id
JOIN dispatch_receipt r ON r.event_id = e.event_id
    AND r.work_order_id = w.work_order_id AND r.request_id = w.request_id
LEFT JOIN part_request_line l ON l.request_id = w.request_id AND l.line_no = 1
    AND l.part_number = w.part_number AND l.document_version_id = w.document_version_id
WHERE w.part_number = :part AND w.document_version_id = :version AND e.status = :delivered
    AND w.synthetic = 1 AND r.synthetic = 1
    AND (:citation_required = 0 OR (
        l.occurrence_id = :occurrence AND l.evidence_id = :evidence
        AND l.assembly_number = :assembly AND l.bom_position = :position
        AND l.pdf_page = :page AND l.pdf_sha256 = :pdf_sha256))
ORDER BY r.received_at DESC, w.work_order_id
LIMIT :limit
"""


def find(store_path, part_number, document_version, *, citation=None):
    """Use the source version recorded at delivery and the receipt as impact evidence."""
    part_number = str(part_number or "").strip()
    document_version = str(document_version or "").strip()
    if not PART_NUMBER.fullmatch(part_number) or not document_version:
        return {"status": "clarify", "rows": []}
    try:
        version_id = evidence.resolve_version(document_version)
    except ValueError:
        return {"status": "clarify", "rows": []}

    result = {
        "part_number": part_number, "document_version_id": version_id,
        "source": "local_simulated_dispatch", "synthetic": True,
        "match_count": 0, "rows": [],
    }
    citation_required = citation is not None
    citation = citation or {}
    try:
        with closing(case.open_store_readonly(store_path)) as conn:
            conn.execute("BEGIN")
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not REQUIRED_TABLES <= tables:
                return dict(result, status="unavailable")
            rows = [dict(row) for row in conn.execute(
                IMPACT_SQL, {"part": part_number, "version": version_id,
                             "delivered": dispatch.DELIVERED, "limit": LIMIT,
                             "citation_required": citation_required,
                             "occurrence": citation.get("occurrence_id"),
                             "evidence": citation.get("evidence_id"),
                             "assembly": citation.get("assembly_number"),
                             "position": citation.get("bom_position"),
                             "page": citation.get("pdf_page"),
                             "pdf_sha256": citation.get("pdf_sha256")})]
    except FileNotFoundError:
        return dict(result, status="unavailable")

    count = rows[0]["match_count"] if rows else 0
    for row in rows:
        del row["match_count"]
    return dict(result, status="matched" if rows else "no_match", match_count=count, rows=rows)
