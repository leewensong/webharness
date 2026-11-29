/* FXGDesk 线上/指定实例验收：以给定账号打开真实房间页面 → 进 3D → 戅入的 .fxgdesk 自动建显示器并连上流。
   运行：PLAYWRIGHT_MODULE=/opt/homebrew/lib/node_modules/playwright/index.mjs \
         WH_TOKEN=<会话 token> WH_USER=<用户名> WH_ROOM=<房间名> WH_OUT=/tmp/whdev node scripts/e2e_xr_desk_live.mjs
   可选 WH_URL（默认 https://webharness.chat）。只读：不点接管、不发输入。 */
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

const URL0 = process.env.WH_URL || "https://webharness.chat";
const TOKEN = process.env.WH_TOKEN, USER = process.env.WH_USER, ROOM = process.env.WH_ROOM;
const OUT = process.env.WH_OUT || "/tmp/whdev";
if (!TOKEN || !USER || !ROOM) { console.error("need WH_TOKEN / WH_USER / WH_ROOM"); process.exit(2); }
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : "playwright");
await mkdir(OUT, { recursive: true });

const browser = await chromium.launch({ channel: "chrome", headless: true,
  args: ["--autoplay-policy=no-user-gesture-required", "--enable-unsafe-swiftshader", "--use-angle=swiftshader", "--mute-audio"] });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.on("pageerror", (e) => console.log("  [pageerror]", String(e).slice(0, 300)));
page.on("console", (m) => { if (m.type() === "error" && !/favicon/.test(m.text())) console.log("  [console]", m.text().slice(0, 200)); });
await page.addInitScript(([tk, un, rn]) => {
  localStorage.setItem("webharness.token", tk); localStorage.setItem("webharness.username", un); localStorage.setItem("webharness.roomName", rn);
}, [TOKEN, USER, ROOM]);
await page.goto(URL0 + "/");
await page.waitForSelector("#view3dBtn:not(.hidden)", { timeout: 40000 });
await page.click("#view3dBtn");
await page.waitForFunction(() => window.__xrDebug && window.__xrDebug.files && window.__xrDebug.files()._dbg, null, { timeout: 60000 });
const ok = await page.waitForFunction(() => {
  const d = window.__xrDebug.files()._dbg.desks();
  return d.length >= 1 && d[0].state && d[0].state.connected && d[0].state.frames > 10;
}, null, { timeout: 90000 }).then(() => true).catch(() => false);
const info = await page.evaluate(() => ({ desks: window.__xrDebug.files()._dbg.desks(), world: window.__xrDebug.files()._dbg.state().world }));
console.log(`${ok ? "PASS" : "FAIL"}  真实页面 ${URL0} / ${ROOM}：desk 已连接`);
console.log(JSON.stringify(info).slice(0, 400));
await page.waitForTimeout(1000);
await page.screenshot({ path: join(OUT, "live-room3d.png") });
console.log("screenshot: " + join(OUT, "live-room3d.png"));
await browser.close();
process.exit(ok ? 0 : 1);
