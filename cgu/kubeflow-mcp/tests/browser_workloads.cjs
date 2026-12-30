const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const [, , port, dir, user, secret] = process.argv;
// Two fake two-card nodes. Occupancy changes without a new health report.
async function checkGpuFans(page) {
  const rows = [1, 2].map(i => ({node: "worker-" + i, allocatable: 2, allocated: 0, free: 2}));
  const listing = {configured: true, snapshot: {gpu_nodes: rows, generated_at: new Date().toISOString()}};
  await page.route("**/api/notebooks", route => route.fulfill({json: listing}));
  const speed = async rate => {
    const rates = await page.locator(".gpu-rotor").evaluateAll(async fans => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return Promise.all(fans.map(async fan => {
        const [spin] = fan.getAnimations();
        await spin.ready;
        return spin.playState === "paused" ? 0 : spin.playbackRate;
      }));
    });
    assert.deepEqual(rates, [rate, rate]);
  };
  const reload = () => page.evaluate(() => loadNotebooks());
  for (const used of [0, 1, 2]) {
    for (const row of rows) { row.allocated = used; row.free = 2 - used; }
    await reload();
    assert.equal(await page.locator("#gpu-allocation").textContent(), "工作占用 " + used * 2 + " / 4 張");
    await speed(1 + 7 * used / 2);
  }
  const rotor = await page.locator(".gpu-rotor").first().elementHandle();
  await page.evaluate(() => render());
  assert(await rotor.evaluate(el => el.isConnected && el.getAnimations().length === 1));
  await page.emulateMedia({reducedMotion: "reduce"});
  await speed(0);
  await page.emulateMedia({reducedMotion: "no-preference"});
  await speed(8);
  await page.evaluate(() => { state.report.nodes[0].ready = "False"; render(); });
  await speed(0);
  await page.evaluate(() => { state.report.nodes[0].ready = "True"; render(); });
  await speed(8);
  listing.stale = true;
  await reload();
  await speed(0);
  assert.equal(await page.locator("#gpu-allocation").textContent(), "占用資料暫缺");
  await page.unroute("**/api/notebooks");
  await reload();
}

(async () => {
  const browser = await chromium.launch({ executablePath:process.env.CHROMIUM_PATH,args:["--disable-gpu"] });
  try {
    const page = await browser.newPage({colorScheme:"dark",viewport:{width:1280,height:950},
      extraHTTPHeaders:{"X-Node-Health-Proxy":secret,"X-Node-Health-User":user}});
    page.setDefaultTimeout(6500);
    const errors=[];
    page.on("pageerror",e=>{console.error(e); errors.push(e);});
    const dialog=page.locator("#work-dialog");
    const shot=name=>dialog.screenshot({path:(process.env.REBOOT_SHOTS||dir)+"/"+name+".png"});
    await page.goto("http://127.0.0.1:"+port+"/");
    const drawer=page.locator("#admin-drawer");
    const shortcuts=page.locator(".side #admin-shortcuts");
    await shortcuts.waitFor();
    await page.locator("#gpu-summary").filter({hasText:"尚無"}).waitFor();
    await checkGpuFans(page);
    assert(await drawer.isHidden());
    const tools=shortcuts.locator('[data-view="tools"]');
    await tools.click();
    assert(await page.locator("#tools-section").isVisible());
    const note=page.locator("#tools input").first();
    await note.fill("draft");
    await page.click("#gpu-view");
    assert(await page.locator("#tools-section").isHidden());
    await page.check("#only-idle");
    await page.click("#tools-view");
    assert.equal(await note.inputValue(),"draft");
    await page.keyboard.press("Escape");
    assert(await drawer.isHidden());
    assert(await tools.evaluate(el=>el===document.activeElement));
    await shortcuts.locator('[data-view="gpu"]').click();
    assert(await page.isChecked("#only-idle"));
    await page.click("#work-launch button");
    await page.locator(".work-item").first().waitFor();
    assert.equal(await page.locator(".work-item").count(),3);
    assert.match(await dialog.innerText(), /關聯 VM desktop/);
    await page.fill("#work-body input[type=search]","Deployment");
    assert.equal(await page.locator(".work-item:visible").count(),1);
    await page.click(".work-item:visible");
    async function submit(name, count, screenshot){
      const submit=dialog.locator(".work-confirm button");
      const fields=dialog.locator(".work-confirm input[type=text]");
      await fields.first().fill("隔離環境功能測試");
      await fields.last().fill(name);
      assert(await submit.isDisabled());
      for(const cb of await dialog.locator(".work-confirm input[type=checkbox]:visible").all()) await cb.check();
      assert(await submit.isEnabled());
      await shot(screenshot);
      await submit.click();
      await page.locator("#work-message").filter({hasText:"已確認選取的工作停止 · "+count+"/"+count}).waitFor();
    }
    await submit("Deployment students/web",1,"stop-single");
    await page.click("#work-close");
    assert(await drawer.isVisible());
    await page.setViewportSize({width:390,height:844});
    assert(await drawer.evaluate(el=>el.scrollWidth<=el.clientWidth));
    await page.click("#drawer-close");
    assert(await drawer.isHidden());
    await page.setViewportSize({width:1280,height:950});
    await page.click('[data-node="worker-1"] .card-more > summary');
    await page.click('[data-node="worker-1"] .pw.real');
    await page.click("#power-plan .work-open");
    await page.locator(".work-item").first().waitFor();
    assert.equal(await page.locator(".work-item").count(),2);
    for(const box of await page.locator(".work-item input").all()) await box.check();
    await submit("worker-1",2,"stop-batch");
    await page.setViewportSize({width:390,height:844});
    assert(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth));
    await dialog.locator(".work-result button").click();
    await page.locator("#power-plan .work-open").waitFor();
    assert(await page.locator("#power-submit").isDisabled());
    assert.equal(await page.locator("#power-confirm").inputValue(),"");
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
