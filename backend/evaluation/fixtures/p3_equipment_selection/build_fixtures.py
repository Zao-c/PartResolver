"""Rebuild the three synthetic documents (ReportLab and Node artifact-tool)."""
import os
import subprocess
from pathlib import Path

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

HERE = Path(__file__).resolve().parent
INK = HexColor("#17304A")
MUTED = HexColor("#536575")
WIDTH, HEIGHT = A4


def write_pdf(filename, code, title, pages):
    pdf = Canvas(str(HERE / filename), pagesize=A4, invariant=1)
    pdf.setTitle(title)
    pdf.setAuthor("PartResolver synthetic fixture")
    for page, (section, details, fields) in enumerate(pages, 1):
        pdf.setFillColor(INK)
        pdf.setFont("Helvetica-Bold", 12)
        pdf.drawString(52, HEIGHT - 56, code)
        pdf.setFont("Helvetica-Bold", 24)
        pdf.drawString(52, HEIGHT - 98, title)
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica", 10)
        pdf.drawString(52, HEIGHT - 121, details)
        pdf.setStrokeColor(HexColor("#CAD5DE"))
        pdf.line(52, HEIGHT - 138, WIDTH - 52, HEIGHT - 138)
        pdf.setFillColor(INK)
        pdf.setFont("Helvetica-Bold", 16)
        pdf.drawString(52, HEIGHT - 172, section)
        for offset, field in enumerate(fields):
            y = HEIGHT - 205 - 32 * offset
            if offset % 2 == 0:
                pdf.setFillColor(HexColor("#EEF3F7"))
                pdf.rect(52, y - 10, WIDTH - 104, 28, fill=1, stroke=0)
            pdf.setFillColor(INK)
            pdf.setFont("Helvetica", 12)
            pdf.drawString(64, y, field)
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica", 9)
        pdf.drawString(52, 44, "Synthetic procurement example")
        pdf.drawRightString(WIDTH - 52, 44, f"Page {page} of {len(pages)}")
        pdf.showPage()
    pdf.save()


def main():
    write_pdf("tech_spec_v1.pdf", "PR-417 / REV 01", "Equipment technical specification", (
        ("2. Electrical and mechanical requirements", "Application: industrial washdown station", (
            "2.1 Rated power: minimum 5.5 kW.",
            "2.2 Power supply: 380 V / 50 Hz.",
        )),
        ("3. Environmental requirements", "Acceptance criteria for permanent installation", (
            "3.1 Ingress protection: minimum IP65.",
            "3.2 Ambient temperature: -10 to 50 deg C.",
        )),
    ))
    models = (
        ("A", "5.5", "IP65", "-15 to 55"),
        ("B", "7.5", "IP54", "-10 to 50"),
        ("C", "4.0", "IP66", "-20 to 55"),
    )
    write_pdf("vendor_catalog_a.pdf", "CAT-A / REV 02", "Vendor A equipment catalog", [
        (f"Model {model}", "Industrial drive assembly / Declared operating parameters", (
            f"Rated power: {power} kW.",
            f"Ingress protection: {protection}.",
            "Power supply: 380 V / 50 Hz.",
            f"Ambient temperature: {temperature} deg C.",
        ))
        for model, power, protection, temperature in models
    ])
    env = dict(os.environ)
    bundled_node = Path.home() / ".cache" / "codex-runtimes" / "codex-primary-runtime" / "dependencies" / "node"
    if (bundled_node / "node_modules" / "@oai" / "artifact-tool").is_dir():
        env.setdefault("PARTRESOLVER_FIXTURE_DEPENDENCIES", str(bundled_node))
    subprocess.run(["node", str(HERE / "build_selection_sheet.mjs")], check=True, env=env)


if __name__ == "__main__":
    main()
