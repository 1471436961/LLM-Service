// Optional, isolated browser regression. Run from the repository root.
const {chromium} = require("playwright-core");
const {spawn, execFileSync} = require("node:child_process");
const {randomBytes, createHash} = require("node:crypto");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const {setTimeout: delay} = require("node:timers/promises");
const net = require("node:net");
const {once} = require("node:events");
const random = () => randomBytes(32).toString("hex");
const fixture = ".runtime/tools/credential_fixture.py";
const model = "Qwen/Qwen2.5-7B-Instruct";
const python = process.env.TEST_PYTHON || "python";

async function port() {
  const server = net.createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const value = server.address().port;
  await new Promise(resolve => server.close(resolve));
  return value;
}

async function test(page, origin, password, report) {
  const item = id => page.locator("#" + id);
  const read = async id => JSON.parse(await item(id).textContent());
  async function action(id, fn = () => item(id).click()) {
    await item("status").evaluate(element => {element.textContent = ""});
    await fn();
    await page.waitForFunction(() => document.getElementById("status").textContent.length > 0);
    assert.equal(await item("status").textContent(), "操作完成", id);
  }
  const send = async key => (await fetch(origin + "/v1/chat/completions", {
    method:"POST", headers:{"Content-Type":"application/json", Authorization:"Bearer " + key},
    body:JSON.stringify({model, messages:[{role:"user",content:"test"}], max_tokens:50})
  })).status;
  await page.goto(origin + "/console");
  assert(await item("panel").isHidden());
  await item("secret").fill(password);
  await action("auth", () => page.locator("#auth button").first().click());
  assert(await item("panel").isVisible());
  assert(!(await item("secret").inputValue()));
  await item("name").fill("ConsoleTest");
  await item("balance").fill("50000");
  await action("create");
  await action("tenant", () => item("tenant").selectOption({label:"ConsoleTest · active"}));
  await item("rpm").fill("80");
  await action("limits");
  assert.equal((await read("account")).rpm_limit, 80);
  await item("balance").fill("1000");
  await item("reason").fill("browser test");
  await action("credit");
  assert.equal((await read("account")).balance_micro_usd, 51000);
  report.tenant = {credit:1000, balance:51000, rpm:80};
  await item("keyName").fill("browser");
  await action("issue");
  const first = await item("oneTime").textContent();
  assert(first && !(await item("selectedKey").textContent()).includes(first));
  await action("clearKey");
  assert(!(await item("oneTime").textContent()));
  assert.equal(await send(first), 200);
  await action("rotate");
  const second = await item("oneTime").textContent();
  assert(second && second !== first);
  assert.equal(await send(first), 401);
  await action("disable");
  assert.equal(await send(second), 403);
  await action("enable");
  for (let i = 0; i < 20; i++) assert.equal(await send(second), 200);
  await action("refresh");
  const ledger = await read("ledger");
  assert.equal(ledger.summary.cost_micro_usd, 10500);
  assert.equal(ledger.items.length, 20);
  await action("next");
  assert.equal((await read("ledger")).items.length, 1);
  assert((await read("audit")).items.length > 0);
  report.usage = {pages:[20,1], costs_micro_usd:10500, audit:true};
  await item("inRate").fill("3");
  await action("price");
  assert.equal((await read("rates")).input_micro_usd_per_token, 3);
  const active = item("selectedKey").locator("option").filter({hasText:"· active"});
  await item("selectedKey").selectOption(await active.getAttribute("value"));
  await action("revoke");
  assert.equal(await send(second), 401);
  await action("signout");
  assert(await item("panel").isHidden());
  assert(!(await item("oneTime").textContent()));
  assert(await page.evaluate(() => localStorage.length === 0 && sessionStorage.length === 0));
  report.keys = {old:401, disabled:403, enabled:200, revoked:401, signed_out:true};
  report.pricing_input = 3;
}

async function main() {
  assert.equal(createHash("sha256").update(fs.readFileSync(fixture)).digest("hex"),
    "ef860b68237f946d2394f00e48eb2f8d3c17bded84861542232cefbeed66d19c");
  const admin = random(), apiPort = await port(), enginePort = await port();
  const base = "http://127.0.0.1:" + apiPort;
  const report = {official_score:false, fixture:true, started:new Date().toISOString(),
    service_commit:execFileSync("git",["rev-parse","HEAD"],{encoding:"utf8"}).trim()};
  const processes = [];
  function launch(args, env) {
    const proc = spawn(python, args, {windowsHide:true, stdio:"inherit", env:{...process.env,...env}});
    processes.push(proc);
  }
  let browser;
  try {
    launch([fixture], {FIXTURE_CONTROL_KEY:random(), FIXTURE_PORT:String(enginePort), FIXTURE_MODEL:model});
    launch(["-m","uvicorn","server.app:factory","--factory","--host","127.0.0.1","--port",String(apiPort),
            "--no-access-log"], {LLM_CONTRACT_TEST:"1", ENGINE_BASE_URL:"http://127.0.0.1:"+enginePort,
      DATA_DIR:fs.mkdtempSync(".runtime/console-"), MODEL_ID:model, API_KEY:random(), ADMIN_API_KEY:admin,
      KEY_HASH_SECRET:random()});
    for (let i=0; i<100; i++) {
      if (await fetch(base+"/healthz").then(r=>r.ok).catch(()=>false)) break;
      await delay(100);
    }
    assert(processes.every(p => p.exitCode === null) && (await fetch(base+"/healthz")).ok);
    browser = await chromium.launch({channel:process.env.TEST_CHANNEL || "chrome", headless:true});
    report.browser = browser.version();
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    await test(page, base, admin, report);
    console.log(JSON.stringify({...report, passed:true}, null, 2));
  } finally {
    for (const proc of processes) if (proc.exitCode === null) proc.kill();
    if (browser) await browser.close();
  }
}
main().catch(error => {console.error(error.name, error.stack.split("\n").filter(l=>l.includes("console.cjs:")));process.exitCode=1;});
