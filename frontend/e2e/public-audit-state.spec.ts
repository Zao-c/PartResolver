import { expect, test } from "@playwright/test";

// Isolate the UI request lifecycle from the licensed catalogue.
test("audit result belongs to its completed request", async ({ page }) => {
  let count = 0;
  await page.route(/\/api\/audit\/excel-bom(?:\?|$)/, async route => {
    count += 1;
    if (count === 1) {
      await route.fulfill({ json: { ok: true, result: {
        workbook: { name: "first.xlsx", sheets: [{ sheet: "Sheet1" }] },
        summary: { total_rows: 1, issue_count: 0, trace_complete: 0, trace_absent: 0, elapsed_ms: 1 },
        issues: [],
      } } });
    } else {
      await route.fulfill({ status: 503, json: { ok: false, code: "catalogue_unavailable", error: "证据库需要配置" } });
    }
  });
  await page.goto("/cross-document-audit");
  const submit = page.getByRole("button", { name: /加载演示料表/ });
  await submit.click();
  await expect(page.getByText("first.xlsx", { exact: true })).toBeVisible();
  await submit.click();
  await expect(page.getByText("证据库需要配置", { exact: true })).toBeVisible();
  await expect(page.getByText("first.xlsx", { exact: true })).toHaveCount(0);
  await expect(page.getByText("当前任务未完成，请重试以生成本次审查报告。")).toBeVisible();
});
