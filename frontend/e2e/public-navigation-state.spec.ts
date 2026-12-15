import { expect, test, type Page } from "@playwright/test";

const item = {
  document_id: "DOC-1", version_id: "VER-1", title: "Pump manual", edition: "A",
  filename: "pump.pdf", sha256: "demo-sha", page_count: 2, job_id: "JOB-1",
  status: "running", attempts: 1, updated_at: "2026-01-01T00:00:00Z", error_code: null,
};

function gate() {
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { release = resolve; });
  return { waiting, release };
}

async function mockAudit(page: Page) {
  await page.route("**/api/product/audit?*", route => {
    const reference = new URL(route.request().url()).searchParams.get("reference") || "ALL";
    return route.fulfill({ json: { ok: true, result: {
      items: [{ case_id: reference, status: "NEW", case_revision: 1, updated_at: item.updated_at }],
      total: 1, page: 1, page_size: 20,
    } } });
  });
}

test("audit navigation keeps the form and results aligned with browser history", async ({ page }) => {
  await mockAudit(page);
  await page.goto("/audit?reference=CASE-A");
  const input = page.getByLabel("业务编号");
  await expect(input).toHaveValue("CASE-A");
  await expect(page.getByRole("link", { name: "CASE-A", exact: true })).toBeVisible();
  await input.fill("CASE-B");
  await page.getByRole("button", { name: "查询审计" }).click();
  await expect(page).toHaveURL(/reference=CASE-B/);
  await expect(page.getByRole("link", { name: "CASE-B", exact: true })).toBeVisible();

  await page.goBack();
  await expect(input).toHaveValue("CASE-A");
  await expect(page.getByRole("link", { name: "CASE-A", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "CASE-B", exact: true })).toHaveCount(0);
  await page.goForward();
  await expect(input).toHaveValue("CASE-B");
  await expect(page.getByRole("link", { name: "CASE-B", exact: true })).toBeVisible();
});

test("document polling keeps the current list visible during same-scope refresh", async ({ page }) => {
  const refresh = gate();
  let requests = 0;
  await page.route("**/api/product/documents?*", async route => {
    const count = ++requests;
    if (count > 1) await refresh.waiting;
    await route.fulfill({ json: { ok: true, result: {
      items: [{ ...item, status: count === 1 ? "running" : "succeeded" }], total: 1,
    } } });
  });
  try {
    await page.goto("/documents");
    const row = page.getByRole("row").filter({ hasText: item.title });
    await expect(row).toContainText("解析中");
    await expect(page.getByText("正在更新业务数据…", { exact: true })).toBeVisible();
    await expect(row).toContainText("解析中");
    refresh.release();
    await expect(row).toContainText("待人工核对");
    await expect(page.getByText("正在更新业务数据…", { exact: true })).toHaveCount(0);
  } finally { refresh.release(); }
});

test("document polling keeps detail and page selection during refresh", async ({ page }) => {
  const refresh = gate();
  let requests = 0;
  await page.route("**/api/product/documents/DOC-1/versions/VER-1?*", async route => {
    const count = ++requests;
    if (count > 1) await refresh.waiting;
    const version = { ...item, status: count === 1 ? "running" : "succeeded" };
    await route.fulfill({ json: { ok: true, result: { ...version, versions: [version], result: null } } });
  });
  // This test isolates the detail state; rendering original PDFs has its own acceptance tests.
  await page.route("**/api/product/documents/DOC-1/versions/VER-1/pdf?*", route =>
    route.fulfill({ status: 404, body: "" }));
  try {
    await page.goto("/documents/DOC-1/versions/VER-1");
    await page.getByRole("button", { name: "下一页" }).click();
    await expect(page.getByText("2 / 2", { exact: true })).toBeVisible();
    await expect(page.getByText("正在更新业务数据…", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "PDF 原文" })).toBeVisible();
    await expect(page.getByText("2 / 2", { exact: true })).toBeVisible();
    refresh.release();
    await expect(page.getByText("待人工核对", { exact: true })).toBeVisible();
    await expect(page.getByText("2 / 2", { exact: true })).toBeVisible();
  } finally { refresh.release(); }
});

test("document polling hides previous scope when a new search starts", async ({ page }) => {
  const next = gate();
  await page.route("**/api/product/documents?*", async route => {
    const q = new URL(route.request().url()).searchParams.get("q");
    if (q) await next.waiting;
    await route.fulfill({ json: { ok: true, result: {
      items: [{ ...item, title: q ? "Valve manual" : item.title, status: "succeeded" }], total: 1,
    } } });
  });
  try {
    await page.goto("/documents");
    await expect(page.getByRole("link", { name: item.title })).toBeVisible();
    await page.getByRole("textbox", { name: "搜索导入文档" }).fill("Valve");
    await expect(page.getByRole("link", { name: item.title })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Valve manual" })).toHaveCount(0);
    next.release();
    await expect(page.getByRole("link", { name: "Valve manual" })).toBeVisible();
  } finally { next.release(); }
});
