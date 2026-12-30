const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const [, , port, secret] = process.argv;

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH, args: ["--disable-gpu"] });
  try {
    const page = await browser.newPage({ extraHTTPHeaders: {
      "X-Node-Health-Proxy": secret, "X-Node-Health-User": "team",
    } });
    page.setDefaultTimeout(5000);
    const errors = [], reports = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", req => {
      if (req.method() !== "GET") errors.push(req.method());
      if (req.url().includes("/api/report/")) reports.push(req.url());
    });
    await page.goto("http://127.0.0.1:" + port);
    await page.locator(".health-ring").waitFor();
    assert.equal(await page.locator(".health-ring strong").textContent(), "2");
    assert.equal(await page.locator(".gpu-link").count(), 2);
    assert.equal(await page.locator("#gpu-allocation").count(), 0);
    assert(await page.locator(".gpu-rotor").evaluateAll(fans => fans.every(f => !f.getAnimations().length)));
    assert.deepEqual(await page.locator(".usage-meter").allTextContents(), ["—", "—", "—", "—"]);
    assert.equal(reports.length, 0);
    const trends = page.getByRole("button", { name: "近 24 小時" });
    await trends.click();
    await page.locator(".trend-point.selected").waitFor();
    assert.equal(await page.locator(".trend-point").count(), 2);
    assert.match(await page.locator(".trend-readout").textContent(), /CPU —/);
    await page.locator(".trend-point").first().focus();
    assert.match(await page.locator(".trend-readout").textContent(), /CPU 10%記憶體 50%/);
    await page.getByRole("button", { name: "各節點", exact: true }).click();
    await page.locator("button.resource-grid").last().click();
    assert.equal(await page.locator("#nodes .card:focus").getAttribute("data-node"), "worker-b");
    await page.setViewportSize({ width: 360, height: 850 });
    await trends.click();
    await page.locator(".trend-point.selected").waitFor();
    assert.equal(reports.length, 1);
    assert(await page.locator("#tiles").evaluate(t => t.scrollWidth <= t.clientWidth));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
