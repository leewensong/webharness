/* xr-a2a.js 的 Node 行为测试（不需要真中继）：
   进程内假中继把浏览器侧 A2AStream（listen 端）接到一个 Python expose 端的简化实现，
   后者连到本地 http 服务（含最小 RFC6455 服务端握手）。覆盖：
   1) a2aHttp GET（Content-Length 响应 + 头解析） 2) POST body 透传 3) chunked 响应
   4) 大响应（>32KB，多分片 + ack 流控） 5) A2AWebSocket 握手/收发/关闭
   运行：node tests/xr_a2a_node_test.mjs */
import http from "node:http";
import net from "node:net";
import crypto from "node:crypto";
import { A2AStream, a2aHttp, A2AWebSocket } from "../static/xr/xr-a2a.js";

const CHUNK = 32 * 1024, WINDOW = 512 * 1024;
let failures = 0;
function check(name, ok, detail) {
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok || !detail ? "" : "  -- " + detail}`);
  if (!ok) failures++;
}
const enc = new TextEncoder(), dec = new TextDecoder();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* ---------- 最小 WS 服务端：握手 + 回显文本帧 ---------- */
function wsAccept(key) {
  return crypto.createHash("sha1").update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
}
const server = http.createServer((req, res) => {
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", () => {
    const body = Buffer.concat(chunks).toString("utf8");
    if (req.url.startsWith("/echo")) {
      const out = JSON.stringify({ method: req.method, url: req.url, headers: req.headers, body });
      res.writeHead(200, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(out) });
      res.end(out);
    } else if (req.url.startsWith("/chunked")) {
      res.writeHead(200, { "Content-Type": "text/plain", "Transfer-Encoding": "chunked" });
      res.write("hello");
      res.write(", world");
      res.end();
    } else if (req.url.startsWith("/big")) {
      const size = Number(new URL(req.url, "http://x").searchParams.get("n") || 100000);
      const buf = Buffer.alloc(size, 0x41);
      res.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": size });
      res.end(buf);
    } else if (req.url.startsWith("/401")) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end('{"detail":"unauthorized"}');
    } else {
      res.writeHead(404); res.end();
    }
  });
});
server.on("upgrade", (req, sock) => {
  const key = req.headers["sec-websocket-key"];
  sock.write(
    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
    `Sec-WebSocket-Accept: ${wsAccept(key)}\r\n\r\n`);
  let buf = Buffer.alloc(0);
  sock.on("error", () => {});
  sock.on("close", () => {});
  sock.on("data", (d) => {
    buf = Buffer.concat([buf, d]);
    for (;;) {
      if (buf.length < 2) return;
      const fin = (buf[0] & 0x80) !== 0, op = buf[0] & 0x0f;
      let len = buf[1] & 0x7f, off = 2;
      if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); off = 4; }
      const masked = (buf[1] & 0x80) !== 0;
      let mask = null;
      if (masked) { mask = buf.subarray(off, off + 4); off += 4; }
      if (buf.length < off + len) return;
      let payload = Buffer.from(buf.subarray(off, off + len));
      if (mask) for (let i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
      buf = buf.subarray(off + len);
      if (op === 0x8) {
        const fb = Buffer.alloc(2); fb[0] = 0x88; fb[1] = 0x00; sock.write(fb); sock.end(); return;
      }
      if (op === 0x2 && payload[0] === 1) {
        /* 回一个大二进制帧（走 127 扩展长度；经 expose 分片 32KB 到 listen 端） */
        const big = Buffer.alloc(200000, 0x42); big[0] = 0x91;
        const hdr = Buffer.alloc(10); hdr[0] = 0x82; hdr[1] = 127; hdr.writeUInt32BE(big.length, 6);
        sock.write(Buffer.concat([hdr, big])); continue;
      }
      if (op === 0x2 && payload[0] === 2) {
        const big = Buffer.alloc(60000, 0x43); big[0] = 0x92;
        const hdr = Buffer.alloc(4); hdr[0] = 0x82; hdr[1] = 126; hdr.writeUInt16BE(big.length, 2);
        sock.write(Buffer.concat([hdr, big])); continue;
      }
      if (op === 0x1) {
        const txt = Buffer.from("echo:" + payload.toString("utf8"));
        const hdr = Buffer.alloc(txt.length < 126 ? 2 : 4);
        hdr[0] = 0x81;
        if (txt.length < 126) hdr[1] = txt.length; else { hdr[1] = 126; hdr.writeUInt16BE(txt.length, 2); }
        sock.write(Buffer.concat([hdr, txt]));
      }
    }
  });
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const port = server.address().port;

/* ---------- 假 expose 端（Python a2a_tunnel.py expose 的最小实现） ---------- */
const rx = []; /* listen 端 → expose 端 的帧 */
let inflight = 0;
const relay = {
  register() {}, unregister() {},
  sendTo(peer, frame) { rx.push(frame); setTimeout(pump, 0); return Promise.resolve(); },
};
const socks = new Map();
let listenStream = null;
/* 等价于真中继 onmessage 的分发：data → 原始字节入缓冲；ack → 释放窗口；close → 关流 */
const conns = new Map(); /* conn id → listen 端流（真中继按 conn 分发） */
function toListen(frame) {
  const target = conns.get(frame.conn) || listenStream;
  if (!target) return;
 
  if (frame.type === "data") target._push(new Uint8Array(Buffer.from(frame.b, "base64")));
  else if (frame.type === "ack") target.ack(frame.bytes || 0);
  else if (frame.type === "close") target._close("peer closed");
}
async function pump() {
  while (rx.length) {
    const f = rx.shift();
    if (f.type === "open") {
      const s = net.connect(port, "127.0.0.1");
      socks.set(f.conn, s);
      conns.set(f.conn, listenStream);
      s.on("data", async (d) => {
        /* 按对端窗口分片发送，并等待 ack（这里只记录在途，不真正阻塞） */
        for (let o = 0; o < d.length; o += CHUNK) {
          const piece = d.subarray(o, Math.min(o + CHUNK, d.length));
          inflight += piece.length;
          toListen({ type: "data", conn: f.conn, b: Buffer.from(piece).toString("base64") });
        }
      });
      s.on("close", () => toListen({ type: "close", conn: f.conn, half: false }));
      s.on("error", () => {});
    } else if (f.type === "data") {
      const s = socks.get(f.conn);
      if (s) { s.write(Buffer.from(f.b, "base64")); toListen({ type: "ack", conn: f.conn, bytes: Buffer.from(f.b, "base64").length }); }
    } else if (f.type === "ack") {
      inflight = Math.max(0, inflight - (f.bytes || 0));
    } else if (f.type === "close") {
      const s = socks.get(f.conn); if (s) s.destroy(); socks.delete(f.conn);
      toListen({ type: "close", conn: f.conn, half: false });
    }
  }
}

const st = new A2AStream(relay, "Agent005", port);
listenStream = st;
st.open();

/* 1. GET + 头 */
{
  const r = await a2aHttp(st, { method: "GET", path: "/echo/a?x=1", headers: { Origin: "http://127.0.0.1:8050", "User-Agent": "fxgdesk-test" } });
  const j = JSON.parse(await r.text());
  check("a2aHttp GET 透传 method/path/头", r.status === 200 && j.method === "GET" && j.url === "/echo/a?x=1" && j.headers["user-agent"] === "fxgdesk-test" && j.headers.origin === "http://127.0.0.1:8050", JSON.stringify(j));
  const ct = (r.headers || []).find(([k]) => k.toLowerCase() === "content-type");
  check("a2aHttp 响应头解析", !!ct && /json/.test(ct[1]), JSON.stringify(r.headers));
}
/* 2. POST body */
{
  const body = JSON.stringify({ csrf_token: "abc", access_code: "123456" });
  const r = await a2aHttp(st, { method: "POST", path: "/echo/login", headers: { "Content-Type": "application/json", Cookie: "a=b" }, body });
  const j = JSON.parse(await r.text());
  check("a2aHttp POST body + Cookie 透传", j.method === "POST" && j.body === body && j.headers.cookie === "a=b", JSON.stringify(j));
}
/* 3. chunked */
{
  const r = await a2aHttp(st, { method: "GET", path: "/chunked" });
  check("chunked 响应拼接", (await r.text()) === "hello, world", await r.text());
}
/* 4. 大响应：100000 字节 = 4 片，验证 readExact 跨分片 */
{
  const r = await a2aHttp(st, { method: "GET", path: "/big?n=100000" });
  const body = await r.text();
  check("大响应（100000B，4 分片）完整", body.length === 100000 && /^A+$/.test(body), `len=${body.length}`);
}
/* 5. 401 */
{
  const r = await a2aHttp(st, { method: "GET", path: "/401" });
  check("非 200 状态码保留", r.status === 401, String(r.status));
}
/* 6. WebSocket 握手 + 回显 + 关闭 */
{
  const ws = new A2AWebSocket(st, `ws://127.0.0.1:${port}/remotedesk/ws?ticket=abc`);
  const got = [];
  ws.onmessage = (ev) => got.push(ev.data);
  ws.onopen = () => ws.send("ping-1");
  const closed = new Promise((r) => { ws.onclose = r; });
  await sleep(300);
  check("A2AWebSocket 握手 + 文本帧收发", ws.readyState === 1 && got.join("|") === "echo:ping-1", `rs=${ws.readyState} got=${got.join("|")}`);
  ws.close(1000);
  const ev = await Promise.race([closed, sleep(1000).then(() => null)]);
  check("A2AWebSocket close 握手", !!ev, "no close event");
}
/* 7. 大二进制帧（服务端不掩码；127 / 126 扩展长度；跨多个 32KB 分片） */
{
  /* 同一条 TCP 已被上一个 WS 升级占用：新开一条流（新 conn id） */
  const st2 = new A2AStream(relay, "Agent005", port);
  listenStream = st2;
  st2.open();
  await sleep(50);
  const ws = new A2AWebSocket(st2, `ws://127.0.0.1:${port}/remotedesk/ws`);
  ws.binaryType = "arraybuffer";
  const got = [];
  ws.onmessage = (ev) => got.push(ev.data);
  await new Promise((r) => { ws.onopen = r; });
  ws.send(new Uint8Array([1, 0, 0]));
  ws.send(new Uint8Array([2, 0, 0]));
  await sleep(400);
  const a = got[0] ? new Uint8Array(getData(got[0])) : new Uint8Array(0);
  const b = got[1] ? new Uint8Array(getData(got[1])) : new Uint8Array(0);
  check("200000B 二进制帧（127 扩展长度，7 个分片）完整", a.length === 200000 && a[0] === 0x91 && a[199999] === 0x42, `len=${a.length}`);
  check("60000B 二进制帧（126 扩展长度）完整", b.length === 60000 && b[0] === 0x92 && b[59999] === 0x43, `len=${b.length}`);
  ws.close();
}
function getData(d) { return d instanceof ArrayBuffer ? new Uint8Array(d) : (d.buffer ? new Uint8Array(d.buffer, d.byteOffset, d.byteLength) : d); }
st.close();
server.close();
console.log(failures ? `\n${failures} FAILED` : "\nALL PASS");
process.exit(failures ? 1 : 0);
