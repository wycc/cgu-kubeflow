// Run with pytest tests/browser_reboot.py. All requests stay on the isolated test server.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const [, , port, dir, user, testProxy] = process.argv;
const url = "http://127.0.0.1:" + port + "/";

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH, args: ["--disable-gpu"] });
  try {
    const page = await browser.newPage({ viewport: { width: 1380, height: 1100 },
      timezoneId: "Asia/Taipei", extraHTTPHeaders: { "X-Node-Health-Proxy": testProxy, "X-Node-Health-User": user } });
    page.setDefaultTimeout(16000);
    const errors = [];
    page.on("pageerror", e => { console.error(e); errors.push(e); });
    const shot = async (target, name) => {
      const path = (process.env.REBOOT_SHOTS || dir) + "/" + name + ".png";
      await page.locator(target).first().screenshot({ path });
    };
    await page.goto(url);
    async function submit(node, mixed) {
      const more = page.locator('[data-node="' + node + '"] .card-more');
      // The diagnosis inside the management panel has its own summary.
      if (!await more.evaluate(d => d.open)) await more.locator(":scope > summary").click();
      await page.locator('[data-node="' + node + '"] .pw.real').click();
      await page.waitForSelector(".review-info");
      if (mixed) {
        assert.equal(await page.locator(".impact-table tbody tr").count(), 3);
        await page.check("#power-notified");
        await page.check("#power-checkpoint");
      }
      await page.fill("#power-confirm", node);
      await page.fill("#power-reason", "隔離測試環境例行維護");
      if (mixed) {
        await page.locator("#power-dialog").evaluate(el => el.scrollTop = 0);
        await shot("#power-dialog", "reboot-plan");
      }
      await page.click("#power-submit");
      await page.waitForSelector("#power-dialog", { state: "hidden" });
    }
    await submit("worker-1", true);
    await page.emulateMedia({ colorScheme: "dark" });
    const first = '[data-node="worker-1"]';
    const second = '[data-node="worker-2"]';
    const card = page.locator(first + " .reboot-progress");
    await page.waitForSelector(first + " .reboot-steps .running:nth-child(6)", { state: "attached" });
    assert.equal(await page.locator("#reboots, .reboot-card").count(), 0);
    assert.equal(await page.locator(second + " .op-line").count(), 0);
    assert(await card.evaluate(el => el.nextElementSibling.matches(".facts") && !el.open));
    const id = await card.getAttribute("data-job");
    assert.equal(await card.locator("li").count(), 7);
    await card.getByText("持續重試", { exact: false }).first().waitFor();
    const bar = card.getByRole("progressbar", {name:"worker-1 重啟進度"});
    assert.equal(await bar.getAttribute("aria-valuemax"), "7");
    assert.equal(await bar.getAttribute("aria-valuenow"), "5");
    assert.equal(await bar.locator(".done").count(), 5);
    assert.equal(await bar.locator(".running").count(), 1);
    assert.equal(await bar.locator(".pending").count(), 1);
    assert(await bar.evaluate(el => el.offsetWidth > 150 && el.offsetHeight >= 6));
    await shot(first, "reboot-wait");
    await shot(first + " .reboot-progress", "progress-inline");
    await card.locator("summary").first().click();
    await card.locator(".reboot-steps .running .step-log").waitFor();
    assert.equal(await card.locator(".reboot-steps .done details[open]").count(), 0);
    await card.locator(".reboot-steps .done summary").first().click();
    await page.waitForTimeout(1500); // a poll re-renders the card: the manual choice must survive
    assert.equal(await card.locator(".reboot-steps .done details[open]").count(), 1);
    assert.match(await card.locator(".reboot-steps li").first().innerText(), /預檢通過/);
    await page.reload();
    await card.waitFor();
    assert.equal(await card.getAttribute("data-job"), id);
    await page.context().setOffline(true);
    await card.locator(".form-error").waitFor();
    assert.equal(await bar.getAttribute("aria-valuenow"), "5");
    assert.equal(await bar.locator(".running").evaluate(el => getComputedStyle(el).animationName), "none");
    await page.context().setOffline(false);
    const success = page.locator(first + " .op-line.succeeded");
    await success.waitFor();
    assert.match(await success.innerText(), /重啟成功.*手動啟動/);
    assert.equal(await page.evaluate(() => elapsed("2026-01-01T00:00:00Z","2026-01-01T00:01:07Z")), "1 分 7 秒");
    assert.equal(await success.getByRole("progressbar").getAttribute("aria-valuenow"), "7");
    await shot(first, "reboot-success");
    await page.evaluate(() => pollOperations());
    await success.waitFor({ state: "detached", timeout: 6500 });
    await page.evaluate(() => pollOperations());
    assert.equal(await page.locator(first + " .op-line").count(), 0);
    await shot(first, "reboot-cleared");
    const record = page.locator("#record-" + id);
    await record.locator("summary").first().click();
    assert.equal(await record.locator("li.done").count(), 7);
    assert.match(await record.innerText(), /已恢復排程/);
    await submit("worker-2", false);
    const failure = page.locator(second + " .op-line.failed");
    await failure.waitFor();
    assert.match(await failure.innerText(), /逾時.*人工介入/);
    assert.equal(await page.locator(first + " .op-line").count(), 0);
    assert.equal(await failure.locator(".reboot-bar .timeout").count(), 1);
    assert.equal(await failure.getByRole("progressbar").getAttribute("aria-valuenow"), "5");
    await shot(second, "reboot-timeout");
    await page.setViewportSize({width: 390, height: 844});
    assert(await failure.evaluate(el => el.scrollWidth <= el.clientWidth));
    await failure.waitFor({ state: "detached", timeout: 6500 });
    assert.equal(await page.locator(second + " .op-line").count(), 0);
    // Legacy web responses have only id, text and status per step, and no stage field.
    await page.evaluate(() => {
      const steps = ["precheck", "cordon", "drain", "wait_replacements", "reboot", "wait_ready", "uncordon"]
        .map((id, i) => ({ id, text: "完整步驟說明".repeat(12), status: i < 5 ? "done" : i === 5 ? "running" : "pending" }));
      document.querySelector('[data-node="worker-1"] .facts').before(rebootLine({
        id:"legacy", mode:"ssh", status:"running", node:"worker-1", steps, started_at:new Date().toISOString(),
      }));
    });
    const legacy = page.locator("#progress-legacy");
    assert.match(await legacy.innerText(), /6\/7 等待開機與健康檢查/);
    assert.equal(await legacy.getByRole("progressbar").getAttribute("aria-valuenow"), "5");
    assert(await legacy.evaluate(el => el.scrollWidth <= el.clientWidth));
    await shot("#progress-legacy", "progress-mobile");
    await page.reload();
    const failedRecord = page.locator("#audit .reboot-record").filter({hasText:"worker-2"});
    await failedRecord.locator("summary").first().click();
    await failedRecord.locator("li.timeout").waitFor();
    assert.match(await failedRecord.innerText(), /Boot ID 未改變/);
    assert.equal(await page.locator(".op-line").count(), 0);
    assert.equal(await page.locator("#audit .reboot-record").count(), 2);
    assert(await failedRecord.evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
