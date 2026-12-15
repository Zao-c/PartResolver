import { expect, test } from "@playwright/test";

// A tiny original PDF fixture with a valid cross-reference table. No licensed corpus.
function makePdf() {
  const stream = "BT /F1 12 Tf 20 160 Td (PART-1) Tj ET\n";
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    "<< /Length " + Buffer.byteLength(stream) + " >>\nstream\n" + stream + "endstream",
  ];
  let pdf = "%PDF-1.4\n";
  const offsets = [0];
  for (const [index, object] of objects.entries()) {
    offsets.push(Buffer.byteLength(pdf));
    pdf += (index + 1) + " 0 obj\n" + object + "\nendobj\n";
  }
  const xref = Buffer.byteLength(pdf);
  pdf += "xref\n0 " + offsets.length + "\n0000000000 65535 f \n";
  pdf += offsets.slice(1).map(offset => String(offset).padStart(10, "0") + " 00000 n \n").join("");
  pdf += "trailer\n<< /Size " + offsets.length + " /Root 1 0 R >>\nstartxref\n" + xref + "\n%%EOF\n";
  return Buffer.from(pdf);
}

const item = {
  document_id: "DOC-PDF", version_id: "VER-PDF", title: "Original manual", edition: "A",
  filename: "original.pdf", sha256: "test-sha", page_count: 1, job_id: "JOB-PDF",
  status: "succeeded", attempts: 1, updated_at: "2026-01-01T00:00:00Z", error_code: null,
};

test("PDF viewer loads its renderer on demand and recovers original page without changing selection", async ({ page }) => {
  const rendererRequests: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (/\/(pdf-viewer[-.]|pdf\.worker)/.test(path)) rendererRequests.push(path);
  });
  await page.route("**/api/product/documents?*", route => route.fulfill({ json: {
    ok: true, result: { items: [item], total: 1 },
  } }));
  await page.route("**/api/product/documents/DOC-PDF/versions/VER-PDF?*", route => route.fulfill({ json: {
    ok: true, result: { ...item, versions: [item], result: {
      pages: [{ page: 1, status: "parsed", rows: 1, rotation: 0, width: 200, height: 200 }],
      rows: [{ row_id: "ROW-1", position: "10", part_number: "PART-1", quantity: 2,
        description: "Washer", pdf_page: 1, pdf_sha256: item.sha256, row_bbox: [20, 25, 100, 50] }],
    } },
  } }));
  let reads = 0;
  await page.route("**/api/product/documents/DOC-PDF/versions/VER-PDF/pdf?*", route => {
    reads++;
    return reads === 1 ? route.fulfill({ status: 503, body: "" })
      : route.fulfill({ status: 200, contentType: "application/pdf", body: makePdf() });
  });
  await page.goto("/documents");
  await expect(page.getByRole("link", { name: item.title })).toBeVisible();
  expect(rendererRequests).toEqual([]);
  await page.getByRole("link", { name: item.title }).click();
  await expect(page.getByRole("button", { name: "重试原页" })).toBeVisible();
  expect(rendererRequests.some(path => path.includes("pdf-viewer"))).toBe(true);
  await page.getByRole("button", { name: "第 1 页" }).click();
  await expect(page.getByTestId("imported-bom-box")).toHaveCount(0);
  await page.getByRole("button", { name: "重试原页" }).click();
  await expect(page.locator(".react-pdf__Page__canvas")).toBeVisible();
  await expect(page.getByTestId("imported-bom-box")).toBeVisible();
  await expect(page.locator(".react-pdf__Page__textContent")).toContainText("PART-1");
  await expect(page.getByText("位号 10 · 原文行框")).toBeVisible();
  expect(reads).toBeGreaterThanOrEqual(2);
});
