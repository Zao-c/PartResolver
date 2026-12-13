"""Compare one evidence-bound BOM slot across the registered 2003 and issue-B editions."""
import re

from . import bom, evidence, work_order_impact


POSITION = re.compile(r"[A-Z0-9][A-Z0-9.:-]{0,23}")
FIELDS = ("part_number", "quantity", "unit", "description", "pdf_page", "evidence_id", "occurrence_id")


def _at_slot(assembly, position, version):
    return [row for row in bom.records_by_assembly(assembly, version)
            if row["bom_position"] == position]


def compare(store_path, assembly, position):
    """Read the catalogues first; query orders only for an attributable change."""
    assembly = str(assembly or "").strip().upper()
    position = str(position or "").strip().upper()
    result = {"assembly_number": assembly, "bom_position": position,
              "old_version": "2003", "new_version": "issue-B",
              "orders": None, "changes": {}}
    if not work_order_impact.PART_NUMBER.fullmatch(assembly) or not POSITION.fullmatch(position):
        return dict(result, status="clarify")

    old_rows = _at_slot(assembly, position, evidence.V2003)
    new_rows = _at_slot(assembly, position, evidence.VISSUEB)
    if len(old_rows) != 1 or len(new_rows) != 1:
        return dict(result, status="review_required", reason="slot_not_unique",
                    old_candidates=len(old_rows), new_candidates=len(new_rows))

    old, new = old_rows[0], new_rows[0]
    if (not all(r["evidence_completeness"]["complete"] and r["version_binding"]["bound"]
                for r in (old, new)) or old["document_id"] != new["document_id"]):
        return dict(result, status="review_required", reason="evidence_not_bound")
    if not old["configuration_id"] or old["configuration_id"] != new["configuration_id"]:
        return dict(result, status="review_required", reason="configuration_not_aligned")

    result.update(before={key: old[key] for key in FIELDS},
                  after={key: new[key] for key in FIELDS})
    # W4 separates evidence/pagination and cosmetic changes from order impact.
    # Keep the automatic decision to the fields this workbench can compare exactly.
    critical = ("part_number", "quantity", "unit")
    changes = {key: [old[key], new[key]] for key in critical if old[key] != new[key]}
    if old["quantity"] is None or new["quantity"] is None:
        return dict(result, status="review_required", reason="quantity_missing")
    if not changes:
        if _normalized_description(old) != _normalized_description(new):
            return dict(result, status="review_required", reason="description_changed")
        return dict(result, status="unchanged")
    if not work_order_impact.PART_NUMBER.fullmatch(old["part_number"] or ""):
        return dict(result, status="review_required", reason="unsupported_part_number")

    orders = work_order_impact.find(store_path, old["part_number"], evidence.V2003, citation=old)
    return dict(result, status="changed", changes=changes, orders=orders)


def _normalized_description(row):
    return " ".join((row["description"] or "").split()).rstrip(" ,;:.-").casefold()
