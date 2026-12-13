// Rebuild the synthetic procurement shortlist using @oai/artifact-tool.
import { createRequire } from "node:module";
import { rm } from "node:fs/promises";
import { resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const dependencyRoot = process.env.PARTRESOLVER_FIXTURE_DEPENDENCIES;
const artifactModule = dependencyRoot
  ? pathToFileURL(createRequire(resolve(dependencyRoot, "fixture.cjs")).resolve("@oai/artifact-tool")).href
  : "@oai/artifact-tool";
const { Workbook, SpreadsheetFile } = await import(artifactModule);

const workbook = Workbook.create();
const sheet = workbook.worksheets.add("Selection");
sheet.getRange("B2").values = [["Equipment selection shortlist"]];
sheet.getRange("B3").values = [["Selection"]];
sheet.getRange("B5:F8").values = [
  ["Model", "Request ID", "Request quantity", "Requesting team", "Review stage"],
  ["A", "PR-417", 2, "Utilities", "Technical review"],
  ["B", "PR-417", 2, "Utilities", "Technical review"],
  ["C", "PR-417", 2, "Utilities", "Technical review"],
];

const font = { name: "Helvetica Neue", size: 10, color: "#17304A" };
sheet.getRange("B2:F8").format.font = font;
sheet.getRange("B2:F8").format.rowHeight = 14;
sheet.getRange("B2:F2").format = {
  font: { ...font, size: 14, bold: true },
  rowHeight: 21,
};
sheet.getRange("B5:F5").format = {
  fill: "#F2F2F2",
  font: { ...font, bold: true },
};
sheet.getRange("A:A").format.columnWidth = 2.83203125;
sheet.getRange("B:B").format.columnWidthPx = 94;
sheet.getRange("C:F").format.columnWidthPx = 137;
sheet.getRange("D6:D8").format.numberFormat = "0";

const xlsx = await SpreadsheetFile.exportXlsx(workbook);
const outputPath = fileURLToPath(new URL("./selection_sheet.xlsx", import.meta.url));
await xlsx.save(outputPath);
await rm(`${outputPath}.inspect.ndjson`, { force: true });
