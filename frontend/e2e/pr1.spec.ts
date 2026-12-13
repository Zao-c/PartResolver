import { expect, test, type Page } from "@playwright/test";
import { mkdir } from "node:fs/promises";
import { resolve } from "node:path";

const screenshots = resolve("../output/playwright");
const query = async (page: Page, path: string) => {
  const body = await (await page.request.get(path)).json();
  return body.result ?? body;
};

test("real workbench chat, edition evidence, drawing and draft readback", async ({ page }) => {
  await mkdir(screenshots, { recursive: true });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "工程工作台" })).toBeVisible();
  await expect(page.getByText("已登记文档")).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "pr1-home.png") });
  const before = await query(page, "/api/health");
  expect(before.store_exists).toBe(false);
  await page.getByRole("link", { name: "打开 AI 助手" }).click();
  await page.getByRole("button", { name: /帮我查一下料号 359241/ }).click();
  for (const pos of ["A022.1", "A023.1", "A025.1"]) {
    await expect(page.getByRole("button", { name: new RegExp(pos + " · 装配") })).toBeVisible();
  }
  await page.screenshot({ path: resolve(screenshots, "pr1-assistant.png") });
  await page.getByRole("button", { name: /A022.1 · 装配/ }).click();
  await page.getByRole("link", { name: "打开装配图" }).click();
  await expect(page.getByRole("img", { name: "原厂 PDF 第 468 页" })).toBeVisible();
  await expect(page.getByText("仅位号高亮")).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "pr1-f01.png") });
  await page.getByRole("button", { name: "BOM 469" }).click();
  await expect(page.getByRole("img", { name: "原厂 PDF 第 469 页" })).toBeVisible();
  await page.getByRole("link", { name: "返回助手" }).click();
  await page.getByRole("button", { name: /A023.1 · 装配/ }).click();
  await expect(page.getByRole("link", { name: "BOM 第 471 页" })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("link", { name: "BOM 第 471 页" })).toBeVisible();
  await page.getByPlaceholder("输入料号、位号或维修描述").fill("看BOM");
  await page.getByPlaceholder("输入料号、位号或维修描述").press("Enter");
  await expect(page.getByRole("link", { name: "BOM 第 471 页" })).toHaveCount(2);
  expect((await query(page, "/api/health")).store_exists).toBe(before.store_exists);

  await page.getByPlaceholder("输入料号、位号或维修描述").fill("进料机构更换垫圈 495765-0000 位号 100");
  await page.getByPlaceholder("输入料号、位号或维修描述").press("Enter");
  await page.getByRole("button", { name: "495765-0000 · 位号 100" }).click();
  await expect(page.getByText("495765-0000 · 100", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "打开装配图" }).last().click();
  const image = page.getByRole("img", { name: "原厂 PDF 第 480 页" });
  await expect(image).toBeVisible();
  await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
  await page.getByRole("button", { name: "预览引线" }).click();
  await expect(page.getByText("候选引线", { exact: true })).toBeVisible();
  const geometry = page.getByTestId("geometry-layer");
  await expect(geometry.locator("polyline")).toBeAttached();
  const canvas = page.getByTestId("canvas");
  const small = (await geometry.boundingBox())!;
  await page.getByRole("button", { name: "放大" }).click();
  await expect.poll(async () => (await geometry.boundingBox())!.width).toBeGreaterThan(small.width);
  await expect.poll(async () => {
    const [sheetBounds, overlayBounds] = await Promise.all([image.boundingBox(), geometry.boundingBox()]);
    return Math.abs(sheetBounds!.width - overlayBounds!.width);
  }).toBeLessThan(1);
  await canvas.focus(); await canvas.press("ArrowRight");
  const shifted = (await image.boundingBox())!;
  const bounds = (await canvas.boundingBox())!;
  await page.mouse.move(bounds.x + 25, bounds.y + bounds.height / 2);
  await page.mouse.down();
  await page.mouse.move(bounds.x + 61, bounds.y + bounds.height / 2, { steps: 4 });
  await page.mouse.up();
  await expect.poll(async () => (await image.boundingBox())!.x).toBeGreaterThan(shifted.x + 25);
  await page.getByRole("button", { name: "适合窗口" }).click();
  await page.getByRole("button", { name: "定位位号 100" }).click();
  await expect(page.getByTestId("bom-panel").locator("tr.selected-row")).toContainText("495765-0000");
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: resolve(screenshots, "pr1-drawing.png") });
  await page.getByRole("button", { name: "BOM 481" }).click();
  await expect(geometry).toHaveCount(0);
  await expect(page.getByRole("img", { name: "原厂 PDF 第 481 页" })).toBeVisible();

  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByRole("dialog")).toContainText("BOM 用量 4");
  await page.getByLabel("本次申请数量").fill("1");
  const submitted = page.waitForResponse(res => new URL(res.url()).pathname === "/api/product/case" && res.request().method() === "POST");
  await page.getByRole("button", { name: "确认生成待审批需求" }).click();
  const response = await submitted;
  const result = (await response.json()).result;
  const requestId = result.request.request_id;
  const payload = response.request().postDataJSON();
  await expect(page.getByRole("heading", { name: requestId })).toBeVisible();
  await expect(page.getByText("本次申请 1 件")).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: requestId })).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "pr1-request.png") });
  const duplicates = await Promise.all([1, 2].map(() => page.request.post("/api/product/case", { data: payload })));
  for (const duplicate of duplicates) {
    const replay = (await duplicate.json()).result;
    expect(replay.request.request_id).toBe(requestId);
    expect(replay.revision).toBe(result.revision);
  }
  const changedQuantity = await page.request.post("/api/product/case", { data: { ...payload, quantity: 2 } });
  expect(changedQuantity.status()).toBe(400);
  expect((await changedQuantity.json()).code).toBe("operation_id_conflict");
  const wrongIdentity = await page.request.get("/api/product/requests/" + encodeURIComponent(requestId) + "?principal=tech%3Ademo");
  expect(wrongIdentity.status()).toBe(403);
  const wrongVersion = await page.request.post("/api/product/case", { data: { ...payload, version: "2003" } });
  expect((await wrongVersion.json()).ok).toBe(false);
  const badConfirmation = await page.request.post("/api/product/case", {
    data: { ...payload, principal_id: "tech:demo", confirmed_by: "eng:demo" },
  });
  expect(badConfirmation.status()).toBe(403);
  const auditor = await page.request.get("/api/page?principal=auditor%3Ademo&version=issue-B&page=480");
  expect(auditor.status()).toBe(403);
  const overview = await query(page, "/api/product/overview?principal=eng%3Ademo&version=issue-B");
  expect(overview.pending_count).toBe(1);
  const auditBefore = await query(page, "/api/product/audit/" + encodeURIComponent(result.case_id) + "?principal=auditor%3Ademo");
  expect(auditBefore.case.case_revision).toBe(result.revision);
  expect(auditBefore.observations).toHaveLength(1);
  await page.getByRole("button", { name: "审批通过" }).click();
  await page.getByRole("button", { name: "确认通过" }).click();
  await page.getByRole("button", { name: "模拟提报" }).click();
  const deliveryResponse = page.waitForResponse(res => new URL(res.url()).pathname === "/api/product/request-action" && res.request().method() === "POST");
  await page.getByRole("button", { name: "确认提报" }).click();
  const delivery = (await (await deliveryResponse).json()).result;
  expect(delivery.request.request_id).toBe(requestId);
  await page.getByRole("link", { name: "查看工单回执" }).click();
  await expect(page.getByText(delivery.delivery.receipt_id, { exact: true })).toBeVisible();
  await page.screenshot({ path: resolve(screenshots, "main-p01-receipt.png") });
});

test("narrow desktop and latest drawing context", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  const url = "/drawings/1349775-0101?version=issue-B&configuration=630451-0200&occurrence=OCCV%3A14a9a04489879fe06e0d";
  await page.goto(url);
  await expect(page.getByRole("img", { name: "原厂 PDF 第 480 页" })).toBeVisible();
  const pageSize = await page.evaluate(() => ({ width: innerWidth, document: document.documentElement.scrollWidth }));
  expect(pageSize.document).toBeLessThanOrEqual(pageSize.width);
  let markRequest = () => {};
  let release = () => {};
  const entered = new Promise<void>(resolve => { markRequest = resolve; });
  const hold = new Promise<void>(resolve => { release = resolve; });
  await page.route(/\/api\/leader-preview\?/, async route => {
    markRequest();
    await hold;
    await route.fulfill({ status: 503, json: { ok: false, error: "delayed test failure" } }).catch(() => {});
  });
  await page.getByRole("button", { name: "预览引线" }).click();
  await entered;
  await page.getByRole("combobox", { name: "资料版次" }).click();
  await page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: /^2003$/ }).click({ timeout: 8000 });
  await expect(page).toHaveURL(/version=2003/);
  expect(new URL(page.url()).searchParams.has("occurrence")).toBe(false);
  release();
  await expect(page.getByTestId("geometry-layer")).toHaveCount(0);
  await expect(page.getByText("引线读取失败", { exact: false })).toHaveCount(0);
  await page.goto("/drawings?version=wrong");
  await expect(page.getByText("请选择已登记的资料版次")).toBeVisible();
});
