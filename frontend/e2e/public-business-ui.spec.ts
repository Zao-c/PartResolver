import { expect, test } from "@playwright/test";

test("business UI displays consistent terminal request statuses in queue and audit", async ({ page }) => {
  const updated = "2026-01-01T00:00:00Z";
  const requests = [
    { request_id: "REQ-W", status: "WITHDRAWN", updated_at: updated, lines: [] },
    { request_id: "REQ-R", status: "REJECTED", updated_at: updated, lines: [] },
  ];
  await page.route("**/api/product/requests?*", route => route.fulfill({ json: {
    ok: true, result: { items: requests, total: 2, page: 1, page_size: 20 },
  } }));
  await page.route("**/api/product/audit/CASE-1?*", route => route.fulfill({ json: {
    ok: true, result: { found: true, case: { case_id: "CASE-1", status: "REQUEST_DRAFTED", case_revision: 1, updated_at: updated },
      requests, observations: [], events: [] },
  } }));
  await page.goto("/work-orders");
  const withdrawn = page.getByText("已撤回", { exact: true });
  const rejected = page.getByText("已驳回", { exact: true });
  await expect(withdrawn).toBeVisible();
  await expect(rejected).toBeVisible();
  const colors = await Promise.all([withdrawn, rejected].map(tag => tag.evaluate(el => getComputedStyle(el).color)));
  await page.goto("/audit/CASE-1");
  await expect(withdrawn).toBeVisible();
  await expect(rejected).toBeVisible();
  expect(await Promise.all([withdrawn, rejected].map(tag => tag.evaluate(el => getComputedStyle(el).color)))).toEqual(colors);
});

test("business UI supports keyboard skip link and responsive navigation captions", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await page.keyboard.press("Tab");
  const skip = page.getByRole("link", { name: "跳至主要内容" });
  await expect(skip).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("main")).toBeFocused();

  const menuButton = page.getByRole("button", { name: "打开导航" });
  await menuButton.click();
  const drawerAudit = page.locator(".parts-sheet").getByRole("navigation", { name: "产品导航" }).getByRole("link", { name: "审计中心" });
  await expect(drawerAudit).toBeVisible();
  await drawerAudit.focus();
  await expect(drawerAudit).toBeInViewport({ ratio: 0.95 });
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/audit$/);

  await page.setViewportSize({ width: 768, height: 844 });
  const railAudit = page.locator(".sidebar").getByRole("navigation", { name: "产品导航" }).getByRole("link", { name: "审计中心" });
  await expect(railAudit).toHaveAttribute("aria-current", "page");
  await expect(railAudit.locator(".nav-caption")).toBeVisible();

  await page.setViewportSize({ width: 1280, height: 800 });
  await expect(railAudit.locator(".nav-caption")).toBeHidden();
  await expect(railAudit).toBeVisible();
});
