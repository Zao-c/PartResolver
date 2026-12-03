// Run via playwright-cli run-code --filename after opening a fresh workbench.
async page => {
  function require(condition, message) {
    if (!condition) throw new Error(message);
  }

  async function read(path) {
    const response = await page.request.get(new URL(path, page.url()).href);
    require(response.ok(), path + " returned " + response.status());
    return response.json();
  }

  async function afterClick(selector, path, method = "POST") {
    const [response] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname === path
        && res.request().method() === method),
      page.locator(selector).click(),
    ]);
    require(response.ok(), path + " returned " + response.status());
    const body = await response.json();
    require(body.ok, JSON.stringify(body));
    return body.result;
  }

  async function verifiedPage(number) {
    await page.waitForFunction(pageNumber => window.__sheet?.page === pageNumber
      && window.__sheet.imageVerified
      && document.querySelector("#pgimg")?.naturalWidth > 0, number);
  }

  const overview = async () => (await read("/api/overview?principal=auditor%3Ademo")).result;
  const deliveryTables = ["outbox_event", "work_order", "dispatch_receipt", "submission_review_task"];
  await page.setViewportSize({width: 1600, height: 960});
  require((await read("/api/health")).store_exists === false, "Use a new workbench store");
  await page.locator("#q").fill("进料机构更换垫圈 495765-0000 位号 100");
  await page.locator("#btnSearch").click();
  await page.locator(".node.clickable[data-i]").filter({hasText: "495765-0000"}).click();
  await verifiedPage(481);
  await page.locator('[data-sheet="drawing"]').click();
  await verifiedPage(480);
  await page.locator("#btnLeaderPreview").click();
  await page.locator("svg#leaderPreviewHost polyline").waitFor({state: "attached"});
  await page.screenshot({path: "output/playwright/stage5-drawing.png"});
  require((await read("/api/health")).store_exists === false, "Browsing opened the business store");

  const draft = await afterClick("#btnDraft", "/api/case");
  const line = draft.readback?.lines?.[0];
  require(draft.status === "REQUEST_DRAFTED" && line?.part_number === "495765-0000"
    && line.bom_quantity === 4 && line.request_quantity === 1
    && line.pdf_page === 481, "P01 draft or citation differs");
  const refusal = await afterClick("#btnSubmit", "/api/submit");
  require(refusal.submitted === false && refusal.gate?.code === "not_approved",
    "P01 did not refuse submission before approval");
  const countsBeforeApproval = (await overview()).counts;
  require(deliveryTables.every(table => (countsBeforeApproval[table] ?? 0) === 0),
    "Unapproved submission created delivery records");
  const approval = await afterClick("#btnApprove", "/api/approve");
  require(approval.decision === "APPROVED" && approval.document_version_id === line.document_version_id,
    "Approval did not bind to the draft edition");
  const delivery = await afterClick("#btnSubmit", "/api/submit");
  const order = delivery.result;
  require(delivery.submitted && order?.work_order_id && order.receipt_id, "Delivery did not return its IDs");
  const reconciled = await afterClick("#btnReconcile", "/api/reconcile", "GET");
  require(reconciled.consistent && reconciled.work_orders === 1 && reconciled.receipts === 1
    && reconciled.review_tasks === 1, "Delivery totals disagree");

  await page.locator("#q").fill("标牌 359241-0228 损坏，请确认备件");
  const [blockedResponse] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === "/api/case"
      && response.request().method() === "POST"),
    page.locator("#btnSearch").click(),
  ]);
  const blocked = (await blockedResponse.json()).result;
  require(blocked?.status === "NEEDS_EVIDENCE" && blocked.revision === 1 && !blocked.request,
    "F01 did not stop at missing position");
  await page.waitForFunction(() => window.__panel?.status === "NEEDS_EVIDENCE");
  require((await overview()).counts.part_request === 1, "F01 created a draft before clarification");
  const resumed = await afterClick('[data-pos="A022.1"]', "/api/case");
  require(resumed.status === "REQUEST_DRAFTED" && resumed.case_id === blocked.case_id
    && resumed.revision === 2 && resumed.readback?.lines?.[0]?.pdf_page === 469,
    "F01 did not recover the same case with the selected BOM page");
  await page.waitForFunction(() => document.querySelector("#sb1")?.textContent.includes("同一 Case"));

  const replay = await afterClick(".woitem", "/api/workorder", "GET");
  require(replay.case_id === draft.case_id && replay.work_order.work_order_id === order.work_order_id
    && replay.receipt.receipt_id === order.receipt_id, "Audit replay returned different IDs");
  await page.locator("#sb1").filter({hasText: "按工单回放 " + order.work_order_id}).waitFor();
  await page.screenshot({path: "output/playwright/stage5-audit.png"});
  await page.getByRole("link", {name: "工单影响", exact: true}).click();
  await page.getByRole("button", {name: "试查 495765-0000 · issue-B"}).click();
  await page.getByText("找到 1 张需要复核的工单").waitFor();
  require((await page.locator("#rows").innerText()).includes(order.work_order_id),
    "Work order lookup did not find the delivery");
  return {
    p01: {case: draft.case_id, request: draft.request.request_id, work_order: order.work_order_id,
      receipt: order.receipt_id, bom_quantity: line.bom_quantity, requested: line.request_quantity},
    f01: {case: blocked.case_id, from: blocked.revision, to: resumed.revision},
    reconciled: true,
  };
}
