import { randomUUID } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshots = resolve("../output/playwright");
const occurrence = "OCCV:14a9a04489879fe06e0d";
const principal = "eng:demo";

async function existingDelivery(page: Page) {
  const citation = (await (await page.request.get("/api/evidence", {
    params: { occurrence, version: "issue-B", principal },
  })).json()).result;
  const response = await page.request.post("/api/product/case", { data: {
    text: "料号 495765-0000 位号 100", operation_id: randomUUID(),
    version: "issue-B", configuration: "630451-0200", position: "100", quantity: 1,
    principal_id: principal, confirmed_by: principal, occurrence_id: occurrence,
    evidence_id: citation.evidence_id, document_version_id: citation.document_version_id,
  } });
  const draft = (await response.json()).result;
  expect(draft.status).toBe("REQUEST_DRAFTED");
  const action = { request_id: draft.request.request_id, principal_id: principal };
  expect((await page.request.post("/api/product/request-action", { data: { ...action, action: "approve" } })).ok()).toBe(true);
  const delivery = await page.request.post("/api/product/request-action", {
    data: { ...action, action: "submit", operation_id: randomUUID() },
  });
  expect(delivery.ok()).toBe(true);
  return { caseId: draft.case_id as string, requestId: action.request_id as string, ...(await delivery.json()).result.delivery };
}

test("business queries with real citations and role-gated audit export across browser sessions", async ({ page, browser, baseURL }) => {
  await mkdir(screenshots, { recursive: true });
  const order = await existingDelivery(page);
  await page.goto("/analytics");
  await page.getByRole("button", { name: "查询库存风险" }).click();
  await expect(page.getByText(/模拟库存快照 SYN-INV-01/)).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: "2543086-0000" })).toContainText("库存不足");
  await page.getByLabel("库存问题").fill("库存全部加一");
  await page.getByRole("button", { name: "查询库存风险" }).click();
  await expect(page.getByText("请按示例填写库存阈值、仓库或料号")).toBeVisible();
  await page.getByRole("tab", { name: "工单影响" }).click();
  await page.getByLabel("料号").fill("495765-0000");
  await page.getByRole("button", { name: "查受影响工单" }).click();
  const orderLink = page.getByRole("link", { name: order.work_order_id });
  await expect(orderLink).toBeVisible();
  await expect(orderLink.locator("..").locator("..")).toContainText(order.receipt_id);
  await orderLink.click();
  await expect(page.getByText(order.receipt_id, { exact: true })).toBeVisible();
  await page.goto("/analytics");
  await page.getByRole("tab", { name: "工程变更" }).click();
  await page.getByRole("button", { name: "对比两个版次" }).click();
  await expect(page.getByText(/1514907-0000 · 用量 1/)).toBeVisible();
  await expect(page.getByText(/1514907-0000 · 用量 3/)).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "pr5-engineering-change.png") });
  await page.getByRole("link", { name: "查看 BOM 第 303 页" }).last().click();
  await expect(page.getByRole("img", { name: "原厂 PDF 第 303 页" })).toBeVisible();
  await expect(page.getByTestId("bom-panel").locator("tr.selected-row")).toContainText("1514907-0000");
  await page.screenshot({ path: resolve(screenshots, "pr5-change-bom.png") });

  await page.goto("/audit");
  await expect(page.getByRole("alert")).toContainText("没有权限");
  expect((await page.request.get("/api/product/audit/" + encodeURIComponent(order.caseId), { params: { principal } })).status()).toBe(403);
  const context = await browser.newContext({ baseURL, viewport: { width: 1440, height: 900 } });
  try {
    const audit = await context.newPage();
    await audit.goto("/work-orders/" + encodeURIComponent(order.work_order_id));
    await audit.getByRole("combobox", { name: "演示身份" }).click();
    await audit.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option").filter({ hasText: "审计员" }).click();
    await audit.getByRole("link", { name: "追溯工单审计" }).click();
    await expect(audit.getByLabel("业务编号")).toHaveValue(order.work_order_id);
    await audit.getByRole("link", { name: order.caseId }).click();
    const timeline = audit.getByRole("heading", { name: "业务操作记录" }).locator("../..");
    await expect(timeline.getByText("需求已生成")).toBeVisible();
    await expect(timeline.getByText("审批通过")).toBeVisible();
    await expect(timeline.getByText("投递已送达")).toBeVisible();
    await expect(audit.getByText(order.receipt_id, { exact: false })).toBeVisible();
    await audit.reload();
    await expect(audit.getByText("投递已送达")).toBeVisible();
    await audit.screenshot({ path: resolve(screenshots, "pr5-audit-timeline.png"), fullPage: true });
    const download = audit.waitForEvent("download");
    await audit.getByRole("button", { name: "导出审计摘要" }).click();
    const file = await download;
    const exported = JSON.parse(await readFile((await file.path())!, "utf-8"));
    expect(exported.requests[0].request_id).toBe(order.requestId);
    expect(exported.requests[0].delivery.receipt_id).toBe(order.receipt_id);
    expect(exported.events.map((item: { event_kind: string }) => item.event_kind).slice(-4)).toEqual([
      "request_drafted", "request_approved", "submission_enqueued", "submission_delivered",
    ]);
    expect(JSON.stringify(exported)).not.toMatch(/"payload"|"text_raw"|"arguments"|"pdf_sha256"/);
    expect((await audit.request.get("/api/page?principal=auditor%3Ademo&version=issue-B&page=303")).status()).toBe(403);
  } finally {
    await context.close();
  }
  const legacy = await page.request.get("/legacy/");
  expect(legacy.ok()).toBe(true);
  expect(await legacy.text()).toContain("workOrderImpactLink");
});
