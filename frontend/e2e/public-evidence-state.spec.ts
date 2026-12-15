import { expect, test, type Page } from "@playwright/test";

const configuration = "630451-0200";
const assembly = "ASM-1";
const first = {
  document_id: "DOC-1", document_version_id: "VER-1", assembly_number: assembly,
  occurrence_id: "OCC-1", evidence_id: "EV-1", part_number: "PART-1",
  bom_position: "10", pdf_page: 2, quantity: 4, description: "Washer",
  pdf_sha256: "sha-1", version_sha: "sha-1",
};
const second = { ...first, occurrence_id: "OCC-2", evidence_id: "EV-2",
  part_number: "PART-2", bom_position: "20" };

async function mockCatalogue(page: Page) {
  await page.route("**/api/product/catalogue?*", route => route.fulfill({ json: {
    ok: true, result: { document_version_id: "VER-1", configurations: [configuration],
      assemblies: [{ assembly_number: assembly, rows: 2 }] },
  } }));
  await page.route("**/api/product/assembly-links?*", route => route.fulfill({
    json: { ok: true, result: { links: [] } },
  }));
  await page.route("**/api/product/bom?*", route => route.fulfill({ json: {
    ok: true, result: { lines: [first, second], document_version_id: "VER-1", row_count: 2 },
  } }));
  await page.route("**/api/drawing?*", route => route.fulfill({ json: {
    ok: true, result: { assembly_number: assembly, found: false, verification: "pending", candidates: [] },
  } }));
}

test("evidence selection rejects a different occurrence even when other citation fields match", async ({ page }) => {
  await mockCatalogue(page);
  await page.route("**/api/search?*", route => route.fulfill({ json: {
    ok: true, result: { status: "answer", candidates: [first] },
  } }));
  await page.route("**/api/evidence?*", route => route.fulfill({ json: {
    ok: true, result: { ...first, occurrence_id: "OCC-WRONG" },
  } }));
  await page.goto("/assistant");
  await page.getByRole("button", { name: /帮我查一下料号/ }).click();
  await page.getByRole("button", { name: "PART-1 · 位号 10" }).click();
  await expect(page.getByText("当前版次与物料证据不一致，请重新查询。")).toBeVisible();
  await expect(page).toHaveURL(/\/assistant\//);
  await expect(page.getByRole("link", { name: "打开装配图" })).toHaveCount(0);
});

test("draft quantity belongs to the selected BOM row", async ({ page }) => {
  await mockCatalogue(page);
  await page.route("**/api/evidence?*", route => route.fulfill({ json: {
    ok: true, result: new URL(route.request().url()).searchParams.get("occurrence") === first.occurrence_id ? first : second,
  } }));
  await page.goto("/drawings/ASM-1?version=issue-B&configuration=" + configuration + "&occurrence=OCC-1&draft=7");
  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByLabel("本次申请数量")).toHaveValue("7");
  const dialog = page.getByRole("dialog", { name: "确认备件申请" });
  await dialog.getByRole("button", { name: /^取\s*消$/ }).click();
  await expect(dialog).toBeHidden();
  await page.getByTestId("bom-panel").getByRole("button", { name: "20", exact: true }).click();
  await expect(page).toHaveURL(/occurrence=OCC-2/);
  await expect(page).not.toHaveURL(/draft=/);
  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByRole("dialog")).toContainText("PART-2 · 位号 20");
  await expect(page.getByLabel("本次申请数量")).toHaveValue("1");
});


test("draft quantity belongs to the assistant search that produced the selected candidate", async ({ page }) => {
  await mockCatalogue(page);
  let writes = 0;
  await page.route("**/api/search?*", route => route.fulfill({ json: {
    ok: true, result: { status: "answer", candidates: [first] },
  } }));
  await page.route("**/api/evidence?*", route => route.fulfill({ json: { ok: true, result: first } }));
  await page.route("**/api/product/case?*", route => {
    writes += 1;
    return route.fulfill({ json: { ok: true, result: { status: "REQUEST_DRAFTED", request: { request_id: "REQ-1" } } } });
  });
  await page.goto("/assistant");
  const input = page.getByPlaceholder("输入料号、位号或维修描述");
  await expect(input).toBeEnabled();
  await input.fill("申请 7 件 PART-1");
  await input.press("Enter");
  await page.getByRole("button", { name: "PART-1 · 位号 10" }).click();
  await expect(page).toHaveURL(/draft=7/);
  expect(writes).toBe(0);
  await page.getByRole("button", { name: "生成备件申请" }).click();
  await expect(page.getByLabel("本次申请数量")).toHaveValue("7");
  expect(writes).toBe(0);
  const sent = page.waitForRequest(request => new URL(request.url()).pathname === "/api/product/case" && request.method() === "POST");
  await page.getByRole("button", { name: "确认生成待审批需求" }).click();
  expect((await sent).postDataJSON()).toMatchObject({ quantity: 7, occurrence_id: first.occurrence_id, evidence_id: first.evidence_id });
  await expect(page).toHaveURL(/requests\/REQ-1$/);
  expect(writes).toBe(1);
});

test("evidence selection cancels pending resolution when browser history changes session", async ({ page }) => {
  await mockCatalogue(page);
  await page.route("**/api/search?*", route => route.fulfill({ json: {
    ok: true, result: { status: "answer", candidates: [first] },
  } }));
  let release!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/api/evidence?*", async route => {
    await delayed;
    await route.fulfill({ json: { ok: true, result: first } }).catch(() => {});
  });
  try {
    await page.goto("/assistant");
    await page.getByRole("button", { name: /帮我查一下料号/ }).click();
    await expect(page).toHaveURL(/\/assistant\/[^/]+$/);
    const session = page.url();
    const started = page.waitForRequest(request => new URL(request.url()).pathname === "/api/evidence");
    await page.getByRole("button", { name: "PART-1 · 位号 10" }).click();
    await started;
    await page.goBack();
    await expect(page).toHaveURL(/\/assistant$/);
    release();
    await page.goForward();
    await expect(page).toHaveURL(session);
    await expect(page.getByRole("button", { name: "PART-1 · 位号 10" })).toBeEnabled();
    await expect(page.getByRole("link", { name: "打开装配图" })).toHaveCount(0);
  } finally { release(); }
});
