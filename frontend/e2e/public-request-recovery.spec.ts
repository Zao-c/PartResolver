import { expect, test, type Page } from "@playwright/test";

const id = "REQ-RECOVERY";
const updated = "2026-01-01T00:00:00Z";
const detail = (status: string) => ({
  request: { request_id: id, status, requested_by: "eng:demo", updated_at: updated },
  lines: [], approval: status === "DRAFT" ? null :
    { approval_id: "APP-1", decision: "approved", approved_by: "eng:demo", approved_at: updated },
  delivery: status === "DELIVERED" ? {
    work_order_id: "WO-1", receipt_id: "RCPT-1", part_number: "PART-1",
    quantity: 2, created_at: updated, received_at: updated, synthetic: true,
  } : null,
});

async function mockRequest(page: Page, status: () => string) {
  await page.route("**/api/product/requests/" + id + "?*", route =>
    route.fulfill({ json: { ok: true, result: detail(status()) } }));
}

test("request action recovery reads committed approval after a lost response", async ({ page }) => {
  let status = "DRAFT";
  let writes = 0;
  await mockRequest(page, () => status);
  await page.route("**/api/product/request-action?*", route => {
    writes++;
    expect(route.request().postDataJSON().action).toBe("approve");
    status = "APPROVED";
    return route.abort("failed");
  });
  await page.goto("/requests/" + id);
  await page.getByRole("button", { name: "审批通过" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "确认通过" }).click();
  await expect(dialog.getByText("连接中断，请核对本次操作结果")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "确认通过" })).toBeDisabled();
  await dialog.getByRole("button", { name: "核对最新状态" }).click();
  await expect(page.getByText("已核对最新申请状态：已审批")).toBeVisible();
  await expect(page.getByRole("button", { name: "模拟提报" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "审批通过" })).toHaveCount(0);
  expect(writes).toBe(1);
});

test("request action recovery reuses the operation ID after readback and explicit retry", async ({ page }) => {
  let status = "APPROVED";
  const operations: string[] = [];
  await mockRequest(page, () => status);
  await page.route("**/api/product/request-action?*", route => {
    const body = route.request().postDataJSON();
    expect(body.action).toBe("submit");
    operations.push(body.operation_id);
    if (operations.length === 1) return route.abort("failed");
    status = "DELIVERED";
    return route.fulfill({ json: { ok: true, result: detail(status) } });
  });
  await page.goto("/requests/" + id);
  await page.getByRole("button", { name: "模拟提报" }).click();
  await page.getByRole("button", { name: "确认提报" }).click();
  await page.getByRole("button", { name: "核对最新状态" }).click();
  await expect(page.getByText("已核对最新申请状态：已审批")).toBeVisible();
  expect(operations).toHaveLength(1);
  await page.getByRole("button", { name: "模拟提报" }).click();
  await page.getByRole("button", { name: "确认提报" }).click();
  await expect(page.getByRole("link", { name: "查看工单回执" })).toBeVisible();
  expect(operations).toHaveLength(2);
  expect(operations[0]).toBeTruthy();
  expect(operations[1]).toBe(operations[0]);
});

test("request action recovery locks rejection reason while a decision is pending", async ({ page }) => {
  let status = "DRAFT";
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await mockRequest(page, () => status);
  await page.route("**/api/product/request-action?*", async route => {
    expect(route.request().postDataJSON()).toMatchObject({ action: "reject", reason: "证据需要复核" });
    await pending;
    status = "REJECTED";
    await route.fulfill({ json: { ok: true, result: detail(status) } });
  });
  try {
    await page.goto("/requests/" + id);
    await page.getByRole("button", { name: "驳回申请" }).click();
    const dialog = page.getByRole("dialog");
    const reason = dialog.getByLabel(/驳回原因/);
    const confirm = dialog.getByRole("button", { name: "确认驳回" });
    await expect(confirm).toBeDisabled();
    await reason.fill("证据需要复核");
    await confirm.click();
    await expect(reason).toBeDisabled();
    await expect(confirm).toBeDisabled();
    release();
    await expect(page.getByText("已驳回", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "驳回申请" })).toHaveCount(0);
  } finally { release(); }
});
