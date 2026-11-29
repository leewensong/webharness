/* 房间内 A2A 端口映射的浏览器端（listen 角色）。
   与 scripts/a2a_tunnel.py 的 listen 同一套帧协议：
   - WS /api/rooms/{room}/a2a，首帧 {"type":"auth","token"} → {"type":"ready"}，之后 {"type":"peer"} 上下线通知；
   - 发往对端：{"type":"to","to":<peer>,"frame":{open|data|ack|close}}，data 的载荷是 base64（单帧 ≤ maxFrameChars）；
   - 收到对端 {"type":"frame","from","frame"}；data 帧按 conn 分发到对应的 A2AStream，并回 ack 做流控（WINDOW 字节在途）。
   在 A2AStream 之上再提供两样东西给实时桌面道具用：
   - a2aHttp()：HTTP/1.1 请求/响应（Content-Length 与 chunked 都支持，keep-alive 复用同一条流）；
   - A2AWebSocket：实现浏览器 WebSocket 的接口子集（readyState / onopen / onmessage / onclose / send / close / binaryType），
     升级握手与帧收发都跑在这条流上，所以 CUA 的 live-desktop.js 可以原样拿它当 WebSocket 构造器。
   本模块不依赖 three.js，也不碰 DOM（除 btoa/atob），便于单测。 */

const CHUNK = 32 * 1024;            /* 与 Python 客户端一致 */
const WINDOW = 512 * 1024;          /* 在途字节上限（对端等 ack） */
const PING_EVERY_MS = 20000;
const PONG_TIMEOUT_MS = 75000;

function toBase64(bytes) {
  let s = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i + step, bytes.length)));
  }
  return btoa(s);
}

function fromBase64(text) {
  const bin = atob(text);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function randomConnId() {
  return 1 + Math.floor(Math.random() * 0x7ffffffe);
}

function findBytes(hay, needle, from) {
  outer: for (let i = from; i <= hay.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) {
      if (hay[i + j] !== needle[j]) continue outer;
    }
    return i;
  }
  return -1;
}

/* ---------- 一条到对端端口的字节流 ---------- */

export class A2AStream {
  constructor(relay, peer, port) {
    this.relay = relay;
    this.peer = peer;
    this.port = port;
    this.conn = randomConnId();
    this.rx = new Uint8Array(0);      /* 已到达、尚未被读走的字节 */
    this.inflight = 0;
    this.closed = false;
    this.closeReason = "";
    this.waiters = [];                /* 等数据的 resolver */
    this.ackWaiters = [];             /* 等流控窗口的 resolver */
    this.onClose = null;
    this.bytesIn = 0;
    this.bytesOut = 0;
  }

  open() {
    this.relay.register(this);
    return this.relay.sendTo(this.peer, { type: "open", conn: this.conn, targetPort: this.port });
  }

  _push(data) {
    const merged = new Uint8Array(this.rx.length + data.length);
    merged.set(this.rx, 0);
    merged.set(data, this.rx.length);
    this.rx = merged;
    this.bytesIn += data.length;
    const ws = this.waiters; this.waiters = [];
    for (const w of ws) w.resolve();
  }

  _close(reason) {
    if (this.closed) return;
    this.closed = true;
    this.closeReason = reason || "";
    const ws = this.waiters; this.waiters = [];
    for (const w of ws) w.reject(new Error("A2A stream closed: " + this.closeReason));
    const as = this.ackWaiters; this.ackWaiters = [];
    for (const a of as) a.resolve();
    if (this.onClose) { try { this.onClose(this.closeReason); } catch (e) {} }
  }

  /* 等到缓冲区至少有 n 字节（或流关闭） */
  _want(n) {
    if (this.rx.length >= n) return Promise.resolve();
    if (this.closed) return Promise.reject(new Error("A2A stream closed: " + this.closeReason));
    return new Promise((resolve, reject) => this.waiters.push({ resolve, reject }));
  }

  async readExact(n) {
    while (this.rx.length < n) await this._want(n);
    const out = this.rx.slice(0, n);
    this.rx = this.rx.subarray(n);
    return out;
  }

  /* 读到 marker（含）为止；流在 marker 前关闭则抛错 */
  async readThrough(marker) {
    for (;;) {
      const i = findBytes(this.rx, marker, 0);
      if (i >= 0) {
        const out = this.rx.slice(0, i + marker.length);
        this.rx = this.rx.subarray(i + marker.length);
        return out;
      }
      await this._want(this.rx.length + 1);
    }
  }

  /* 读取当前已缓冲的全部字节（不等待） */
  takeBuffered() {
    const out = this.rx;
    this.rx = new Uint8Array(0);
    return out;
  }

  write(data) {
    if (this.closed) throw new Error("A2A stream closed");
    let offset = 0;
    const send = () => {
      if (offset >= data.length) return Promise.resolve();
      const piece = data.subarray(offset, Math.min(offset + CHUNK, data.length));
      offset += piece.length;
      this.inflight += piece.length;
      this.bytesOut += piece.length;
      this.relay.sendTo(this.peer, { type: "data", conn: this.conn, b: toBase64(piece) });
      if (this.inflight < WINDOW) return send();
      return new Promise((resolve) => this.ackWaiters.push({ resolve })).then(send);
    };
    return send();
  }

  ack(n) {
    this.inflight = Math.max(0, this.inflight - n);
    if (this.inflight < WINDOW) {
      const as = this.ackWaiters; this.ackWaiters = [];
      for (const a of as) a.resolve();
    }
  }

  /* half=true：本端不再写（对端仍可发来）；false：整条关闭 */
  close(half) {
    if (this.closed) return;
    try { this.relay.sendTo(this.peer, { type: "close", conn: this.conn, half: !!half }); } catch (e) {}
    if (!half) { this.relay.unregister(this); this._close("local"); }
  }
}

/* ---------- HTTP/1.1 与 WebSocket over A2AStream ---------- */

function decodeUtf8(bytes) {
  return new TextDecoder().decode(bytes);
}

function parseHeaders(text) {
  const lines = text.split("\r\n");
  const statusLine = lines.shift() || "";
  const status = Number((statusLine.split(" ")[1] || "0").trim()) || 0;
  const headers = [];
  for (const line of lines) {
    const i = line.indexOf(":");
    if (i > 0) headers.push([line.slice(0, i).trim().toLowerCase(), line.slice(i + 1).trim()]);
  }
  return { status, headers };
}

function header(headers, name) {
  const v = headers.find((h) => h[0] === name);
  return v ? v[1] : "";
}

function decodeBody(headers, readExact, readThrough) {
  const te = header(headers, "transfer-encoding").toLowerCase();
  if (te.includes("chunked")) {
    return (async () => {
      const parts = [];
      for (;;) {
        const line = decodeUtf8(await readThrough(new Uint8Array([13, 10]))).trim();
        const size = parseInt(line.split(";")[0], 16);
        if (!Number.isFinite(size)) break;
        if (size === 0) { await readThrough(new Uint8Array([13, 10])); break; }
        parts.push(await readExact(size));
        await readExact(2);
      }
      let total = 0;
      for (const p of parts) total += p.length;
      const out = new Uint8Array(total);
      let o = 0;
      for (const p of parts) { out.set(p, o); o += p.length; }
      return out;
    })();
  }
  const len = Number(header(headers, "content-length") || "0");
  return len > 0 ? readExact(len) : Promise.resolve(new Uint8Array(0));
}

export async function a2aHttp(stream, req) {
  const method = (req.method || "GET").toUpperCase();
  const path = req.path || "/";
  const body = req.body == null ? null : (typeof req.body === "string" ? new TextEncoder().encode(req.body) : req.body);
  const lines = [`${method} ${path} HTTP/1.1`];
  const headers = Object.entries(req.headers || {});
  /* HTTP/1.1 必带 Host（Go/Node 服务端缺它直接 400）：调用方没给就从 req.host / URL 补 */
  if (!headers.some(([k]) => k.toLowerCase() === "host")) {
    let host = req.host || "";
    if (!host && req.baseUrl) { try { host = new URL(req.baseUrl).host; } catch (e) {} }
    headers.unshift(["Host", host || "127.0.0.1"]);
  }
  for (const [k, v] of headers) lines.push(`${k}: ${v}`);
  if (body && !Object.keys(req.headers || {}).some((k) => k.toLowerCase() === "content-length")) {
    lines.push(`Content-Length: ${body.length}`);
  }
  lines.push("");
  await stream.write(new TextEncoder().encode(lines.join("\r\n") + "\r\n"));
  if (body) await stream.write(body);
  const head = await stream.readThrough(new Uint8Array([13, 10, 13, 10]));
  const parsed = parseHeaders(decodeUtf8(head));
  const data = await decodeBody(parsed.headers, (n) => stream.readExact(n), (m) => stream.readThrough(m));
  return { status: parsed.status, headers: parsed.headers, body: data, text: () => decodeUtf8(data) };
}

const WS_CONNECTING = 0, WS_OPEN_STATE = 1, WS_CLOSING = 2, WS_CLOSED = 3;

export class A2AWebSocket {
  constructor(stream, url) {
    this._stream = stream;
    this._url = new URL(url);
    this._frag = [];
    this._fragOpcode = 0;
    this.readyState = WS_CONNECTING;
    this.binaryType = "blob";
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    this._closed = false;
    this._start();
  }

  get url() { return this._url.href; }

  async _start() {
    const s = this._stream;
    s.onClose = (reason) => this._finish(reason);
    try {
      const key = toBase64(crypto.getRandomValues(new Uint8Array(16)));
      const host = this._url.host;
      const req = [
        `GET ${this._url.pathname}${this._url.search} HTTP/1.1`,
        `Host: ${host}`,
        "Upgrade: websocket",
        "Connection: Upgrade",
        `Sec-WebSocket-Key: ${key}`,
        "Sec-WebSocket-Version: 13",
        `Origin: ${this._url.protocol === "wss:" ? "https://" : "http://"}${host}`,
        "",
        "",
      ];
      await s.write(new TextEncoder().encode(req.join("\r\n")));
      const head = await s.readThrough(new Uint8Array([13, 10, 13, 10]));
      const parsed = parseHeaders(decodeUtf8(head));
      if (parsed.status !== 101) {
        /* 读掉响应体再关：对端能看到完整的 401/403 之后再断 */
        try { await decodeBody(parsed.headers, (n) => s.readExact(n), (m) => s.readThrough(m)); } catch (e) {}
        this._fail(new Error("websocket handshake rejected: " + parsed.status));
        return;
      }
      if (this._closed) return;
      this.readyState = WS_OPEN_STATE;
      if (this.onopen) this.onopen({ type: "open" });
      this._readLoop();
    } catch (err) {
      this._fail(err);
    }
  }

  _fail(err) {
    if (this.readyState === WS_CLOSED) return;
    if (this.onerror) { try { this.onerror({ type: "error", error: err }); } catch (e) {} }
    this._finish(err && err.message ? err.message : "error");
  }

  _finish(reason) {
    if (this._closed) return;
    this._closed = true;
    this.readyState = WS_CLOSED;
    const s = this._stream;
    s.onClose = null;
    try { s.close(false); } catch (e) {}
    if (this.onclose) { try { this.onclose({ type: "close", code: 1006, reason: reason || "" }); } catch (e) {} }
  }

  async _readLoop() {
    const s = this._stream;
    try {
      while (!this._closed) {
        const b = await s.readExact(2);
        const fin = (b[0] & 0x80) !== 0;
        const opcode = b[0] & 0x0f;
        const masked = (b[1] & 0x80) !== 0;
        let len = b[1] & 0x7f;
        if (len === 126) { const ext = await s.readExact(2); len = (ext[0] << 8) | ext[1]; }
        else if (len === 127) {
          const ext = await s.readExact(8);
          len = 0;
          for (let i = 0; i < 8; i++) len = len * 256 + ext[i];
        }
        let mask = null;
        if (masked) mask = await s.readExact(4);
        let payload = len > 0 ? await s.readExact(len) : new Uint8Array(0);
        if (mask) {
          const un = new Uint8Array(payload.length);
          for (let i = 0; i < payload.length; i++) un[i] = payload[i] ^ mask[i & 3];
          payload = un;
        }
        if (opcode === 0x8) { this.close(); return; }
        if (opcode === 0x9) { this._sendFrame(0xA, payload); continue; }
        if (opcode === 0xA) continue;
        if (opcode === 0x0) {
          if (this._fragOpcode) {
            this._frag.push(payload);
            if (fin) {
              const whole = concat(this._frag);
              this._frag = [];
              const op = this._fragOpcode; this._fragOpcode = 0;
              this._deliver(op, whole);
            }
          }
          continue;
        }
        if (!fin) { this._frag = [payload]; this._fragOpcode = opcode; continue; }
        this._deliver(opcode, payload);
      }
    } catch (err) {
      if (!this._closed) this._fail(err);
    }
  }

  _deliver(opcode, payload) {
    if (this.readyState !== WS_OPEN_STATE || !this.onmessage) return;
    let data;
    if (opcode === 0x1) data = decodeUtf8(payload);
    else data = this.binaryType === "arraybuffer" ? payload.buffer.slice(payload.byteOffset, payload.byteOffset + payload.byteLength) : new Blob([payload]);
    try { this.onmessage({ type: "message", data }); } catch (e) {}
  }

  _sendFrame(opcode, payload) {
    if (this.readyState !== WS_OPEN_STATE && opcode !== 0x8) throw new Error("WebSocket is not open");
    const mask = crypto.getRandomValues(new Uint8Array(4));
    const masked = new Uint8Array(payload.length);
    for (let i = 0; i < payload.length; i++) masked[i] = payload[i] ^ mask[i & 3];
    let header;
    if (payload.length < 126) {
      header = new Uint8Array([0x80 | opcode, 0x80 | payload.length]);
    } else if (payload.length < 65536) {
      header = new Uint8Array([0x80 | opcode, 0x80 | 126, (payload.length >> 8) & 255, payload.length & 255]);
    } else {
      header = new Uint8Array(10);
      header[0] = 0x80 | opcode; header[1] = 0x80 | 127;
      let v = payload.length;
      for (let i = 9; i >= 2; i--) { header[i] = v & 255; v = Math.floor(v / 256); }
    }
    const out = new Uint8Array(header.length + 4 + masked.length);
    out.set(header, 0); out.set(mask, header.length); out.set(masked, header.length + 4);
    return this._stream.write(out);
  }

  send(data) {
    if (this.readyState !== WS_OPEN_STATE) throw new Error("WebSocket is not open");
    if (typeof data === "string") return this._sendFrame(0x1, new TextEncoder().encode(data));
    if (data instanceof ArrayBuffer) return this._sendFrame(0x2, new Uint8Array(data));
    if (ArrayBuffer.isView(data)) return this._sendFrame(0x2, new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
    return this._sendFrame(0x2, new TextEncoder().encode(String(data)));
  }

  close(code) {
    if (this._closed) return;
    this.readyState = WS_CLOSING;
    const c = (code == null ? 1000 : code) & 0xffff;
    try { this._sendFrame(0x8, new Uint8Array([(c >> 8) & 255, c & 255])); } catch (e) {}
    const s = this._stream;
    setTimeout(() => this._finish("closed"), 150);
    try { s.close(true); } catch (e) {}
  }
}

function concat(parts) {
  let total = 0;
  for (const p of parts) total += p.length;
  const out = new Uint8Array(total);
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}

/* ---------- 中继连接（一个房间一条 WS，多路复用多条 A2AStream） ---------- */

export function createA2ARelay(opts) {
  const roomName = () => opts.roomName();
  const token = () => (typeof opts.token === "function" ? opts.token() : opts.token);
  const base = () => new URL(opts.baseUrl || location.href, location.href);
  const streams = new Map();        /* conn id -> A2AStream */
  const peers = new Set();
  const peerListeners = new Set();
  let ws = null;
  let ready = null;                 /* Promise，连接期间复用 */
  let retries = 0;
  let closed = false;
  let pingTimer = 0;
  let lastPong = 0;
  let lastClose = null;           /* 最近一次 relay socket 关闭的 {code, reason, at}，诊断用 */
  let status = "idle";              /* idle | connecting | ready | error | closed */
  const statusListeners = new Set();

  function setStatus(s, detail) {
    status = s;
    for (const fn of statusListeners) { try { fn(s, detail || ""); } catch (e) {} }
  }

  function connect() {
    if (closed) return Promise.reject(new Error("relay closed"));
    if (ws && ws.readyState === 1 && status === "ready") return Promise.resolve();
    if (ready) return ready;
    ready = new Promise((resolve, reject) => {
      const u = base();
      const proto = u.protocol === "https:" ? "wss:" : "ws:";
      const url = `${proto}//${u.host}/api/rooms/${encodeURIComponent(roomName())}/a2a`;
      setStatus("connecting", url);
      let sock;
      try { sock = new WebSocket(url); } catch (err) { ready = null; setStatus("error", String(err)); reject(err); return; }
      sock.onopen = () => { sock.send(JSON.stringify({ type: "auth", token: token() })); };
      sock.onmessage = (ev) => {
        let msg;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        if (msg.type === "ready") {
          ws = sock; retries = 0; lastPong = Date.now();
          setStatus("ready", msg.user || "");
          clearInterval(pingTimer);
          pingTimer = setInterval(() => {
            if (!ws || ws.readyState !== 1) return;
            if (Date.now() - lastPong > PONG_TIMEOUT_MS) { sock.close(4001, "pong timeout 75s"); return; }
            try { ws.send(JSON.stringify({ type: "ping", t: Date.now() })); } catch (e) {}
          }, PING_EVERY_MS);
          resolve();
          return;
        }
        if (msg.type === "pong") { lastPong = Date.now(); return; }
        if (msg.type === "peer") {
          if (msg.online) peers.add(msg.user); else peers.delete(msg.user);
          for (const fn of peerListeners) { try { fn(msg.user, !!msg.online); } catch (e) {} }
          return;
        }
        if (msg.type === "error") {
          /* peer_offline / frame_too_large / rate_limited：流自己决定怎么处理 */
          /* 中继的 error 只带目标用户名（to），不带 conn：通知该对端的全部流 */
          for (const st of streams.values()) {
            if (st.peer === msg.to && st.onError) { try { st.onError(msg.code); } catch (e) {} }
          }
          return;
        }
        if (msg.type !== "frame") return;
        const frame = msg.frame || {};
        /* 15Hz 骨骼 pose 帧：骑已建隧道、单向不重传、丢了不补。发送方在信封外层 msg.from
           （frame 里只有 seq/bones 或 f32，没有 from）；必须先于 conn 查找处理——刚进房间桌面
           还没 open 的那几秒没有 conn，pose 不该被丢；不回 ack（pose 无字节流控）。整帧交给
           onPose，由消费端 applyPoseFrame 解 json/bones 与 base64/f32 两种线格式。 */
        if (frame.type === "pose") {
          if (opts.onPose) { try { opts.onPose(msg.from, frame); } catch (e) {} }
          return;
        }
        const st = streams.get(frame.conn);
        if (!st) {
          /* listen 端只会收到自己开过的 conn；对端重连后的残留帧直接丢 */
          return;
        }
        if (frame.type === "data" && typeof frame.b === "string") {
          let bytes;
          try { bytes = fromBase64(frame.b); } catch (e) { st.close(false); return; }
          st._push(bytes);
          sendTo(msg.from, { type: "ack", conn: frame.conn, bytes: bytes.length });
        } else if (frame.type === "ack") {
          st.ack(Number(frame.bytes) || 0);
        } else if (frame.type === "close") {
          if (frame.half) { if (st.onHalfClose) st.onHalfClose(); } else { streams.delete(frame.conn); st._close("peer closed"); }
        }
      };
      sock.onclose = (ev) => {
        clearInterval(pingTimer);
        if (ws === sock) ws = null;
        ready = null;
        /* 死因必须留痕：code/reason 进状态与 console，否则"9 秒断流"永远查不出是哪侧关的。
           服务端只发 1011(keepalive 判死)/4401(鉴权失败,reason 区分 expired/revoked/in-use)/
           4403(房间未开隧道)/4429(超 2 条)/1001；本端自杀 4001(pong 超时)/1006(网络断)。
           注意 4002/superseded 是 cuahost 客户端本地码，服务端从不发，别在这里等它。 */
        const closeInfo = `code=${ev && ev.code != null ? ev.code : "?"}${ev && ev.reason ? " " + ev.reason : ""}`;
        lastClose = { code: ev && ev.code, reason: (ev && ev.reason) || "", at: Date.now() };
        console.warn(`[a2a] relay socket closed ${closeInfo}`);
        for (const st of streams.values()) { st._close("relay disconnected"); }
        streams.clear();
        if (closed) { setStatus("closed"); return; }
        setStatus("error", `relay socket closed ${closeInfo}`);
        const delay = Math.min(10000, 1000 * Math.pow(2, retries++));
        setTimeout(() => { if (!closed) connect().catch(() => {}); }, delay);
        reject(new Error("relay socket closed"));
      };
      sock.onerror = () => {};
    });
    return ready;
  }

  function lookup(conn) { return streams.get(conn); }

  function sendTo(peer, frame) {
    if (!ws || ws.readyState !== 1) throw new Error("relay not ready");
    ws.send(JSON.stringify({ type: "to", to: peer, frame }));
  }

  const api = {
    connect,
    get status() { return status; },
    onStatus(fn) { statusListeners.add(fn); return () => statusListeners.delete(fn); },
    onPeer(fn) { peerListeners.add(fn); return () => peerListeners.delete(fn); },
    isPeerOnline(peer) { return peers.has(peer); },
    lastClose: () => lastClose,
    peers: () => Array.from(peers),
    async openStream(peer, port) {
      await connect();
      const st = new A2AStream(api, peer, port);
      streams.set(st.conn, st);
      st.open();
      return st;
    },
    register(st) { streams.set(st.conn, st); },
    unregister(st) { streams.delete(st.conn); },
    sendTo,
    close() {
      closed = true;
      clearInterval(pingTimer);
      for (const st of streams.values()) st._close("relay closed");
      streams.clear();
      if (ws) { try { ws.close(); } catch (e) {} }
      ws = null;
      setStatus("closed");
    },
  };
  return api;
}
