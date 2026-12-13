"""Reviewed issue-B coordinates in unrotated PDF page points."""

import os


ISSUE_B_SHA = "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"
ISSUE_B_VERSION = "DV:34102060932f22cc3714"
PAGE_RECT = (0, 0, 842, 595)
ROLLER = ((446.25, 94.58, 456.47, 101.09), ((463.405, 97.949), (498.185, 131.560)))

# Each key identifies one BOM occurrence and its drawing page. The roller
# options intentionally share geometry while retaining separate BOM evidence.
REVIEWED = {
    ("1349775-0101", 480, 481, "100", "495765-0000", "OCCV:14a9a04489879fe06e0d",
     "EVV:062a85ca63e33785ed8c"):
        ((440.37, 76.67, 464.58, 100.51), ((446.485, 99.112), (368.817, 237.276))),
    ("2562330-0100", 468, 469, "A022.1", "359241-0228", "OCCV:7673cc94024fd49b2157",
     "EVV:db396d6bc43be6a6d256"):
        ((90.75, 113.35, 94.05, 123.85), ()),
    ("2523930-0100", 182, 183, "130", "2523928-0000", "OCCV:c8a8af1e54e6f690fde6",
     "EVV:d5e29e652381335631d1"): ROLLER,
    ("2523930-0100", 182, 183, "130", "2543086-0000", "OCCV:e42eb7544ba22affb596",
     "EVV:586df210620f739b5e38"): ROLLER,
}


def lookup(located, row, pdf, require_path):
    if (os.environ.get("PARTRESOLVER_DRAWING_HOTSPOTS") == "0" or not row
            or not located.get("found") or located.get("verification") != "verified"
            or located.get("pdf_sha256") != ISSUE_B_SHA
            or located.get("expected_pdf_sha256") != ISSUE_B_SHA
            or row.get("pdf_sha256") != ISSUE_B_SHA
            or row.get("document_version_id") != ISSUE_B_VERSION
            or row.get("assembly_number") != located.get("assembly_number")):
        return []
    key = (row.get("assembly_number"), located.get("drawing_pdf_page"), row.get("pdf_page"),
           row.get("bom_position"), row.get("part_number"), row.get("occurrence_id"),
           row.get("evidence_id"))
    geometry = REVIEWED.get(key)
    if geometry is None:
        return []
    try:
        require_path(pdf, "public_demo", "workbench_render")
    except PermissionError:
        return []
    bbox, line = geometry
    return [{"occurrence_id": row["occurrence_id"], "position": row["bom_position"],
             "page": located["drawing_pdf_page"], "pdf_sha256": ISSUE_B_SHA,
             "page_rect": PAGE_RECT, "bbox": bbox, "leader": line}]
