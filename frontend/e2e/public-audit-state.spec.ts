import { expect, test, type Page } from "@playwright/test";

const scopeA = { document_id: "catalogue-a", document_version_id: "a-v2", issue: "B", configuration_id: "config-a" };
const scopeB = { document_id: "catalogue-b", document_version_id: "b-v2", issue: "B", configuration_id: "config-b" };

async function mockScopes(page: Page, scopes = [scopeA]) {
  await page.route(/\/api\/audit\/scopes(?:\?|$)/, route => route.fulfill({
    json: { ok: true, result: { source_id: "SYN:TEST", scopes } },
  }));
}

// Isolate the UI request lifecycle from the licensed catalogue.
test("audit result belongs to its completed request", async ({ page }) => {
  await mockScopes(page);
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
  await mockScopes(page);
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


test("audit result belongs to the explicitly selected catalogue scope", async ({ page }) => {
  await mockScopes(page, [scopeA, scopeB]);
  let submitted: unknown;
  await page.route(/\/api\/audit\/excel-bom(?:\?|$)/, async route => {
    submitted = route.request().postDataJSON().scope;
    await route.fulfill({ json: { ok: true, result: {
      workbook: { name: "scoped.xlsx", sheets: [{ sheet: "Sheet1" }] },
      summary: { total_rows: 1, issue_count: 0, trace_complete: 0, trace_absent: 0, elapsed_ms: 1 },
      coverage: { status: "COMPLETE", reasons: [], review_ready: true, rows_scanned: 1,
        rows_audited: 1, skipped_rows: 0, row_limit: 5000, sheets_examined: 1, sheets_total: 1 },
      scope: { ...scopeB, source_id: "SYN:TEST", versions_checked: ["b-v2"] }, issues: [],
    } } });
  });
  await page.goto("/cross-document-audit");
  const selector = page.getByLabel("审查范围（目录 / 当前版次 / 配置）");
  await expect(selector.locator("option")).toHaveCount(3);
  const submit = page.getByRole("button", { name: /加载演示料表/ });
  await expect(submit).toBeDisabled();
  await selector.selectOption({ label: "catalogue-b / B / config-b" });
  await submit.click();
  await expect(page.getByText("报告审查范围：catalogue-b / B / config-b · 来源 SYN:TEST")).toBeVisible();
  expect(submitted).toEqual({ document_id: "catalogue-b", document_version_id: "b-v2", configuration_id: "config-b" });
  await selector.selectOption({ label: "catalogue-a / B / config-a" });
  await expect(page.getByText("当前选择已变更，上方为此前范围的报告，请重新提交审查。")).toBeVisible();
});


// Exercise transport failures through the actual shared API client and UI.
for (const failure of ["html", "empty", "null", "array", "missing-ok", "network"] as const) {
  test(`audit result belongs to a valid response after ${failure} failure`, async ({ page }) => {
    let attempt = 0;
    await page.route(/\\/api\\/audit\\/scopes(?:\\?|$)/, async route => {
      if (++attempt > 1) {
        await route.fulfill({ json: { ok: true, result: { source_id: "SYN:TEST", scopes: [scopeA] } } });
        return;
      }
      switch (failure) {
        case "html":
          await route.fulfill({ status: 502, contentType: "text/html", body: "<h1>upstream error</h1>" });
          break;
        case "empty":
          await route.fulfill({ status: 503, body: "" });
          break;
        case "null":
          await route.fulfill({ contentType: "application/json", body: "null" });
          break;
        case "array":
          await route.fulfill({ json: [] });
          break;
        case "missing-ok":
          await route.fulfill({ json: { result: { scopes: [scopeA] } } });
          break;
        case "network":
          await route.abort("failed");
          break;
      }
    });
    await page.goto("/cross-document-audit");
    const expected = failure === "network" ? "服务连接失败，请检查后端连接"
      : `服务返回异常响应（HTTP ${failure === "html" ? 502 : failure === "empty" ? 503 : 200}），请检查后端服务`;
    await expect(page.getByText(expected, { exact: true })).toBeVisible();
    const submit = page.getByRole("button", { name: /加载演示料表/ });
    await expect(submit).toBeDisabled();
    await page.getByRole("button", { name: "重试范围检查" }).click();
    await expect(submit).toBeEnabled();
    await expect(page.getByText(expected, { exact: true })).toHaveCount(0);
    expect(attempt).toBe(2);
  });
}
