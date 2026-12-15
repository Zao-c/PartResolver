import { expect, test, type Page } from "@playwright/test";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const workbook = fileURLToPath(new URL("../../backend/evaluation/fixtures/p2_procurement_audit.xlsx", import.meta.url));

async function capture(page: Page, name: string) {
  const directory = process.env.P4_SCREENSHOT_DIR;
  if (directory) {
    await mkdir(directory, { recursive: true });
    await page.screenshot({ path: join(directory, name + ".png") });
  }
}

async function postResult(page: Page, route: string, click: () => Promise<void>) {
  const [response] = await Promise.all([
    page.waitForResponse(message => new URL(message.url()).pathname === route && message.request().method() === "POST"),
    click(),
  ]);
  expect(response.status()).toBe(200);
  const envelope = await response.json();
  expect(envelope.result).toBeTruthy();
  return envelope.result;
}

test("audits the demo and an uploaded workbook against real BOM evidence", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: "跨文档审表" }).click();
  const route = "/api/audit/excel-bom";
  const demo = await postResult(page, route, () => page.getByRole("button", { name: /加载演示料表/ }).click());
  expect(demo.summary.total_rows).toBe(46);
  expect(demo.workbook.sheets).toHaveLength(2);
  await expect(page.locator(".p4-metrics dl").filter({ hasText: "总行数" })).toHaveText("总行数46");
  const citation = demo.issues.find((finding: { trace_status: string }) => finding.trace_status === "complete");
  expect(citation.pdf.pdf_page).toBeGreaterThan(0);
  const evidenceRow = page.getByRole("row").filter({ hasText: citation.pdf.occurrence_id }).first();
  await expect(evidenceRow).toContainText(citation.excel.sheet);
  await expect(evidenceRow).toContainText(`第 ${citation.excel.row} 行`);
  await expect(evidenceRow).toContainText(citation.pdf.pdf_file);
  await expect(evidenceRow).toContainText(`PDF 第 ${citation.pdf.pdf_page} 页`);
  const absent = page.getByRole("row").filter({ hasText: "no_counterpart" });
  expect(demo.summary.trace_absent).toBeGreaterThan(0);
  await expect(absent).toHaveCount(demo.summary.trace_absent);
  await expect(absent.first()).toHaveClass("p4-no-counterpart");
  await expect(absent.first().getByRole("cell").nth(2)).not.toContainText(/第\s*\d+\s*页|OCCV:/);
  await expect(absent.first()).toContainText("待人工复核");
  await capture(page, "p4-audit");
  await page.getByLabel("采购料表（.xlsx）").setInputFiles({
    name: "采购复核.xlsx", mimeType: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    buffer: await readFile(workbook),
  });
  const upload = await postResult(page, route, () => page.getByRole("button", { name: "上传并审表" }).click());
  expect(upload.workbook.name).toBe("采购复核.xlsx");
  expect(upload.issues).toEqual(demo.issues);
  await expect(page.getByText(/采购复核.xlsx/)).toBeVisible();
});

test("runs ChatBI examples, enforces scope and shows execution-only preflight", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: "受控问数与选型" }).click();
  const route = "/api/chatbi/query";
  const query = (name: string) => postResult(page, route, () => page.getByRole("button", { name, exact: true }).click());
  const aggregate = await query("装配用量聚合");
  expect(aggregate.rows).toEqual([{ assembly: "ASM-10", installed_total: 14 }, { assembly: "ASM-20", installed_total: 13 }]);
  await expect(page.getByRole("table", { name: "问数结果" })).toContainText("ASM-10");
  const diagnostics = page.locator("details.p4-diagnostics");
  await expect(diagnostics).not.toHaveAttribute("open", "");
  await diagnostics.locator("summary").click();
  await expect(page.getByRole("region", { name: "原始 SQL" })).toBeVisible();
  await expect(page.getByRole("region", { name: "原始 SQL" })).toContainText(aggregate.original_sql);
  await expect(page.getByText(aggregate.metric_definitions.installed_total, { exact: true })).toBeVisible();
  await page.getByLabel("问数问题").fill("我自己的未提交问题");
  const joined = await query("BOM 关联库存");
  await expect(page.getByLabel("问数问题")).toHaveValue("我自己的未提交问题");
  await expect(page.getByText("当前输入或模式已修改（尚未提交），下方为上一条查询结果")).toBeVisible();
  expect(joined.rewritten_sql).toContain("JOIN");
  // React may preserve the expanded details across successful queries.
  if (!(await diagnostics.evaluate((element: HTMLDetailsElement) => element.open))) {
    await diagnostics.locator("summary").click();
  }
  const rewritten = page.getByRole("region", { name: "AST 改写 SQL" });
  await expect(rewritten).toContainText(joined.rewritten_sql);
  await expect(rewritten.locator("mark").filter({ hasText: /WHERE "site"/ })).toHaveCount(2);
  await expect(rewritten.locator("mark").filter({ hasText: /LIMIT/ })).toBeVisible();
  await capture(page, "p4-chatbi");
  const refused = await query("越权拦截");
  expect(refused.refusal_code).toBe("UNAUTHORIZED_TABLE");
  await expect(page.getByText("已拒绝 · UNAUTHORIZED_TABLE")).toBeVisible();
  await capture(page, "p4-chatbi-refusal");
  await expect(page.getByRole("alert").filter({ hasText: "UNAUTHORIZED_TABLE" })).toContainText(refused.repair_hint.suggestion);
  const preview = await query("预检执行计划");
  expect(preview.dry_run).toBe(true);
  expect(preview.rows).toEqual([]);
  expect(preview.query_plan.length).toBeGreaterThan(0);
  await expect(page.getByRole("region", { name: "执行计划" })).toContainText(preview.query_plan[0].detail);
  await expect(page.getByText("dry_run 预检完成，未执行数据查询。")).toBeVisible();
  await expect(page.getByRole("table", { name: "问数结果" })).toHaveCount(0);
  await page.getByLabel("问数问题").fill("按装配统计装机总量 Top 1");
  await page.getByRole("checkbox", { name: /仅预检/ }).uncheck();
  const free = await query("提交问数");
  expect(free.rows).toHaveLength(1);
  await expect(page.getByRole("table", { name: "问数结果" })).toContainText("ASM-10");
  await expect(page.getByText(/当前输入或模式已修改/)).toHaveCount(0);
  await page.route(/\/api\/chatbi\/query(?:\?|$)/, route => route.fulfill({
    status: 503, json: { ok: false, error: "问数服务暂时不可用" },
  }));
  await page.getByRole("button", { name: "提交问数" }).click();
  await expect(page.getByText("问数服务暂时不可用")).toBeVisible();
  await expect(page.getByText("当前请求失败，下方为上次成功结果")).toBeVisible();
  await expect(page.getByRole("table", { name: "问数结果" })).toContainText("ASM-10");
});

test("shows grounded PDF and spreadsheet quotes and clears evidence on refusal", async ({ page }) => {
  await page.goto("/controlled-questions");
  const route = "/api/rag/ask";
  const ask = (name: string) => postResult(page, route, () => page.getByRole("button", { name, exact: true }).click());
  const compliant = await ask("合规型号");
  expect(compliant.answer).toContain("型号 A");
  await expect(page.getByRole("article").filter({ hasText: "selection_sheet.xlsx" }).first()).toContainText(/第 \d+ 行/);
  await page.getByLabel("选型问题").fill("尚未提交的选型问题");
  const rejected = await ask("不合规原因");
  await expect(page.getByLabel("选型问题")).toHaveValue("尚未提交的选型问题");
  await expect(page.getByText("当前输入已修改（尚未提交），下方为上一条选型答复")).toBeVisible();
  expect(rejected.answer).toContain("IP54");
  const citation = rejected.citations.find((item: { page?: number }) => item.page);
  const card = page.getByRole("article").filter({ hasText: citation.doc_name }).filter({ hasText: citation.exact_quote }).first();
  await expect(card).toContainText(`PDF 第 ${citation.page} 页`);
  await expect(card.locator("mark")).toHaveText(citation.exact_quote);
  await card.scrollIntoViewIfNeeded();
  await capture(page, "p4-rag");
  const refused = await ask("无依据拒答");
  expect(refused.status).toBe("insufficient_evidence");
  const selectionResponse = page.getByLabel("选型响应", { exact: true });
  await expect(selectionResponse.getByRole("alert").getByText("依据不足", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "原文引用" })).toHaveCount(0);
  await page.getByLabel("选型问题").fill("IP65 要求在第几页？");
  const free = await ask("提交追问");
  expect(free.status).toBe("answered");
  await expect(page.getByRole("article").filter({ hasText: "tech_spec_v1.pdf" }).first()).toContainText("IP65");
});
