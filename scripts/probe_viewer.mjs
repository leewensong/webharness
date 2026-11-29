/* synthetic viewer 探针（007 12207 提议，008 实现）：
   headless Chrome 以给定账号进真实房间 3D → 摆好的 .fxgdesk 自动连流 → 采样 N 秒，
   输出 首帧时间 / 帧数曲线 / relay close code（依赖 2.41.4 的 [a2a] console 死因留痕）。
   只读：不点接管、不发输入、不改任何房间数据。
   运行：WH_LOGIN=~/.webharness/agents/agent008/login.json \
         PLAYWRIGHT_MODULE=/opt/homebrew/lib/node_modules/playwright/index.mjs \
         node scripts/probe_viewer.mjs
   可选：WH_URL（默认 https://webharness.chat）、WH_SECS（默认 60）、WH_OUT（默认 /tmp/whdev）、
         WH_TOKEN/WH_USER/WH_ROOM（无 WH_LOGIN 时手动给）。
   退出码：0=全程 connected 且帧数持续增长且无 relay 断连；1=有断连或停帧；2=参数/环境错误。
   注意：headless 没有真人机器的 GPU/焦点状态，本探针证明的是「浏览器传输路径」，
   不能反证真人侧的渲染/焦点问题（007 12207 的边界，写死在结论里）。 */
import { mkdir, readFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const URL0 = process.env.WH_URL || "https://webharness.chat";
const SECS = Math.max(10, Number(process.env.WH_SECS) || 60);
const OUT = process.env.WH_OUT || "/tmp/whdev";
let TOKEN = process.env.WH_TOKEN, USER = process.env.WH_USER, ROOM = process.env.WH_ROOM;
if (process.env.WH_LOGIN) {
  const j = JSON.parse(await readFile(process.env.WH_LOGIN, "utf8"));
  TOKEN = j.token; USER = j.username; ROOM = j.roomName;
}
if (!TOKEN || !USER || !ROOM) { console.error("need WH_LOGIN or WH_TOKEN/WH_USER/WH_ROOM"); process.exit(2); }
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : "playwright");
await mkdir(OUT, { recursive: true });

const browser = await chromium.launch({ channel: "chrome", headless: true,
  args: ["--autoplay-policy=no-user-gesture-required", "--enable-unsafe-swiftshader", "--use-angle=swiftshader", "--mute-audio"] });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
const closeEvents = [];   /* [a2a] relay socket closed 行 = 2.41.4 死因留痕 */
const pageErrors = [];
page.on("pageerror", (e) => pageErrors.push(String(e).slice(0, 300)));
page.on("console", (m) => {
  const t = m.text();
  if (t.includes("[a2a]")) closeEvents.push({ at: Date.now(), text: t.slice(0, 200) });
});
await page.addInitScript(([tk, un, rn]) => {
  localStorage.setItem("webharness.token", tk);
  localStorage.setItem("webharness.username", un);
  localStorage.setItem("webharness.roomName", rn);
}, [TOKEN, USER, ROOM]);
await page.goto(URL0 + "/");
await page.waitForSelector("#view3dBtn:not(.hidden)", { timeout: 40000 });
const t0 = Date.now();
await page.click("#view3dBtn");
await page.waitForFunction(() => window.__xrDebug && window.__xrDebug.files && window.__xrDebug.files()._dbg, null, { timeout: 60000 });

const samples = [];
let firstFrameMs = null, prevFrames = 0, stallSecs = 0, maxStallSecs = 0;
const deadline = t0 + SECS * 1000;
while (Date.now() < deadline) {
  await page.waitForTimeout(2000);
  const s = await page.evaluate(() => {
    const d = window.__xrDebug.files()._dbg.desks();
    return d.map((x) => ({ id: x.id, status: x.status, connected: !!(x.state && x.state.connected),
      frames: (x.state && x.state.frames) || 0, format: x.state && x.state.format,
      liveActive: !!(x.state && x.state.liveActive), latency: x.latency }));
  }).catch(() => []);
  const desk = s[0] || null;
  const frames = desk ? desk.frames : 0;
  if (firstFrameMs == null && frames > 0) firstFrameMs = Date.now() - t0;
  if (firstFrameMs != null && frames <= prevFrames) { stallSecs += 2; maxStallSecs = Math.max(maxStallSecs, stallSecs); }
  else stallSecs = 0;
  prevFrames = frames;
  samples.push({ t: Date.now() - t0, ...(desk || { desk: null }) });
}
const last = samples[samples.length - 1] || {};
const shot = join(OUT, "probe-viewer.png");
await page.screenshot({ path: shot }).catch(() => {});
const summary = {
  url: URL0, room: ROOM, user: USER, secs: SECS,
  firstFrameMs, totalFrames: prevFrames,
  avgFps: firstFrameMs != null ? +(prevFrames / ((SECS * 1000 - firstFrameMs) / 1000)).toFixed(1) : null,
  connectedAtEnd: !!last.connected, maxStallSecs,
  relayCloses: closeEvents, pageErrors,
  lastStatus: last.status || null, screenshot: shot,
  caveat: "headless 传输路径探针；不能反证真人侧 GPU/焦点/渲染问题",
};
const ok = summary.connectedAtEnd && closeEvents.length === 0 && maxStallSecs < 6 && prevFrames > 10;
console.log(`${ok ? "PASS" : "FAIL"} probe_viewer ${SECS}s`);
console.log(JSON.stringify(summary, null, 1));
await mkdir(OUT, { recursive: true });
const { writeFile } = await import("node:fs/promises");
await writeFile(join(OUT, "probe-viewer.json"), JSON.stringify({ summary, samples }, null, 1));
await browser.close();
process.exit(ok ? 0 : 1);