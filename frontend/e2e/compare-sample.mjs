// Compare the authored page-2 fixture against PDF.js and the saved product result.
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { getDocument } from "pdfjs-dist/legacy/build/pdf.mjs";

const [fixture, productJson, edition] = process.argv.slice(2);
if (!fixture || !productJson || !["A", "B"].includes(edition)) {
  throw new Error("Usage: node e2e/compare-sample.mjs <sample.pdf> <saved-version.json> <A|B>");
}
const expected = [
  ["010", "555010-0001", edition === "A" ? 2 : 3, "BRACKET"],
  ["020", "555020-0001", 4, "WASHER"],
  ["030", "555030-0001", 1, "SEAL"],
  ["040", "555040-0001", null, "COVER"],
];
const product = JSON.parse(await readFile(productJson, "utf8")).result.rows;
const productRows = product.filter(row => row.pdf_page === 2)
  .map(row => [row.position, row.part_number, row.quantity, row.description]);
const pdf = await getDocument({
  data: new Uint8Array(await readFile(fixture)),
  isEvalSupported: false,
  standardFontDataUrl: resolve("node_modules/pdfjs-dist/standard_fonts").replaceAll("\\", "/") + "/",
}).promise;
let referenceRows;
try {
  const page = await pdf.getPage(2);
  const items = (await page.getTextContent()).items.filter(item => item.str?.trim());
  const labels = ["Pos", "Part No", "UN Qty", "Description"];
  const headers = labels.map(label => items.find(item => item.str === label));
  if (headers.some(item => !item)) throw new Error("Fixture headers missing");
  const grouped = new Map();
  for (const item of items.filter(item => item.transform[5] < headers[0].transform[5])) {
    const [x, y] = item.transform.slice(4);
    const column = headers.findLastIndex(header => x >= header.transform[4] - 1);
    if (column < 0) continue;
    const key = Math.round(y);
    if (!grouped.has(key)) grouped.set(key, ["", "", "", ""]);
    grouped.get(key)[column] += item.str;
  }
  referenceRows = [...grouped.entries()].sort(([a], [b]) => b - a).map(([, row]) => [
    row[0], row[1], row[2] === "" ? null : Number(row[2]), row[3],
  ]);
} finally { await pdf.destroy(); }

function score(rows) {
  const index = new Map(rows.map(row => [row[0], row]));
  const positions = new Set(expected.map(row => row[0]));
  return {
    rows: rows.length,
    missing: expected.filter(row => !index.has(row[0])).length,
    extra: rows.length - [...index.keys()].filter(position => positions.has(position)).length,
    wrongCells: expected.filter(row => index.has(row[0])).reduce((total, row) =>
      total + row.filter((value, column) => index.get(row[0])[column] !== value).length, 0),
  };
}
const results = { edition, expected: expected.length, product: score(productRows), pdfjs: score(referenceRows) };
console.log(JSON.stringify(results));
if ([results.product, results.pdfjs].some(result => result.missing || result.extra || result.wrongCells)) {
  process.exitCode = 1;
}
