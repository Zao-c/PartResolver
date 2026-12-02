import { mkdir } from "node:fs/promises";
import { resolve } from "node:path";
import { test, expect } from "@playwright/test";

const screenshots = resolve("../output/playwright");
const scope = "?version=issue-B&configuration=630451-0200";
const duplicate = "/drawings/2562326-0100" + scope;
test.use({ actionTimeout: 20000 });
const originalPage = expect.configure({ timeout: 20000 });

test("opens real nested assembly evidence, checks a batch and inspects an alternate original page", async ({ page }) => {
  await mkdir(screenshots, { recursive: true });
  await page.goto("/drawings/2562331-0100" + scope);
  const tree = page.getByRole("region", { name: "当前装配层级" });
  await tree.locator("summary").filter({ hasText: /1349775-0101.*A051/ }).click();
  await tree.locator("summary").filter({ hasText: /1369440-0100.*010/ }).click();
  await expect(tree.getByRole("button", { name: "BOM 第 481 页 · 010" })).toBeVisible();
  await tree.getByRole("button", { name: "BOM 第 477 页 · A051" }).click();
  await originalPage(page.getByRole("img", { name: "原厂 PDF 第 477 页" })).toBeVisible();
  const selectedRow = page.getByTestId("bom-panel").locator("tr.selected-row");
  await expect(selectedRow).toContainText("1349775-0101");
  await expect(page.getByTestId("bom-panel").getByRole("button", { name: "Page 2" })).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "pr3-assembly-evidence.png") });
  await selectedRow.screenshot({ path: resolve(screenshots, "pr3-bom-selected-row.png") });
  await page.goto(duplicate);
  await originalPage(page.getByRole("img", { name: "原厂 PDF 第 462 页" })).toBeVisible();
  await page.getByRole("textbox", { name: "搜索装配" }).fill("2562326");
  await page.getByRole("button", { name: "批量查页" }).click();
  const modal = page.getByRole("dialog", { name: "批量查页" });
  await modal.getByRole("button", { name: "核对图页" }).click();
  await originalPage(modal.getByText("等效重复图面 · 图页 462、464 · BOM 463")).toBeVisible();
  await modal.getByRole("button", { name: "2562326-0100", exact: true }).click();
  await page.getByRole("button", { name: "核对第 464 页" }).click();
  const alternate = page.getByRole("img", { name: "原厂 PDF 第 464 页" });
  await originalPage.poll(() => alternate.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
  await expect(page.getByText("候选原页 · 仅供核对")).toBeVisible();
  await expect(page.getByTestId("geometry-layer")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "预览引线" })).toHaveCount(0);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: resolve(screenshots, "pr3-duplicate-sheets.png") });
  await page.goto("/drawings/1296877-0100" + scope);
  await originalPage(page.getByText("无法唯一核验该图面，请回查证据并人工核对。")).toBeVisible();
  await page.getByRole("button", { name: "BOM 537" }).click();
  const bomOnly = page.getByRole("img", { name: "原厂 PDF 第 537 页" });
  await originalPage.poll(() => bomOnly.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
  await expect(page.getByRole("region", { name: "当前装配层级" })).toBeVisible();
  await expect(page.getByTestId("geometry-layer")).toHaveCount(0);
  await page.screenshot({ path: resolve(screenshots, "pr3-bom-only.png") });
});

test("different sheets require a manual choice and preserve the BOM fallback", async ({ page }) => {
  // Simulate only the page verdict. The candidate and BOM images come from the real render endpoint.
  await page.route("**/api/drawing?*", async route => {
    const response = await route.fetch();
    const body = await response.json();
    Object.assign(body.result, {
      found: false, verification: "pending", drawing_pdf_page: null,
      disambiguation: { kind: "different_sheets", candidates: [462, 464] },
    });
    await route.fulfill({ response, json: body });
  });
  await page.goto(duplicate + "&candidate=400");
  await originalPage(page.getByText("不同图面，待人工核对")).toBeVisible();
  await expect(page.getByRole("img", { name: /原厂 PDF 第/ })).toHaveCount(0);
  await page.getByRole("button", { name: "BOM 463" }).click();
  await expect(page.getByRole("img", { name: "原厂 PDF 第 463 页" })).toBeVisible();
  await page.getByRole("button", { name: "核对第 462 页" }).click();
  await expect(page.getByRole("img", { name: "原厂 PDF 第 462 页" })).toBeVisible();
  await expect(page.getByTestId("geometry-layer")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "装配图 —" })).toBeVisible();
});
