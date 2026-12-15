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
        coverage: { status: "COMPLETE", reasons: [], review_ready: true, rows_scanned: 1,
          rows_audited: 1, skipped_rows: 0, row_limit: 5000, sheets_examined: 1, sheets_total: 1 },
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


test("audit result belongs to a partial coverage report", async ({ page }) => {
  await page.route(/\/api\/audit\/excel-bom(?:\?|$)/, route => route.fulfill({ json: { ok: true, result: {
    workbook: { name: "partial.xlsx", sheets: [{ sheet: "Sheet1" }] },
    summary: { total_rows: 1, issue_count: 0, trace_complete: 0, trace_absent: 0, elapsed_ms: 1 },
    coverage: { status: "PARTIAL", reasons: ["row_limit_reached"], review_ready: false,
      rows_scanned: 1, rows_audited: 1, skipped_rows: 0, row_limit: 1, sheets_examined: 1, sheets_total: 2 },
    issues: [],
  } } }));
  await page.goto("/cross-document-audit");
  await page.getByRole("button", { name: /加载演示料表/ }).click();
  await expect(page.getByText("部分审查", { exact: true })).toBeVisible();
  await expect(page.getByText("达到行数上限，请拆分工作簿后继续审查")).toBeVisible();
  await expect(page.getByText("请完成输入核对后重新生成完整审查报告。")).toBeVisible();
  await expect(page.getByText("完整审查范围内未发现规则异常。")).toHaveCount(0);
});
