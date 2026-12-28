import { expect, test, type Page } from "@playwright/test";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { resolve } from "node:path";

const artifacts = resolve("../.artifacts/pr-fullstack-pr2");
const output = resolve("../output/playwright");
async function upload(page: Page, title: string, edition: string, filename: string) {
  await page.goto("/documents");
  await page.locator(".upload-card summary").click();
  await page.getByLabel("文档标题").fill(title);
  await page.getByLabel("版次", { exact: true }).fill(edition);
  await page.getByLabel("PDF 文件").setInputFiles(resolve(artifacts, "fixture", filename));
  const response = page.waitForResponse(res => new URL(res.url()).pathname === "/api/product/documents" && res.request().method() === "POST");
  await page.getByRole("button", { name: "上传并解析" }).click();
  const result = await response;
  const body = await result.json();
  expect(result.ok(), JSON.stringify(body)).toBeTruthy();
  return body.result;
}

test("import actual PDF versions, inspect a BOM row and retry an unsupported layout", async ({ page }) => {
  await mkdir(output, { recursive: true });
  const title = "试制装配件清单 " + Date.now();
  const a = await upload(page, title, "A", "sample-a.pdf");
  expect(a.sha256).toBe(createHash("sha256").update(await readFile(resolve(artifacts, "fixture/sample-a.pdf"))).digest("hex"));
  await expect(page.getByText("待人工核对", { exact: true })).toBeVisible();
  const bracket = page.getByRole("row").filter({ hasText: "555010-0001" });
  await expect(bracket).toContainText("BRACKET");
  await expect(page.getByRole("row").filter({ hasText: "555040-0001" })).toContainText("待核对");
  await bracket.getByRole("button", { name: "第 2 页" }).click();
  await expect(page.getByText("位号 010 · 原文行框")).toBeVisible();
  await expect(page.getByTestId("imported-bom-box")).toBeVisible();
  await expect(page.locator(".react-pdf__Page__textContent")).toContainText("555010-0001");
  await page.screenshot({ path: resolve(output, "pr2-document-bom.png") });
  await page.reload();
  await expect(bracket).toContainText("BRACKET");
  await page.getByRole("link", { name: "在 BOM 管理中打开" }).click();
  await page.getByRole("textbox", { name: "筛选候选 BOM" }).fill("555030");
  await expect(page.getByRole("row").filter({ hasText: "555030-0001" })).toBeVisible();
  await expect(bracket).toHaveCount(0);

  const duplicate = await upload(page, title, "A", "sample-a.pdf");
  expect(duplicate.duplicate).toBe(true);
  expect(duplicate.job_id).toBe(a.job_id);
  await expect(page.getByText("相同文档已登记，打开原版本与解析任务。")).toBeVisible();
  const b = await upload(page, title, "B", "sample-b.pdf");
  expect(b.document_id).toBe(a.document_id);
  expect(b.version_id).not.toBe(a.version_id);
  await expect(page.getByText("待人工核对", { exact: true })).toBeVisible();
  await expect(bracket).toContainText("3");
  await page.getByRole("combobox", { name: "已导入版次" }).click();
  await page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: /^版次 A$/ }).click({ timeout: 8000 });
  await expect(page).toHaveURL(new RegExp(a.version_id));
  await expect(bracket).toContainText("2");

  const deny = await page.request.get("/api/product/documents/" + a.document_id + "/versions/" + a.version_id + "/pdf?principal=tech%3Ademo");
  expect(deny.status()).toBe(404);
  const badFile = await page.request.post("/api/product/documents?principal=eng%3Ademo", { multipart: {
    title, edition: "X", file: { name: "invalid.pdf", mimeType: "application/pdf", buffer: Buffer.from("not PDF") },
  } });
  expect(badFile.status()).toBe(400);

  const failed = await upload(page, "无 BOM 对照 " + Date.now(), "A", "no-table.pdf");
  await expect(page.getByText("没有找到符合当前模板的 BOM 行", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "重新解析" }).click();
  await expect(page.getByText("第 2 次解析", { exact: false })).toBeVisible();
  await expect(page.getByText("解析失败", { exact: true })).toBeVisible();
  const status = await page.request.get("/api/product/parse-jobs/" + failed.job_id + "?principal=eng%3Ademo");
  expect((await status.json()).result.attempts).toBe(2);
  await page.getByRole("link", { name: "返回文档中心" }).click();
  await expect(page.getByRole("link", { name: title }).first()).toBeVisible();
  await page.screenshot({ path: resolve(output, "pr2-document-center.png") });
  await writeFile(resolve(artifacts, "browser-record.json"), JSON.stringify({ a, b, failed }));
});
