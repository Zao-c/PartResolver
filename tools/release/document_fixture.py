"""Generate redistributable two-column-layout acceptance samples without using a manual."""
import argparse
from pathlib import Path

import fitz

ROWS = [
    ("010", "555010-0001", "2", "BRACKET"),
    ("020", "555020-0001", "4", "WASHER"),
    ("030", "555030-0001", "1", "SEAL"),
    ("040", "555040-0001", "", "COVER"),
]


def sample_bytes(edition="A", no_table=False):
    with fitz.open() as doc:
        first = doc.new_page(width=595, height=420)
        first.insert_text((16, 32), "PARTRESOLVER TEST DOCUMENT", fontsize=17)
        first.insert_text((16, 63), "Original synthetic fixture | Version " + edition, fontsize=11)
        if no_table:
            return doc.tobytes(no_new_id=True)
        page = doc.new_page(width=595, height=420)
        page.insert_text((16, 32), "ASSEMBLY COMPONENT LIST", fontsize=17)
        page.insert_text((16, 56), "SYN-PR2 | Version " + edition, fontsize=10)
        for x, text in ((16, "Pos"), (55, "Part No"), (175, "UN Qty"), (209, "Description")):
            page.insert_text((x, 92), text, fontsize=10)
        for index, (position, part, quantity, description) in enumerate(ROWS):
            if index == 0 and edition == "B":
                quantity = "3"
            if index == 3:
                quantity = ""
            for x, value in ((16, position), (55, part), (183, quantity), (209, description)):
                if value:
                    page.insert_text((x, 115 + index * 22), value, fontsize=10)
        for x in (12, 48, 166, 204, 385):
            page.draw_line((x, 77), (x, 192), color=(.62, .69, .78), width=.65)
        for y in (77, 101, 123, 145, 167, 192):
            page.draw_line((12, y), (385, y), color=(.62, .69, .78), width=.65)
        return doc.tobytes(no_new_id=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for name, edition, other in (("sample-a.pdf", "A", False), ("sample-b.pdf", "B", False),
                                 ("no-table.pdf", "A", True)):
        (args.output / name).write_bytes(sample_bytes(edition, other))


if __name__ == "__main__":
    main()
