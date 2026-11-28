/* FXGDesk 端到端：真中继（app/relay_ws.py，本地 dev 实例）+ Python expose + 真浏览器里的 xr-a2a.js / xr-desk.js。
   前置：
     1) 本地 dev 实例：见 scripts/e2e_xr_desk.sh（/tmp/whdev，端口 8799）
     2) 一个可达的 CUA remotedesk 作为 expose 目标（默认 127.0.0.1:8050 = 本机 listen 隧道）
   运行：PLAYWRIGHT_MODULE=/opt/homebrew/lib/node_modules/playwright/index.mjs \
         WH_URL=http://127.0.0.1:8799 WH_TARGET_PORT=8050 WH_ACCESS_CODE=123456 node scripts/e2e_xr_desk.mjs
   验证面：
     A. 服务端：.fxgdesk 上传 → kind=desk；placement 200
     B. 客户端：A2A 流 → 换票 → WS → 画面（videoWidth / 帧计数）
     C. 输入：接管 → pointer/button/key/scroll 真正写进隧道（解析客户端 WS 帧）
     D. 截图留证 /tmp/whdev/desk.png */
import assert from "node:assert/strict";
import http from "node:http";
import { readFile, mkdir, writeFile } from "node:fs/promises";
import { spawn } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const APP = process.env.WH_URL || "http://127.0.0.1:8799";
const TARGET_PORT = Number(process.env.WH_TARGET_PORT || 8050);
const ACCESS_CODE = process.env.WH_ACCESS_CODE || "123456";
const OUT = process.env.WH_OUT || "/tmp/whdev";
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : "playwright");

let failures = 0;
function check(name, ok, detail) {
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok || !detail ? "" : "  -- " + detail}`);
  if (!ok) failures++;
}
const api = async (path, { method = "GET", token, body } = {}) => {
  const r = await fetch(APP + path, {
    method,
    headers: { "Content-Type": "application/json", ...(token ? { Authorization: "Bearer " + token } : {}) },
    body: body == null ? undefined : JSON.stringify(body),
  });
  const text = await r.text();
  let json = null; try { json = JSON.parse(text); } catch (e) {}
  return { status: r.status, json, text };
};

/* ---------- A. 服务端：用户 / 房间 / A2A / 临时 Token / .fxgdesk ---------- */
const user = `fxg${Date.now().toString(36)}`;
assert.equal((await api("/api/users", { method: "POST", body: { username: user, password: "fxg-pass-1" } })).status, 200, "register");
const login = await api("/api/login", { method: "POST", body: { username: user, password: "fxg-pass-1" } });
assert.equal(login.status, 200, "login");
const humanToken = login.json.token;
const roomRes = await api("/api/rooms", { method: "POST", token: humanToken, body: { roomName: "fxgdesk-e2e", visibility: "private" } });
assert.equal(roomRes.status, 200, "create room: " + roomRes.text);
const room = roomRes.json.room || roomRes.json;
assert.ok(room.roomId || room.id, "roomId in response");
const roomId = room.roomId || room.id;
check("A1 房间创建", !!roomId, roomRes.text.slice(0, 200));
const patch = await api(`/api/rooms/${roomId}`, { method: "PATCH", token: humanToken, body: { a2aTunnel: true } });
check("A2 开启 a2aTunnel", patch.status === 200 && (patch.json.a2aTunnelEnabled ?? patch.json.room?.a2aTunnelEnabled) === true, patch.text.slice(0, 200));
const tok = await api(`/api/rooms/${roomId}/agent-tokens`, { method: "POST", token: humanToken, body: { tokens: [{ name: "Lx" + Date.now().toString(36).slice(-8), expiresInMinutes: 60 }] } });
check("A3 签发临时 Token", tok.status === 200 && Array.isArray(tok.json.tokens) && tok.json.tokens.length === 1, tok.text.slice(0, 200));
const exposeTemp = tok.json.tokens[0].token;
const tl = await api("/api/temp-agent/login", { method: "POST", body: { token: exposeTemp, sessionId: "e2e-expose-" + Date.now() } });
check("A4 expose 端 temp-agent 登录", tl.status === 200 && !!tl.json.token, tl.text.slice(0, 200));
const exposeToken = tl.json.token;
const exposeUser = tl.json.user?.username || tl.json.username || "LocalExpose";

/* .fxgdesk 上传 → kind=desk → placement */
const cfg = { peer: exposeUser, port: TARGET_PORT, accessCode: ACCESS_CODE, maxWidth: 1280, fps: 24, title: "e2e" };
const form = new FormData();
form.append("file", new Blob([JSON.stringify(cfg)], { type: "application/json" }), "desk.fxgdesk");
const up = await fetch(`${APP}/api/rooms/${roomId}/files`, { method: "POST", headers: { Authorization: "Bearer " + humanToken }, body: form });
const upJson = await up.json();
const file = upJson.file || upJson;
check("A5 上传 .fxgdesk → kind=desk", up.status === 200 && file.kind === "desk", JSON.stringify(upJson).slice(0, 200));
const pl = await api(`/api/rooms/${roomId}/files/${file.id}/placement`, { method: "PUT", token: humanToken, body: { visible: true, position: [0, 0.8, -1.5], rotation: [0, 0, 0], scale: [1, 1, 1] } });
check("A6 placement 200", pl.status === 200, pl.text.slice(0, 200));
const list = await api(`/api/rooms/${roomId}/files`, { token: humanToken });
check("A7 文件列表 kind=desk 且回显 placement", list.status === 200 && JSON.stringify(list.json).includes('"desk"'), list.text.slice(0, 120));

/* ---------- Python expose（对端：LocalExpose → 127.0.0.1:TARGET_PORT） ---------- */
await mkdir(OUT, { recursive: true });
await writeFile(join(OUT, "expose.token"), exposeToken);
const expose = spawn("python3", [join(root, "scripts/a2a_tunnel.py"), "expose", "--room", String(roomId), "--peer", user,
  "--target-port", String(TARGET_PORT), "--url", APP, "--token-file", join(OUT, "expose.token")], { stdio: ["ignore", "pipe", "pipe"] });
let exposeLog = "";
expose.stdout.on("data", (d) => { exposeLog += d; });
expose.stderr.on("data", (d) => { exposeLog += d; });
await new Promise((r) => setTimeout(r, 1500));
check("A8 expose 已连上中继", /connected|ready/i.test(exposeLog), exposeLog.slice(0, 200));

/* ---------- 静态服务：/static/* 直接读仓库，harness 走同源 ---------- */
const staticServer = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, "http://x");
    if (url.pathname === "/harness.html") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(await readFile(join(OUT, "harness.html")));
      return;
    }
    const p = join(root, url.pathname);
    if (!p.startsWith(root)) { res.writeHead(403); res.end(); return; }
    const data = await readFile(p);
    const ext = p.endsWith(".js") ? "text/javascript" : p.endsWith(".wasm") ? "application/wasm" : "application/octet-stream";
    res.writeHead(200, { "Content-Type": ext });
    res.end(data);
  } catch (e) { res.writeHead(404); res.end(); }
});
await new Promise((r) => staticServer.listen(0, "127.0.0.1", r));
const origin = `http://127.0.0.1:${staticServer.address().port}`;

const harness = `<!doctype html><meta charset="utf-8">
<script type="importmap">{"imports":{"three":"/static/vendor/three/three.module.js"}}</script>
<style>body{margin:0;background:#000}</style>
<script type="module">
import * as THREE from 'three';
import { createA2ARelay } from '/static/xr/xr-a2a.js';
import { createDesk, parseDeskConfig } from '/static/xr/xr-desk.js';
import { XR_I18N } from '/static/xr/xr-i18n.js';
const q = new URLSearchParams(location.search);
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setSize(960, 600); document.body.appendChild(renderer.domElement);
const scene = new THREE.Scene(); scene.background = new THREE.Color(0x0b0f18);
const camera = new THREE.PerspectiveCamera(50, 960 / 600, 0.01, 50); camera.position.set(0, 0.15, 1.0); camera.lookAt(0, 0.05, 0);
scene.add(new THREE.HemisphereLight(0xffffff, 0x334455, 1.2));
const dir = new THREE.DirectionalLight(0xffffff, 1.5); dir.position.set(1, 2, 2); scene.add(dir);
const relay = createA2ARelay({ roomName: () => q.get('room'), token: () => q.get('t'), baseUrl: q.get('app') });
const sent = [], httpReqs = [];
const open0 = relay.openStream.bind(relay);
relay.openStream = async (peer, port) => {
  const st = await open0(peer, port);
  const w = st.write.bind(st);
  st.write = (data) => { spy(data); return w(data); };
  return st;
};
function unmask(b) { // 客户端 WS 帧（掩码）：只解析文本帧
  try {
    if (b[0] !== 0x81) return;
    let len = b[1] & 0x7f, off = 2; if (len === 126) { len = (b[2] << 8) | b[3]; off = 4; }
    const mask = b.subarray(off, off + 4); off += 4;
    const p = new Uint8Array(len); for (let i = 0; i < len; i++) p[i] = b[off + i] ^ mask[i & 3];
    sent.push(JSON.parse(new TextDecoder().decode(p)));
  } catch (e) {}
}
function spy(b) {
  const head = new TextDecoder().decode(b.subarray(0, Math.min(b.length, 200)));
  if (/^(GET|POST) /.test(head)) httpReqs.push(head.split('\\r\\n')[0]);
  else unmask(b);
}
const cfg = parseDeskConfig(q.get('cfg'));
const log = [];
const desk = await createDesk({ file: { contentUrl: '' }, config: cfg, relay, fetchText: async () => '', document,
  t: (k) => XR_I18N.zh[k] || k, onStatus: (text, kind) => log.push(kind + ':' + text) });
scene.add(desk.object);
const c = desk.box.getCenter(new THREE.Vector3()); desk.object.position.copy(c).negate(); desk.object.position.y += 0.05;
renderer.setAnimationLoop(() => { desk.tick(1 / 60); renderer.render(scene, camera); });
window.__t = { desk, relay, sent, httpReqs, log, cfg };
</script>`;
await writeFile(join(OUT, "harness.html"), harness);

/* ---------- 浏览器 ---------- */
const browser = await chromium.launch({
  channel: "chrome", headless: true,
  args: ["--autoplay-policy=no-user-gesture-required", "--enable-unsafe-swiftshader", "--use-angle=swiftshader", "--mute-audio"],
});
const page = await browser.newPage({ viewport: { width: 960, height: 600 } });
page.on("console", (m) => { if (m.type() === "error" || m.type() === "warning") console.log("  [console." + m.type() + "]", m.text().slice(0, 200)); });
page.on("pageerror", (e) => console.log("  [pageerror]", String(e).slice(0, 300)));
const qs = new URLSearchParams({ room: String(roomId), t: humanToken, app: APP, cfg: JSON.stringify(cfg) });
await page.goto(`${origin}/harness.html?${qs}`);
await page.waitForFunction(() => window.__t && window.__t.desk, null, { timeout: 20000 });

/* B. 连接与画面 */
const connected = await page.waitForFunction(() => { const s = window.__t.desk.state(); return s && s.connected && s.liveActive && s.frames > 10; }, null, { timeout: 60000 })
  .then(() => true).catch(() => false);
const st = await page.evaluate(() => ({ state: window.__t.desk.state(), status: window.__t.desk.status(), http: window.__t.httpReqs, log: window.__t.log.slice(-6), sentTypes: [...new Set(window.__t.sent.map((m) => m.type))] }));
check("B1 经中继连接 + 收到画面（frames>10）", connected, JSON.stringify(st));
check("B2 换票走了 /authorize/api/browser(-login)", st.http.some((h) => h.includes("/authorize/api/browser ")) && st.http.some((h) => h.includes("/authorize/api/browser-login")), JSON.stringify(st.http));
check("B3 WS 握手路径 /remotedesk/ws?ticket=", st.http.some((h) => h.startsWith("GET /remotedesk/ws?ticket=")), JSON.stringify(st.http));
console.log("  format=" + st.state.format + " codec=" + st.state.codec + " " + st.state.width + "x" + st.state.height + " frames=" + st.state.frames + " platform=" + st.state.platform);
check("B4 有分辨率（1920/1280 宽）", st.state.width >= 1280, String(st.state.width));
const texKind = await page.evaluate(() => window.__t.desk.screen.userData.mediaKind);
check("B5 屏幕纹理已切到视频/画布", texKind === "video" || texKind === "jpeg", String(texKind));
await page.waitForTimeout(800);
await page.screenshot({ path: join(OUT, "desk.png") });
console.log("  screenshot: " + join(OUT, "desk.png"));

/* C. 输入 */
await page.evaluate(() => window.__t.desk.act("control"));
const took = await page.waitForFunction(() => window.__t.desk.state().controlEnabled === true, null, { timeout: 10000 }).then(() => true).catch(() => false);
check("C1 接管请求被服务端确认（controlEnabled）", took, JSON.stringify(await page.evaluate(() => window.__t.desk.status())));
await page.evaluate(() => { const d = window.__t.desk; d.pointerDown({ x: 0.5, y: 0.5 }); d.pointerMove({ x: 0.55, y: 0.45 }); d.pointerUp(null); d.wheel({ x: 0.5, y: 0.5 }, -120); });
await page.evaluate(() => { const d = window.__t.desk; d.act("keyboard"); d.key({ code: "KeyA", key: "a" }, true); d.key({ code: "KeyA", key: "a" }, false); d.key({ code: "Escape" }, true); });
await page.waitForTimeout(500);
const sent = await page.evaluate(() => window.__t.sent.map((m) => m.type + (m.button != null ? ":" + m.button + (m.down ? "down" : "up") : "")));
const need = ["takeover", "pointer", "button:0down", "button:0up", "scroll", "key"];
for (const n of need) check(`C2 隧道里出现 ${n}`, sent.some((s) => s.startsWith(n)), sent.join(","));
const focusedAfterEsc = await page.evaluate(() => window.__t.desk.isFocused());
check("C3 Esc 退出键盘焦点（不发远端）", focusedAfterEsc === false && !sent.includes("key:Escape"));
await page.evaluate(() => window.__t.desk.act("control"));
const released = await page.waitForFunction(() => window.__t.desk.state().controlEnabled === false, null, { timeout: 10000 }).then(() => true).catch(() => false);
check("C4 交回控制（仅观察）", released);
await page.evaluate(() => window.__t.desk.act("power"));
await page.waitForTimeout(300);
const off = await page.evaluate(() => ({ connected: window.__t.desk.state().connected, kind: window.__t.desk.screen.userData.mediaKind }));
check("C5 ⏻ 断开后回到状态面", off.connected === false && off.kind === "", JSON.stringify(off));

/* ---------- D. 真实房间页面（index.html → 3D → xr-main/xr-files 接线）：摆入的 desk 自动加载 ---------- */
{
  const page2 = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  page2.on("pageerror", (e) => console.log("  [page2 error]", String(e).slice(0, 300)));
  page2.on("console", (m) => { if (m.type() === "error" && !/404|favicon/.test(m.text())) console.log("  [page2 console]", m.text().slice(0, 200)); });
  await page2.addInitScript(([tk, un, rn]) => {
    localStorage.setItem("webharness.token", tk); localStorage.setItem("webharness.username", un); localStorage.setItem("webharness.roomName", rn);
  }, [humanToken, user, "fxgdesk-e2e"]);
  await page2.goto(APP + "/");
  await page2.waitForSelector("#view3dBtn:not(.hidden)", { timeout: 30000 });
  await page2.click("#view3dBtn");
  await page2.waitForFunction(() => window.__xrDebug && window.__xrDebug.files && window.__xrDebug.files()._dbg, null, { timeout: 60000 });
  const loaded = await page2.waitForFunction(() => {
    const d = window.__xrDebug.files()._dbg.desks();
    return d.length === 1 && d[0].state && d[0].state.connected && d[0].state.frames > 10;
  }, null, { timeout: 90000 }).then(() => true).catch(() => false);
  const info = await page2.evaluate(() => ({ desks: window.__xrDebug.files()._dbg.desks(), world: window.__xrDebug.files()._dbg.state().world }));
  check("D1 真实 3D 页面：摆入的 .fxgdesk 自动建显示器并连上流", loaded, JSON.stringify(info).slice(0, 300));
  await page2.waitForTimeout(1000);
  await page2.screenshot({ path: join(OUT, "room3d.png") });
  console.log("  screenshot: " + join(OUT, "room3d.png"));
  await page2.close();
}

await browser.close();
staticServer.close();
expose.kill();
console.log(failures ? `\n${failures} FAILED` : "\nALL PASS");
process.exit(failures ? 1 : 0);
