import { expect, test, type Page } from "@playwright/test";

const configuration = "630451-0200";
const assembly = "ASM-1";
const first = {
  document_id: "DOC-1", document_version_id: "VER-1", assembly_number: assembly,
  occurrence_id: "OCC-1", evidence_id: "EV-1", part_number: "PART-1",
  bom_position: "10", pdf_page: 2, quantity: 4, description: "Washer",
  pdf_sha256: "sha-1", version_sha: "sha-1",
};
const second = { ...first, occurrence_id: "OCC-2", evidence_id: "EV-2",
  part_number: "PART-2", bom_position: "20" };

async function mockCatalogue(page: Page) {
  await page.route("**/api/product/catalogue?*", route => route.fulfill({ json: {
    ok: true, result: { document_version_id: "VER-1", configurations: [configuration],
      assemblies: [{ assembly_number: assembly, rows: 2 }] },
  } }));
  await page.route("**/api/product/assembly-links?*", route => route.fulfill({
    json: { ok: true, result: { links: [] } },
  }));
  await page.route("**/api/product/bom?*", route => route.fulfill({ json: {
    ok: true, result: { lines: [first, second], document_version_id: "VER-1", row_count: 2 },
  } }));
  await page.route("**/api/drawing?*", route => route.fulfill({ json: {
    ok: true, result: { assembly_number: assembly, found: false, verification: "pending", candidates: [] },
  } }));
}

test("evidence selection rejects a different occurrence even when other citation fields match", async ({ page }) => {
  await mockCatalogue(page);
  await page.route("**/api/search?*", route => route.fulfill({ json: {
    ok: true, result: { status: "answer", candidates: [first] },
  } }));
  await page.route("**/api/evidence?*", route => route.fulfill({ json: {
    ok: true, result: { ...first, occurrence_id: "OCC-WRONG" },
  } }));
  await page.goto("/assistant");
  await page.getByRole("button", { name: /帮我查一下料号/ }).click();
  await page.getByRole("button", { name: "PART-1 · 位号 10" }).click();
  await expect(page.getByText("当前版次与物料证据不一致，请重新查询。")).toBeVisible();
  await expect(page).toHaveURL(/\/assistant\//);
  await expect(page.getByRole("link", { name: "打开装配图" })).toHaveCount(0);
});

test("draft quantity belongs to the selected BOM row", async ({ page }) => {
  await mockCatalogue(page);
  await page.route("**/api/evidence?*", route => route.fulfill({ json: {
    ok: true, result: new URL(route.request().url()).searchParams.get("occurrence") === first.occurrence_id ? first : second,
  } }));
  await page.goto("/drawings/ASM-1?version=issue-B&configuration=" + configuration + "&occurrence=OCC-1&draft=7");
  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByLabel("本次申请数量")).toHaveValue("7");
  const dialog = page.getByRole("dialog", { name: "确认备件申请" });
  await dialog.getByRole("button", { name: /^取\s*消$/ }).click();
  await expect(dialog).toBeHidden();
  await page.getByTestId("bom-panel").getByRole("button", { name: "20", exact: true }).click();
  await expect(page).toHaveURL(/occurrence=OCC-2/);
  await expect(page).not.toHaveURL(/draft=/);
  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByRole("dialog")).toContainText("PART-2 · 位号 20");
  await expect(page.getByLabel("本次申请数量")).toHaveValue("1");
});
