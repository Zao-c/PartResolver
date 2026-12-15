import { expect, test } from "@playwright/test";
import { join } from "node:path";
import { mkdir } from "node:fs/promises";

test("audits original synthetic catalogue over real HTTP and opens PDF evidence", async ({ page }) => {
  test.skip(process.env.PR_AUDIT_CATALOGUE !== "synthetic", "requires generated synthetic audit bundle");
  await page.goto("/cross-document-audit");
  await expect(page.getByText("原创合成工业资料 · 仅用于演示与测试")).toBeVisible();
  const selector = page.getByLabel("审查范围（目录 / 当前版次 / 配置）");
  await expect(selector.locator("option")).toHaveCount(4);
  await selector.selectOption({ label: "SYN-PUMP / B / PUMP-STD" });
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === "/api/audit/excel-bom" && r.request().method() === "POST"),
    page.getByRole("button", { name: /加载演示料表/ }).click(),
  ]);
  expect(response.ok()).toBeTruthy();
  const { result } = await response.json();
  expect(result.coverage.status).toBe("COMPLETE");
  expect(result.summary.total_rows).toBe(400);
  expect(result.summary.issue_count).toBe(40);
  await expect(page.getByText("完整审查", { exact: true })).toBeVisible();
  const evidence = page.getByRole("link", { name: "打开合成 PDF 依据" }).first();
  await expect(evidence).toBeVisible();
  const href = await evidence.getAttribute("href");
  expect(href).toContain("/api/audit/demo-document?version=SYN-PUMP-B");
  const pdf = await page.request.get(new URL(href!, page.url()).toString().split("#")[0]);
  expect(pdf.ok()).toBeTruthy();
  expect(pdf.headers()["content-type"]).toContain("application/pdf");
  expect((await pdf.body()).subarray(0, 5).toString()).toBe("%PDF-");
  const directory = process.env.P4_SCREENSHOT_DIR;
  if (directory) {
    await mkdir(directory, { recursive: true });
    await evidence.scrollIntoViewIfNeeded();
    await page.screenshot({ path: join(directory, "synthetic-audit.png"), fullPage: false });
  }
});
