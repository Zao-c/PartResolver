"""Frozen page checks and BOM relation checks for the product drawing desk."""
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

from partresolver import config, evidence, relations
from workbench import adapter_retrieval, adapters


CONFIGURATION = "630451-0200"
# Physical PDF page numbers, checked against the catalogue and locator fixtures.
PAGE_SAMPLE = {
    "1349775-0101": (480, 481, [480]),
    "2562330-0100": (468, 469, [468]),
    "207637-0400": (400, 401, [400]),
    "207638-0300": (402, 403, [402]),
    "2562326-0100": (462, 463, [462, 464]),
}


@pytest.mark.authorized_data
def test_batch_page_sample_uses_one_verified_pdf_snapshot():
    reads = Counter()
    read_bytes = Path.read_bytes

    def counted(path):
        if path.suffix == ".pdf":
            reads[path] += 1
        return read_bytes(path)

    with patch.object(Path, "read_bytes", counted):
        result = adapters.product_drawing_check(",".join((*PAGE_SAMPLE, "1296877-0100")),
                                                "issue-B", CONFIGURATION, "tech:demo")
    assert reads == {config.W3_PDF_ISSUE_B: 1}
    assert result["document_version_id"] == evidence.resolve_version("issue-B")
    assert result["configuration"] == CONFIGURATION
    results = {row["assembly_number"]: row for row in result["results"]}
    unresolved = results.pop("1296877-0100")
    assert (unresolved["verification"], unresolved["drawing_pdf_page"], unresolved["bom_pdf_page"]) == (
        "pending", None, 537)
    assert results.keys() == PAGE_SAMPLE.keys()
    for assembly, (drawing, bom, candidates) in PAGE_SAMPLE.items():
        row = results[assembly]
        assert row["verification"] == "verified"
        assert (row["drawing_pdf_page"], row["bom_pdf_page"], row["candidates"]) == (drawing, bom, candidates)
        assert row["pdf_sha256"] == row["expected_pdf_sha256"]
    assert results["2562326-0100"]["disambiguation"]["kind"] == "duplicate_sheets"
    assert results["207637-0400"]["drawing_reference_source"] == "bom_page_header_recovery"


@pytest.mark.parametrize("assemblies,configuration,code", [
    ("absent", CONFIGURATION, "unknown_assembly"),
    ("1349775-0101", "unknown", "unknown_configuration"),
    (",".join(map(str, range(9))), CONFIGURATION, "bad_batch"),
])
@pytest.mark.authorized_data
def test_batch_out_of_scope_is_refused_before_pdf_gate(assemblies, configuration, code):
    with patch.object(adapter_retrieval, "_page_render_gate") as gate:
        with pytest.raises(adapters.WorkbenchRefused) as failure:
            adapters.product_drawing_check(assemblies, "issue-B", configuration, "tech:demo")
    assert failure.value.code == code
    gate.assert_not_called()


@pytest.mark.authorized_data
def test_batch_denied_by_public_pdf_gate():
    with patch.object(adapter_retrieval, "_page_render_gate", side_effect=PermissionError), \
            patch.object(evidence, "locate_drawing_pages") as locate:
        with pytest.raises(adapters.WorkbenchRefused) as failure:
            adapters.product_drawing_check("1349775-0101", "issue-B", CONFIGURATION, "tech:demo")
    assert failure.value.code == "drawing_source_not_authorised"
    locate.assert_not_called()


@pytest.mark.parametrize("version", ["issue-B", "2003"])
@pytest.mark.authorized_data
def test_assembly_links_are_distinct_and_bound_to_source_rows(version):
    response = adapters.product_assembly_links(version, CONFIGURATION, "tech:demo")
    links = response["links"]
    assert len({item["node_id"] for item in links}) == len(links)
    assert {item["document_version_id"] for item in links} == {evidence.resolve_version(version)}
    assert sum(item["parent_id"] == "2524102-0100" and item["assembly_number"] == "2524100-0100"
               for item in links) == 4
    for parent, child, position, page in (
        ("2562331-0100", "1349775-0101", "A051", 477),
        ("1349775-0101", "1369440-0100", "010", 481),
    ):
        link = next(item for item in links if item["parent_id"] == parent and item["assembly_number"] == child)
        row = next(item for item in adapters.product_bom(parent, version, CONFIGURATION, "tech:demo")["lines"]
                   if item["occurrence_id"] == link["node_id"])
        assert (link["position"], link["pdf_page"]) == (position, page)
        assert (row["part_number"], row["evidence_id"], row["pdf_page"]) == (child, link["evidence_id"], page)
    assert relations.assembly_links("unknown", version) == []
