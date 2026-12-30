const { chromium, webkit } = require("playwright");
const assert = require("node:assert/strict");
const [, , origin, admin] = process.argv;

(async () => {
  const browser = process.env.TEST_WEBKIT ? await webkit.launch() : await chromium.launch({ executablePath: process.env.CHROMIUM_PATH,
    args: ["--ignore-certificate-errors", "--disable-gpu"] });
  try {
    for (const username of ["team", admin]) {
      // Only HTTP requests receive Basic auth. The WS upgrade must work without
      // browser password-manager assistance or a second auth challenge.
      const page = await browser.newPage({ ignoreHTTPSErrors: true, colorScheme: "dark", viewport: { width: 1320, height: 900 } });
      const auth = "Basic " + Buffer.from(username + ":browser-test").toString("base64");
      await page.route("**/*", route => {
        const req = route.request();
        if (new URL(req.url()).origin !== origin) return route.abort();
        return route.continue({headers: {...req.headers(), authorization: auth}});
      });
      const errors = [];
      page.on("pageerror", e => { console.error(e); errors.push(e.message); });
      page.on("console", m => { if (m.type() === "error") console.error(m.text()); });
      page.setDefaultTimeout(6000);
      await page.goto(origin, { waitUntil: "domcontentloaded" });
      await page.locator("#nodes .card").first().waitFor();
      if (username === "team") {
        assert.equal(await page.locator(".terminal-open").count(), 0);
        assert.equal(await page.locator(".card-more, #nodes .findings").count(), 0);
        // The shared health report lists the missing GPU node from the test
        // configuration. No other findings may appear for a team account.
        assert.equal(await page.locator(".findings").count(), 1);
        assert.deepEqual(await page.locator("#cluster-findings .findings .code").allTextContents(),
          ["expected_gpu_node_missing"]);
        for (const endpoint of ["ticket", "query"]) {
          const result = await page.evaluate(async name => {
            const response = await fetch("/api/terminal/" + name, {
              method: "POST", headers: {"X-Node-Health": "1"}, body: "{}",
            });
            return { status: response.status, error: (await response.json()).error };
          }, endpoint);
          assert.deepEqual(result, { status: 403, error: "admin_only" });
        }
        assert.deepEqual(errors, []);
        await page.close();
        continue;
      }
      assert.equal(await page.locator('[data-node="cp"] .terminal-open').isVisible(), false);
      await page.locator('[data-node="cp"] .card-more > summary').click();
      await page.locator('[data-node="cp"] .terminal-open').click();
      const dock = page.locator(".console-dock");
      const field = dock.getByLabel("SSH 帳號");
      await field.waitFor();
      assert.equal(await field.inputValue(), "");
      assert.equal(await dock.getByRole("button", {name:"Kubernetes", exact:true}).count(), 0);
      assert.equal(await field.evaluate(f => f === document.activeElement), true);
      await dock.getByRole("button", {name:"唯讀查詢"}).click();
      const screen = dock.locator(".console-page:visible .xterm-rows");
      await page.keyboard.type("kubectl get nods");
      await page.keyboard.press("ArrowLeft");
      await page.keyboard.type("e");
      await page.keyboard.press("Enter");
      await screen.getByText(/SCHEDULING/).first().waitFor();
      await page.keyboard.press("ArrowUp");
      await page.keyboard.press("Control+c");
      await page.keyboard.press("Control+l");
      await page.keyboard.type("to");
      await page.keyboard.press("Tab");
      await page.keyboard.press("Enter");
      await screen.getByText(/MEMORY/).first().waitFor();
      assert(!await screen.getByText(/SCHEDULING/).count());
      await dock.getByText("常用指令").click();
      await dock.getByRole("button", {name:"nodes",exact:true}).click();
      await page.keyboard.press("Enter");
      await screen.getByText(/SCHEDULING/).first().waitFor();
      if (process.env.TERMINAL_SHOTS) await dock.screenshot({path: process.env.TERMINAL_SHOTS + "/query.png"});
      await dock.getByLabel("新分頁").click();
      assert.equal(await dock.locator(".console-tab").count(), 2);
      await dock.getByLabel("收合終端機").click();
      await dock.getByLabel("展開終端機").click();
      await dock.getByLabel("全螢幕").click();
      await dock.getByLabel("還原大小").click();
      await dock.getByRole("button", {name:"Pod", exact:true}).first().click();
      await dock.getByLabel("Namespace").waitFor();
      await dock.getByRole("button", { name: "主機 SSH / kubectl", exact: true }).click();
      await dock.getByLabel("SSH 帳號").fill("alice");
      await dock.getByLabel("SSH 帳號").press("Enter");
      await dock.getByText(/Mock session ready/).first().waitFor();
      await page.keyboard.type("hello");
      await page.waitForTimeout(250);
      page.on("dialog", d => d.accept());
      await dock.getByLabel("關閉全部終端機").click();
      assert(!await dock.isVisible());
      assert.deepEqual(errors, []);
    }
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
