/* 实时桌面道具（FXGDesk）：.fxgdesk 文件 → 房间里的一台显示器，屏幕贴 CUA 实时桌面视频流。
   链路：本页面自己当 A2A listen 端（xr-a2a.js，经房间中继）→ 对端 CUA（expose）的 remotedesk；
   画面：离屏 <video>（MSE/fMP4）或 <canvas>（JPEG 回落）→ 屏幕纹理；
   输入：射线命中屏幕 → uv → 归一化 pointer/button/scroll；键盘 → key；走 vendored CUA 播放器，
   门控与 2D tester 一致（仅人类接管时发送）。访问码只存内存，经 /authorize/api/browser-login 换 8h 票据。 */

import * as THREE from "three";
import { a2aHttp, A2AWebSocket } from "./xr-a2a.js";
import "./cua-live-desktop.js";

import { DESK_SHAPES, deskMetrics, deskNavMetrics } from "./xr-desk-shape.js";
export { DESK_SHAPES, deskMetrics, deskNavMetrics };

const DEFAULT_METRICS = deskMetrics("desktop");
const FW = DEFAULT_METRICS.FW, FD = DEFAULT_METRICS.FD, BEZEL = DEFAULT_METRICS.BEZEL;
const SW = DEFAULT_METRICS.SW, SH = DEFAULT_METRICS.SH, CH = DEFAULT_METRICS.CH, FH = DEFAULT_METRICS.FH;
const SCREEN_Y = DEFAULT_METRICS.SCREEN_Y, CTRL_Y = DEFAULT_METRICS.CTRL_Y;
const NECK_W = DEFAULT_METRICS.NECK_W, NECK_H = DEFAULT_METRICS.NECK_H;
const BASE_H = DEFAULT_METRICS.BASE_H, BASE_D = DEFAULT_METRICS.BASE_D, BASE_W = DEFAULT_METRICS.BASE_W;
const CTRL_PX_W = DEFAULT_METRICS.CTRL_PX_W, CTRL_PX_H = DEFAULT_METRICS.CTRL_PX_H;
const BTN_W = 150, BTN_GAP = 14, BTN_X0 = 10;
const FRAME_COLOR = 0x1c2230;
const RETRY_MS = [3000, 5000, 8000, 10000];

function clamp01(v) { return Math.min(1, Math.max(0, Number(v) || 0)); }

/* 解析 .fxgdesk：{peer, port, accessCode?, maxWidth?(废弃兼容), fps?(显示兜底), title?}
   分辨率/帧率由云端 CUA 启动时 pin，观看端不再协商。 */
export function parseDeskConfig(text) {
  let raw;
  try { raw = JSON.parse(text); } catch (e) { throw new Error("fxgdesk: not JSON"); }
  const cfg = {
    peer: typeof raw.peer === "string" ? raw.peer.trim() : "",
    port: Number(raw.port),
    accessCode: raw.accessCode == null ? "" : String(raw.accessCode),
    maxWidth: [1280, 1920].includes(Number(raw.maxWidth)) ? Number(raw.maxWidth) : 1280,
    fps: Math.min(30, Math.max(5, Number(raw.fps) || 30)), /* 仅显示兜底：真实 fps 以 meta 为准 */
    title: typeof raw.title === "string" ? raw.title.trim().slice(0, 40) : "",
    /* 屏形：desktop|laptop|tablet|phone；aspect 是宽/高，给了就以它为准（手机竖屏 0.46 左右） */
    shape: DESK_SHAPES[raw.shape] ? raw.shape : "desktop",
    aspect: Number(raw.aspect) > 0 ? Math.min(4, Math.max(0.25, Number(raw.aspect))) : 0,
  };
  if (!cfg.peer || !Number.isInteger(cfg.port) || cfg.port < 1 || cfg.port > 65535) {
    throw new Error("fxgdesk: peer/port invalid");
  }
  return cfg;
}

export async function createDesk(opts) {
  const t = opts.t || ((k) => k);
  const cfg = opts.config || parseDeskConfig(await opts.fetchText(opts.file.contentUrl));
  /* 几何按这张桌自己的屏形算：手机竖屏、平板 4:3、笔记本 16:10 都各是各的形状。
     下面解构即遮蔽模块级默认值，函数内部的绘制与命中测试都自动跟着走。 */
  const {
    FW, FD, BEZEL, SW, SH, CH, FH, SCREEN_Y, CTRL_Y,
    NECK_W, NECK_H, BASE_H, BASE_D, BASE_W, CTRL_PX_W, CTRL_PX_H,
  } = deskMetrics(cfg.shape, cfg.aspect);
  const relay = opts.relay;
  const Cua = globalThis.CuaLiveDesktop;
  if (!relay || !Cua) throw new Error("desk: relay/player unavailable");
  const origin = `http://127.0.0.1:${cfg.port}`;

  /* ---------- 离屏媒体元素与播放器控制器 ---------- */
  const doc = opts.document || document;
  const video = doc.createElement("video");
  video.muted = true; video.playsInline = true; video.autoplay = true;
  video.setAttribute("playsinline", "");
  const jpegCanvas = doc.createElement("canvas");
  jpegCanvas.width = 1280; jpegCanvas.height = 720;
  const stage = doc.createElement("div"); /* DOM 输入面占位：播放器会绑定事件，但道具输入走公开方法注入 */
  stage.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1280, height: 720, right: 1280, bottom: 720, x: 0, y: 0 });

  let stream = null, controller = null, ticket = "";
  /* 免票隧道：probeOpen() 通过（GET /remotedesk/ 2xx/3xx）= 这台开了 CUA_TRUST_TUNNEL_DESK，
     此时门票为空是合法的，要显式告诉播放器，否则它会按「没登录测试台」直接拒流。 */
  let trustTunnel = false;
  /* 最近一次换票失败原因（换票是可选的，失败不抛，但要留着给「ws 秒关」兜底显示） */
  let startLoginErr = "";
  let lastFrames = 0;   /* 当前这轮连接的帧数（0 帧就断 = 鉴权/能力问题） */
  let disposed = false, connecting = false, reconnectTimer = 0, retryIdx = 0;
  let controlling = false, focused = false;
  /* 最后一次注入的屏幕坐标（0–1，v 向下）；抬起没有命中时回到这里而不是屏幕中心 */
  let lastPointer = null;
  let lastStatus = "", lastKind = "", lastState = null;
  let onScreenTex = null; /* 当前屏幕纹理（video / jpeg canvas / 状态画布） */

  /* ---------- 端到端延迟（旁路观测，不改 vendored 播放器） ----------
     播放器每帧的 fMP4 头里带 epoch_ms（云端编码时刻）。这里包一层 WebSocket，
     在把消息交给播放器之前顺带读一下 epoch_ms，再用「本地墙钟 - epoch_ms + 缓冲领先量」
     估算玻璃到玻璃的延迟。单调钟换算避免系统时间跳变影响展示。 */
  const perfNow = (() => {
    const p = (opts.window && opts.window.performance) || (typeof performance !== "undefined" ? performance : null);
    if (!p || typeof p.now !== "function") return null;
    return () => p.now();
  })();
  const clockBase = { date: Date.now(), perf: perfNow ? perfNow() : 0 };
  function nowWall() {
    if (!perfNow) return Date.now();
    return clockBase.date + (perfNow() - clockBase.perf);
  }
  let lastEpochMs = 0;      /* 最近一帧 fMP4 头的服务端时间 */
  let lastFrameAt = 0;      /* 收到该帧的本地墙钟 */
  /* 两端时钟不一定同步：007 实测云端比 Mac 快 214 ms（35 s 内漂移仅 9 ms，是稳定偏移）。
     直接拿 nowWall() - epoch_ms 会把这段偏差算进（或抵掉）延迟。这里用「到达 - epoch_ms」
     的最小值当偏差估计：网络单程不可能为负，min 就是「最快那一帧的单程 + 时钟差」，
     逐步收敛后把时钟差分离出去，剩下的才是真实转发延迟 + 缓冲领先量。 */
  const SKEW_WINDOW = 40;
  let skewSamples = [];
  let skewMs = 0;
  let liveFps = 0;          /* meta 帧上报的配置帧率（0.3.22 起由云端 pin，忽略观看端请求） */
  /* 实测帧率：meta 的 fps 是「配置值」，不等于真正到手的帧数（005 实测 f141 meta=30、真实 9.5）。
     状态条一律显示实测值，否则永远看不出采集在掉速。 */
  let meaFps = 0, fpsWinStart = 0, fpsWinN = 0;
  /* 诊断：最近一条二进制帧的样本数/类型/前 24 字节，用来判断 trun 解析到底吃没吃到 */
  let dbgSamples = 0, dbgKind = "", dbgHead = "";
  /* 样本解析连续失败时不要把「解析不出来」伪装成「画面很慢」：攒到第 3 帧还是 0 就标记存疑，
     状态条显示 `fps?`，让人知道这个数字不可信（005 的建议，错得安静比错得明显更危险）。 */
  let fpsZeroRun = 0, fpsSuspect = false;
  function headHex(bytes) {
    let out = "";
    for (let k = 0; k < Math.min(24, bytes.length); k++) out += bytes[k].toString(16).padStart(2, "0");
    return out;
  }
  /* avc-fmp4 是「一消息 = 一个 fragment（100ms）= 多个样本」，按消息数当帧数会系统性低报约 3 倍
     （f141 实测 9.8 msg/s 其实是 29 fps）。所以这里必须取 trun.sample_count 求和；jpeg 后端一消息一帧。 */
  function hasAscii(bytes, s) {
    const n = bytes.length, k = s.length;
    for (let p = 0; p + k <= n; p++) {
      let hit = true;
      for (let q = 0; q < k; q++) if (bytes[p + q] !== s.charCodeAt(q)) { hit = false; break; }
      if (hit) return true;
    }
    return false;
  }
  function fmp4SampleCount(bytes) {
    try {
      const u8 = bytes, dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
      const boxes = (start, end) => {
        const out = []; let p = start;
        while (p + 8 <= end) {
          let size = dv.getUint32(p, false);
          const type = String.fromCharCode(u8[p + 4], u8[p + 5], u8[p + 6], u8[p + 7]);
          if (size === 0) size = end - p;
          if (size < 8) break;
          out.push({ type, body: p + 8, end: Math.min(end, p + size) });
          p += size;
        }
        return out;
      };
      /* 兜底：CUA 的 fMP4 分片在隧道里可能出现「首个 moof 的 size 字段被吃掉」的错位
         （实测 head = 6d6f6f66 00000010 6d666864…，即从 'moof' 开始、少了前 4 字节 size），
         盒遍历会对不齐。这里不依赖对齐，直接扫 'trun' 的 4 字节类型标记：
         trun 布局 = size(4) 'trun'(4) version+flags(4) sample_count(4) → 类型起点 +8 即样本数。 */
      const scanTrun = () => {
        for (let p = 0; p + 12 <= u8.byteLength; p++) {
          if (u8[p] === 0x74 && u8[p + 1] === 0x72 && u8[p + 2] === 0x75 && u8[p + 3] === 0x6e) {
            const n = dv.getUint32(p + 8, false);
            if (n > 0 && n < 1000) return n;
          }
        }
        return 0;
      };
      for (const moof of boxes(0, u8.byteLength)) {
        if (moof.type !== "moof") continue;
        for (const traf of boxes(moof.body, moof.end)) {
          if (traf.type !== "traf") continue;
          for (const trun of boxes(traf.body, traf.end)) {
            if (trun.type !== "trun") continue;
            const n = dv.getUint32(trun.body + 4, false); /* version+flags 4B 之后是 sample_count */
            if (n > 0 && n < 1000) return n;
          }
        }
      }
      return scanTrun();
    } catch (e) { /* 解析失败按 1 帧算，不阻塞画面 */ }
    return 0;
  }
  /* n > 0：真实帧数；n < 0：这条消息读不出样本（视为不可信，不计数）；n === 0：init-only 段（ftyp/moov），
     一个视频帧都没有，必须按 0 计——按 1 计的话每次 gap/重连都会给状态条塞一个假帧。 */
  function noteFrame(t, n) {
    if (n <= 0) return;
    if (!fpsWinStart) fpsWinStart = t;
    fpsWinN += n;
    const dt = t - fpsWinStart;
    if (dt >= 1000) {
      meaFps = Math.round((fpsWinN * 1000 / dt) * 10) / 10;
      fpsWinStart = t; fpsWinN = 0;
      drawControls();
    }
  }
  function peekFrame(data) {
    if (typeof data === "string") {
      /* 文本帧：meta 里的 fps 才是云端实际在跑的帧率 */
      try {
        const msg = JSON.parse(data);
        if (msg && msg.type === "meta" && Number(msg.fps) > 0) liveFps = Number(msg.fps);
      } catch (e) { /* 非 JSON 文本忽略 */ }
      return;
    }
    if (!(data instanceof ArrayBuffer) || !Cua.parseBinaryFrame) return;
    let f = null;
    try { f = Cua.parseBinaryFrame(data); } catch (e) { return; }
    const h = f && f.header;
    if (!h) return;
    /* jpeg 后端的帧头只有 width/height/seq，没有 epoch_ms；以前在这里一刀切 return，
       结果 jpeg（Android / 只读 Mac）的实测帧率、帧龄、「画面停滞」判据全部失效，probe 也一直全零。
       epoch_ms 只影响延迟估算，缺了就不算延迟，帧照样计。 */
    const epoch = Number(h.epoch_ms) || 0;
    /* reset=true = 新的一段（init segment / gap 后重连）。005 实测过「gap 之后 7 个 fragment 挤在 34ms 内」，
       跨段累计会让那个窗口的帧率虚高一截，所以分段就重开统计窗口，宁可从 0 起算。 */
    if (h.reset) { fpsWinStart = 0; fpsWinN = 0; }
    if (epoch > 0) lastEpochMs = epoch;
    lastFrameAt = nowWall();
    /* CUA 0.5.12 起 header 直接给 samples（服务端已按 trun 算好）；
       老 host 没有这个字段时再自己扫 trun（隧道里首个 moof 的 size 曾缺失，见 fmp4SampleCount 注释）。 */
    let n = 1;
    if (f.kind === "fmp4") {
      const hs = Number(h.samples);
      if (hs > 0) n = hs;
      else {
        const c = fmp4SampleCount(f.payload);
        n = c > 0 ? c : (hasAscii(f.payload, "moof") ? -1 : 0); /* 有 moof 读不出 = 不可信；没 moof = init-only */
      }
    }
    dbgSamples = n; dbgKind = f.kind; dbgHead = headHex(f.payload);
    if (f.kind === "fmp4") {
      if (n > 0) { fpsZeroRun = 0; fpsSuspect = false; }
      else if (n < 0 && ++fpsZeroRun >= 3) fpsSuspect = true; /* init-only（n=0）不参与存疑判定 */
    }
    noteFrame(lastFrameAt, n);
    const oneWay = epoch > 0 ? lastFrameAt - epoch : NaN;
    if (oneWay > -5000 && oneWay < 30000) {
      skewSamples.push(oneWay);
      if (skewSamples.length > SKEW_WINDOW) skewSamples.shift();
      skewMs = Math.min(...skewSamples);
    }
  }
  function bufferedAheadSec() {
    try {
      if (!video.buffered || !video.buffered.length) return 0;
      return Math.max(0, video.buffered.end(video.buffered.length - 1) - video.currentTime);
    } catch (e) { return 0; }
  }
  /* 返回 { ms, rawMs, aheadMs } 或 null（未连/无帧/时钟偏差过大）
     rawMs 是「本地墙钟 - 云端 epoch」的原始差（含时钟偏差）；
     ms 已扣掉滑窗最小值（最乐观的单程），显示的是当前这一帧相对基线的额外延迟 + 缓冲领先量。 */
  function latencyMs() {
    if (!lastEpochMs || !(lastState && lastState.connected)) return null;
    if (lastFrameAt && nowWall() - lastFrameAt > 3000) return null; /* 画面已停滞，延迟数字没有意义 */
    const raw = nowWall() - lastEpochMs;
    if (!(raw > -5000 && raw < 30000)) return null; /* 两端时钟明显不同步时不展示，避免误导 */
    const ahead = bufferedAheadSec();
    return { ms: Math.max(0, raw - skewMs) + ahead * 1000, rawMs: raw, skewMs, aheadMs: ahead * 1000 };
  }

  /* ---------- 几何 ---------- */
  const root = new THREE.Group();
  const frameMat = new THREE.MeshStandardMaterial({ color: FRAME_COLOR, roughness: 0.55, metalness: 0.15 });
  /* 手机 / Android 是「一块手持屏」，不是缩小版显示器：机身用圆角，脖子和底座都不装。
     以前这两档也套了显示器外壳（细颈 + 小底座），3D 里一眼就是"没做完"。
     数值仍走 deskMetrics（比例、边框、控制条不变），只是外形换成人手能拿的样子。 */
  const HANDSET = cfg.shape === "android" || cfg.shape === "phone";
  function roundedRectShape(w, h, r) {
    const x = -w / 2, y = -h / 2, s = new THREE.Shape();
    s.moveTo(x + r, y);
    s.lineTo(x + w - r, y); s.quadraticCurveTo(x + w, y, x + w, y + r);
    s.lineTo(x + w, y + h - r); s.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    s.lineTo(x + r, y + h); s.quadraticCurveTo(x, y + h, x, y + h - r);
    s.lineTo(x, y + r); s.quadraticCurveTo(x, y, x + r, y);
    return s;
  }
  const frame = HANDSET
    ? new THREE.Mesh((() => {
      const g = new THREE.ExtrudeGeometry(roundedRectShape(FW, FH, Math.min(FW, FH) * 0.09), { depth: FD, bevelEnabled: false, curveSegments: 8 });
      g.translate(0, 0, -FD / 2);
      return g;
    })(), frameMat)
    : new THREE.Mesh(new THREE.BoxGeometry(FW, FH, FD), frameMat);
  frame.userData.mediaPart = "frame";
  root.add(frame);

  const statusCanvas = doc.createElement("canvas");
  statusCanvas.width = 960; statusCanvas.height = 540;
  const statusTex = new THREE.CanvasTexture(statusCanvas);
  statusTex.colorSpace = THREE.SRGBColorSpace;
  const screenMat = new THREE.MeshBasicMaterial({ map: statusTex, toneMapped: false });
  const screen = new THREE.Mesh(new THREE.PlaneGeometry(SW, SH), screenMat);
  screen.position.set(0, SCREEN_Y, FD / 2 + 0.001);
  screen.userData.mediaPart = "screen";
  root.add(screen);

  const ctrlCanvas = doc.createElement("canvas");
  ctrlCanvas.width = CTRL_PX_W; ctrlCanvas.height = CTRL_PX_H;
  const ctrlTex = new THREE.CanvasTexture(ctrlCanvas);
  ctrlTex.colorSpace = THREE.SRGBColorSpace;
  ctrlTex.minFilter = THREE.LinearFilter; ctrlTex.magFilter = THREE.LinearFilter;
  const ctrl = new THREE.Mesh(new THREE.PlaneGeometry(SW, CH), new THREE.MeshBasicMaterial({ map: ctrlTex, toneMapped: false }));
  ctrl.position.set(0, CTRL_Y, FD / 2 + 0.001);
  ctrl.userData.mediaPart = "controls";
  root.add(ctrl);

  /* ---------- 安卓导航键（机身右侧竖排 dock） ----------
     Android 宿主本来就认 {type:'android_key', keycode}（见 cua-live-desktop.js），
     但 3D 里一直没有入口：只能点屏幕，回退/主屏/任务按不到，App 一卡死就出不来。
     这里按模拟器右侧工具栏的排法做一条竖排按钮（电源 26 / 音量+ 24 / 音量- 25 /
     返回 4 / 主屏 3 / 任务 187），只在 shape=android 的桌面上出现。 */
  const NAV_DEFS = cfg.shape === "android" ? [
    { id: "nav-power", keycode: 26, glyph: "power", label: "deskNavPower" },
    { id: "nav-volup", keycode: 24, glyph: "volup", label: "deskNavVolUp" },
    { id: "nav-voldn", keycode: 25, glyph: "voldn", label: "deskNavVolDown" },
    { id: "nav-back", keycode: 4, glyph: "back", label: "deskNavBack" },
    { id: "nav-home", keycode: 3, glyph: "home", label: "deskNavHome" },
    { id: "nav-recents", keycode: 187, glyph: "recents", label: "deskNavRecents" },
  ] : [];
  /* 画布像素高度按几何比例算，别让贴图被拉成椭圆（176:1017 ≈ NAV_W:NAV_H） */
  const NAV_PX_W = 176;
  const { NAV_W, NAV_H, NAV_X, NAV_Y } = deskNavMetrics({ SW, SH, FW, FH });
  const NAV_PX_H = Math.max(240, Math.round(NAV_PX_W * NAV_H / NAV_W));
  let navCanvas = null, navTex = null, navMesh = null;
  if (NAV_DEFS.length) {
    navCanvas = doc.createElement("canvas");
    navCanvas.width = NAV_PX_W; navCanvas.height = NAV_PX_H;
    navTex = new THREE.CanvasTexture(navCanvas);
    navTex.colorSpace = THREE.SRGBColorSpace;
    navTex.minFilter = THREE.LinearFilter; navTex.magFilter = THREE.LinearFilter;
    navMesh = new THREE.Mesh(new THREE.PlaneGeometry(NAV_W, NAV_H),
      new THREE.MeshBasicMaterial({ map: navTex, transparent: true, toneMapped: false }));
    navMesh.position.set(NAV_X, NAV_Y, FD / 2 + 0.001);
    navMesh.userData.mediaPart = "navrail";
    root.add(navMesh);
  }
  /* 命中用同一份排版：y 从画布顶部往下数，和 drawNav 的画法一一对应 */
  function navLayout() {
    const pad = 10, gap = 8, n = NAV_DEFS.length;
    if (!n) return [];
    const h = Math.floor((NAV_PX_H - pad * 2 - gap * (n - 1)) / n);
    return NAV_DEFS.map((d, i) => ({ ...d, y: pad + i * (h + gap), h }));
  }
  function navGlyph(g, kind, cx, cy, r, color) {
    g.strokeStyle = color; g.fillStyle = color;
    g.lineWidth = Math.max(2, r * 0.16); g.lineCap = "round"; g.lineJoin = "round";
    if (kind === "power") {
      g.beginPath(); g.arc(cx, cy + r * 0.1, r * 0.78, -Math.PI * 0.32, Math.PI * 1.32); g.stroke();
      g.beginPath(); g.moveTo(cx, cy - r * 0.95); g.lineTo(cx, cy + r * 0.05); g.stroke();
    } else if (kind === "volup" || kind === "voldn") {
      g.beginPath();
      g.moveTo(cx - r * 0.85, cy - r * 0.25); g.lineTo(cx - r * 0.4, cy - r * 0.25);
      g.lineTo(cx + r * 0.1, cy - r * 0.75); g.lineTo(cx + r * 0.1, cy + r * 0.75);
      g.lineTo(cx - r * 0.4, cy + r * 0.25); g.lineTo(cx - r * 0.85, cy + r * 0.25);
      g.closePath(); g.fill();
      g.beginPath(); g.arc(cx + r * 0.15, cy, r * 0.5, -Math.PI * 0.28, Math.PI * 0.28); g.stroke();
      const sx = cx + r * 0.72, len = r * 0.46;
      g.beginPath(); g.moveTo(sx - len, cy); g.lineTo(sx + len, cy); g.stroke();
      if (kind === "volup") { g.beginPath(); g.moveTo(sx, cy - len); g.lineTo(sx, cy + len); g.stroke(); }
    } else if (kind === "back") {
      g.beginPath();
      g.moveTo(cx - r * 0.7, cy); g.lineTo(cx + r * 0.55, cy - r * 0.72);
      g.lineTo(cx + r * 0.55, cy + r * 0.72); g.closePath(); g.fill();
    } else if (kind === "home") {
      g.beginPath(); g.arc(cx, cy, r * 0.72, 0, Math.PI * 2); g.stroke();
    } else if (kind === "recents") {
      g.beginPath(); g.rect(cx - r * 0.66, cy - r * 0.66, r * 1.32, r * 1.32); g.stroke();
    }
  }
  function drawNav() {
    if (!navCanvas) return;
    const g = navCanvas.getContext("2d");
    g.clearRect(0, 0, NAV_PX_W, NAV_PX_H);
    const blocked = inputBlocked();
    const live = !!(lastState && lastState.connected);
    /* 底板：和机身同色系的窄条，避免在房间里像一块浮空白板 */
    g.fillStyle = "rgba(17,24,39,0.94)";
    roundRect(g, 0, 0, NAV_PX_W, NAV_PX_H, 22); g.fill();
    g.strokeStyle = "rgba(120,140,170,0.35)"; g.lineWidth = 2;
    roundRect(g, 1, 1, NAV_PX_W - 2, NAV_PX_H - 2, 21); g.stroke();
    const list = navLayout();
    for (const b of list) {
      const active = live && controlling && !blocked;
      g.fillStyle = blocked ? "#161d29" : (active ? "#1d2a42" : "#151d2b");
      roundRect(g, 8, b.y, NAV_PX_W - 16, b.h, 14); g.fill();
      navGlyph(g, b.glyph, NAV_PX_W / 2, b.y + b.h / 2, Math.min(NAV_PX_W, b.h) * 0.27,
        blocked ? "#4d5a72" : (active ? "#e6edf7" : "#8ea1bd"));
    }
    navTex.needsUpdate = true;
  }

  const neck = new THREE.Mesh(new THREE.BoxGeometry(NECK_W, NECK_H, 0.03), frameMat);
  neck.position.set(0, -FH / 2 - NECK_H / 2, -0.005);
  neck.userData.mediaPart = "frame";
  const base = new THREE.Mesh(new THREE.BoxGeometry(BASE_W, BASE_H, BASE_D), frameMat);
  base.position.set(0, -FH / 2 - NECK_H - BASE_H / 2, 0.01);
  base.userData.mediaPart = "frame";
  if (!HANDSET) { root.add(neck); root.add(base); }   /* 手持屏没有颈和底座 */

  function setScreenTexture(tex, kind) {
    if (onScreenTex === tex) return;
    screenMat.map = tex;
    screenMat.needsUpdate = true;
    onScreenTex = tex;
    screen.userData.mediaKind = kind || "";
  }

  /* ---------- 画面：状态面 ---------- */
  function drawStatusScreen() {
    const g = statusCanvas.getContext("2d");
    const w = statusCanvas.width, h = statusCanvas.height;
    g.fillStyle = "#0b0f18"; g.fillRect(0, 0, w, h);
    g.textAlign = "center";
    /* 简笔画显示器（不依赖 emoji 字体） */
    g.strokeStyle = "#5d6b85"; g.lineWidth = 10;
    g.strokeRect(w / 2 - 120, 110, 240, 135);
    g.beginPath(); g.moveTo(w / 2, 245); g.lineTo(w / 2, 285); g.moveTo(w / 2 - 60, 285); g.lineTo(w / 2 + 60, 285); g.stroke();
    g.fillStyle = "#dfe8f4"; g.font = "600 34px system-ui, sans-serif";
    g.fillText(cfg.title || `${cfg.peer}:${cfg.port}`, w / 2, 340);
    g.fillStyle = lastKind === "error" ? "#ff8a8a" : (lastKind === "success" ? "#8be3a4" : "#9fb0cc");
    g.font = "28px system-ui, sans-serif";
    const msg = lastStatus || t("deskIdle");
    let m = msg; while (g.measureText(m).width > 880 && m.length > 2) m = m.slice(0, -2);
    g.fillText(m, w / 2, 395);
    statusTex.needsUpdate = true;
  }

  /* ---------- 控制条 ---------- */
  /* 只读档（对端 meta 明确报 input_granted:false）时，Takeover / Keyboard 不可用：
     置灰 + 点击只给一句提示，不往 ws 发包。判据必须是 input_granted 这个「票的能力」，
     不能是 control_enabled —— 后者默认 false，把它当只读会把本来可接管的机器一起灰掉。 */
  function inputBlocked() {
    return !!(lastState && lastState.connected && lastState.inputGranted === false);
  }
  function btnList() {
    const blocked = inputBlocked();
    return [
      { id: "power", label: (controller && lastState && lastState.connected) ? t("deskDisconnect") : t("deskConnect") },
      { id: "control", label: controlling ? t("deskObserve") : t("deskTakeover"), disabled: blocked },
      { id: "keyboard", label: t("deskKeyboard") + (focused ? " ●" : ""), disabled: blocked },
    ];
  }
  /* 控制条排版：手机/平板的屏窄，三个 150px 的按钮会撞在一起，就平均分宽度。
     画与命中都用这一份，别各算一遍。 */
  const narrowBar = SW < 0.6;
  function ctrlLayout() {
    const list = btnList();
    if (!narrowBar) return list.map((b, i) => ({ ...b, x: BTN_X0 + i * (BTN_W + BTN_GAP), w: BTN_W, fs: 26 }));
    const pad = 10, gap = 10;
    const w = Math.floor((CTRL_PX_W - pad * 2 - gap * (list.length - 1)) / list.length);
    return list.map((b, i) => ({ ...b, x: pad + i * (w + gap), w, fs: Math.min(30, Math.round(CTRL_PX_H * 0.42)) }));
  }
  function drawControls() {
    const g = ctrlCanvas.getContext("2d");
    g.fillStyle = "#111827"; g.fillRect(0, 0, CTRL_PX_W, CTRL_PX_H);
    const list = ctrlLayout();
    for (let i = 0; i < list.length; i++) {
      const { x, w, fs } = list[i];
      const active = (list[i].id === "control" && controlling) || (list[i].id === "keyboard" && focused);
      g.fillStyle = list[i].disabled ? "#161d29" : (active ? "#2f6fed" : "#1f2a3d");
      roundRect(g, x, 8, w, CTRL_PX_H - 16, 10); g.fill();
      g.fillStyle = list[i].disabled ? "#5b6a84" : "#e6edf7"; g.textAlign = "center";
      let size = fs;
      g.font = `600 ${size}px system-ui, sans-serif`;
      while (size > 12 && g.measureText(list[i].label).width > w - 16) { size -= 2; g.font = `600 ${size}px system-ui, sans-serif`; }
      g.fillText(list[i].label, x + w / 2, CTRL_PX_H / 2 + size * 0.35);
    }
    if (narrowBar) { ctrlTex.needsUpdate = true; if (navMesh) drawNav(); return; }   /* 窄屏没地方放分辨率那行 */
    /* 右侧：状态行（分辨率 / 帧率 / 编码 / 端到端延迟估算） */
    g.textAlign = "right"; g.fillStyle = "#9fb0cc";
    let info = "";
    if (lastState && lastState.connected && lastState.width) {
      const fps = meaFps || liveFps || cfg.fps;
      info = `${lastState.width}×${lastState.height} · ${fps}${fpsSuspect ? "?" : ""}fps · ${lastState.codec || lastState.format || ""}`;
      const lat = latencyMs();
      if (lat) info += ` · ≈${Math.round(lat.ms)}ms`;
    }
    let fs = 24;
    g.font = `${fs}px system-ui, sans-serif`;
    const avail = CTRL_PX_W - 12 - (BTN_X0 + (btnList().length) * (BTN_W + BTN_GAP) + 12);
    while (fs > 16 && g.measureText(info).width > avail) { fs -= 2; g.font = `${fs}px system-ui, sans-serif`; }
    g.fillText(info, CTRL_PX_W - 12, CTRL_PX_H / 2 + 8);
    ctrlTex.needsUpdate = true;
    if (navMesh) drawNav();
  }
  function roundRect(g, x, y, w, h, r) {
    g.beginPath(); g.moveTo(x + r, y);
    g.arcTo(x + w, y, x + w, y + h, r); g.arcTo(x + w, y + h, x, y + h, r);
    g.arcTo(x, y + h, x, y, r); g.arcTo(x, y, x + w, y, r); g.closePath();
  }

  function setStatus(text, kind) {
    lastStatus = text || ""; lastKind = kind || "";
    if (onScreenTex === statusTex) drawStatusScreen();
    drawControls();
    if (opts.onStatus) opts.onStatus(text, kind, cfg);
  }
  function onState(st) {
    lastState = st;
    lastFrames = Number(st && st.frames) || 0;
    /* 接管态以服务端广播为准（meta/collab 都会回 control_enabled） */
    controlling = !!st.controlEnabled;
    if (!st.connected) { controlling = false; focused = false; }
    if (st.connected && st.format === "jpeg" && jpegCanvas.width > 0) {
      const fc = Number(st.frames) || 0;
      if (fc !== lastJpegFrames) {
        lastJpegFrames = fc;
        /* 留 250ms 窗口：播放器是 createImageBitmap 异步画进画布的，
           收到 state 时这一帧往往还没落笔，多标几拍才不会漏帧。 */
        jpegDirtyUntil = nowWall() + 250;
      }
      setScreenTexture(jpegTex, "jpeg");
    }
    else if (st.connected && st.liveActive && video.videoWidth > 0) setScreenTexture(videoTex, "video");
    else if (!st.connected) setScreenTexture(statusTex, "");
    drawControls();
  }

  /* 视频纹理在拿到画面后再创建（VideoTexture 要求有尺寸） */
  let videoTex = null;
  function ensureVideoTex() {
    if (!videoTex && video.videoWidth > 0) {
      videoTex = new THREE.VideoTexture(video);
      videoTex.colorSpace = THREE.SRGBColorSpace;
      videoTex.minFilter = THREE.LinearFilter; videoTex.magFilter = THREE.LinearFilter;
    }
    return videoTex;
  }
  /* JPEG 贴图必须跟着画布尺寸走：播放器第一帧把 jpegCanvas 从 1280×720 改成对端真实分辨率
     （Android 是 1080×2400）。CanvasTexture 在画布尺寸变化后继续按旧尺寸上传，
     结果整块屏一直黑 —— f325 就是这么黑了半个下午，而把同一个画布复制到新建贴图立刻正常。
     所以这里记住建贴图时的画布尺寸，变了就丢旧贴图重造，屏幕同步换过去。 */
  let texCanvasW = 0, texCanvasH = 0;
  function makeJpegTex() {
    const t = new THREE.CanvasTexture(jpegCanvas);
    t.colorSpace = THREE.SRGBColorSpace;
    t.minFilter = THREE.LinearFilter; t.magFilter = THREE.LinearFilter;
    texCanvasW = jpegCanvas.width; texCanvasH = jpegCanvas.height;
    return t;
  }
  let jpegTex = makeJpegTex();
  /* 只在「有新帧」时才重新上传：1080×2400 的画布逐帧 texImage2D 是 10MB/次，
     60fps 的渲染循环里全量上传纯属浪费，静态画面还会把 GPU 拖到报错。 */
  let jpegDirtyUntil = 0, lastJpegFrames = -1;

  /* ---------- 连接：A2A 流 → （换票）→ 播放器 ---------- */
  function clearRetry() { if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = 0; } }
  function scheduleRetry(reason) {
    if (disposed || connecting || controller) return;
    clearRetry();
    if (stream) { try { stream.close(); } catch (e) {} stream = null; }
    if (retryIdx >= RETRY_MS.length) { setStatus(reason || t("deskPeerRetryStop"), "error"); return; }
    const ms = RETRY_MS[retryIdx++];
    setStatus(`${reason || ""}${reason ? " · " : ""}${t("deskRetryIn").replace("{s}", Math.round(ms / 1000))}`, "error");
    reconnectTimer = setTimeout(() => { reconnectTimer = 0; connect(); }, ms);
  }

  /* 隧道里的本机身份头：CUA 的 /authorize 校验 Origin==Host，经隧道访问一律改写成对端的 127.0.0.1:<port>，
     否则 Origin=webharness.chat ≠ Host=127.0.0.1:<port> 会被判 403 AUTH_CSRF_INVALID。
     探活 /remotedesk/ 用同一套头，保证两条路看到的是同一个「来源」。 */
  function tunnelHeaders() {
    const authority = `127.0.0.1:${cfg.port}`;
    return { Host: authority, Origin: `http://${authority}`, "User-Agent": "fxgdesk/1.0" };
  }

  /* 免票探活：/remotedesk/ 能过就说明这台开着「隧道来源免票」（CUA_TRUST_TUNNEL_DESK=on），
     直接带空票走播放器；401/403 才算要票。 */
  async function probeOpen() {
    const probe = await withTimeout(
      a2aHttp(stream, { baseUrl: origin, headers: tunnelHeaders(), method: "GET", path: "/remotedesk/" }),
      10000, t("deskTicketTimeout"),
    );
    return probe.status >= 200 && probe.status < 400;
  }

  async function exchangeTicket(code) {
    /* CUA 的 /authorize/api/browser-login 要求 Origin 与 Host 相等
       （cua-core gateway/human_authorization.go:authorizationSameOrigin）；
       经隧道访问时必须把 Host 和 Origin 一起改写成对端的 127.0.0.1:<port>，
       否则 Origin=webharness.chat ≠ Host=127.0.0.1:<port> 会被判 403 AUTH_CSRF_INVALID。 */
    const base = { baseUrl: origin, headers: tunnelHeaders() };
    const r1 = await a2aHttp(stream, { ...base, method: "GET", path: "/authorize/api/browser" });
    if (r1.status !== 200) throw new Error(`authorize ${r1.status}`);
    let csrf = "";
    try { csrf = (JSON.parse(await r1.text()) || {}).csrf_token || ""; } catch (e) {}
    const cookie = (r1.headers || []).filter(([k]) => k.toLowerCase() === "set-cookie").map(([, v]) => v.split(";")[0]).join("; ");
    const r2 = await a2aHttp(stream, {
      method: "POST", path: "/authorize/api/browser-login",
      baseUrl: origin, headers: { ...base.headers, "Content-Type": "application/json", Cookie: cookie },
      body: JSON.stringify({ csrf_token: csrf, access_code: code }),
    });
    const body = await r2.text();
    let tk = "";
    let errCode = "";
    try {
      const j = JSON.parse(body) || {};
      tk = j.ticket || j.token || "";
      /* 失败时 CUA 回 {error|code: "INVALID_ACCESS_CODE"}：只捞机器码，
         别把整个 JSON（含 csrf_token）塞进状态栏——那是排查噪声，不是给人看的原因。 */
      errCode = String(j.error || j.code || j.error_code || "").trim();
    } catch (e) {}
    if (r2.status !== 200 || !tk) {
      if (r2.status === 200) throw new Error(t("deskLoginNoTicket"));
      throw new Error(`login ${r2.status} ${errCode || "no_detail"}`);
    }
    return tk;
  }

  /* 换票/探活加超时：对端离线时中继的 error 帧可能早于 onError 绑定到达，
     没有超时就会永远停在「正在换取票据」。超时按连接失败处理并重建流。 */
  function withTimeout(promise, ms, what) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`${what} timeout`)), ms);
      promise.then(
        (v) => { clearTimeout(timer); resolve(v); },
        (e) => { clearTimeout(timer); reject(e); },
      );
    });
  }

  async function connect() {
    if (disposed || connecting || controller) return;
    connecting = true;
    retryIdx = 0;
    setStatus(t("deskConnecting"), "");
    try {
      if (!stream) {
        stream = await relay.openStream(cfg.peer, cfg.port);
        if (disposed) { stream.close(); return; }
        stream.onError = (code) => {
          if (code === "peer_offline") { setStatus(t("deskPeerOffline").replace("{peer}", cfg.peer), "error"); scheduleRetry(); }
          else if (code) setStatus(`${code}`, "error");
        };
      }
      if (!ticket) {
        /* 换票只是其中一条路：CUA 0.5.7 起支持「隧道来源免票」（CUA_TRUST_TUNNEL_DESK=on），
           这种机器上根本不需要票。所以先把换票当可选：失败也不判死，再探一次 /remotedesk/。
           以前只要 accessCode 非空就死等换票，一条过期密码能把已经开好免票的机器挡在门外。 */
        let loginErr = null;
        startLoginErr = "";
        if (cfg.accessCode) {
          setStatus(t("deskExchanging"), "");
          try {
            ticket = await withTimeout(exchangeTicket(cfg.accessCode), 20000, t("deskTicketTimeout"));
          } catch (err) {
            loginErr = err;
          }
        }
        if (!ticket) {
          let open = false;
          try { open = await probeOpen(); } catch (e) { open = false; }
          startLoginErr = loginErr ? String(loginErr.message || loginErr) : "";
          if (open) { trustTunnel = true; setStatus(t("deskTrustTunnel"), ""); }
          else if (loginErr) throw loginErr; /* 探也不通：报真实原因（访问码错/超时），别盖成「需要访问码」 */
          else throw new Error("need_code");
        }
      }
      if (disposed) return;
      controller = Cua.createController({
        window: opts.window || globalThis, document: doc,
        videoEl: video, canvasEl: jpegCanvas, stageEl: stage,
        WebSocket: function DeskWS(url) {
          /* 播放器用 new WS()：箭头函数不能当构造器。包一层 onmessage，
             先 peek 帧头（取 epoch_ms 做延迟估算），再原样交给播放器。 */
          const sock = new A2AWebSocket(stream, url);
          let inner = null;
          const deliver = (ev) => {
            try { peekFrame(ev && ev.data); } catch (e) {}
            if (inner) return inner(ev);
            return undefined;
          };
          Object.defineProperty(sock, "onmessage", {
            configurable: true,
            enumerable: true,
            get: () => deliver,
            set: (fn) => { inner = fn; },
          });
          return sock;
        }, /* 播放器用 new WS()：箭头函数不能当构造器 */
        onState, onStatus: (text, kind) => {
          /* ws 起来了但一帧没有就被对端关掉 = 鉴权/能力问题，不是网络抖动。
             这时把被吞掉的换票真实原因顶上去（AUTH_CSRF_INVALID / INVALID_ACCESS_CODE / 超时），
             别只留一句「实时桌面流已断开」，否则每台新机都要靠猜。 */
          const dead = /已断开|disconnected/i.test(text || "") && lastFrames === 0;
          if (dead && startLoginErr) setStatus(`${t("deskConnectFail")}: ${startLoginErr}`, "error");
          else setStatus(text, kind);
        },
      });
      /* 分辨率与帧率由云端 CUA 启动时 pin（0.3.22 起忽略观看端 max_width/fps），
         这里不再下发 maxWidth/fps；播放器缺省 1920/30 只对旧版端点有意义。 */
      lastFrames = 0; /* 新一轮起流从这里数帧，用来判断「秒关还是真出过错」 */
      meaFps = 0; fpsWinStart = 0; fpsWinN = 0; fpsZeroRun = 0; fpsSuspect = false;
    stalledAt = 0; stalledPrev = null; /* 实测帧率也要从这一轮重新起算 */
      controller.start({ ticket, trustTunnel, baseHttpUrl: origin, wsPath: "/remotedesk/ws", format: "auto" });
    } catch (err) {
      const msg = String((err && err.message) || err || "");
      if (msg === "need_code") setStatus(t("deskNeedCode"), "error");
      else { setStatus(`${t("deskConnectFail")}: ${msg}`, "error"); scheduleRetry(); }
      if (!controller) { if (stream) { try { stream.close(); } catch (e) {} stream = null; } ticket = ""; }
    } finally { connecting = false; }
  }

  function disconnect() {
    clearRetry();
    focused = false; controlling = false;
    lastPointer = null; /* 断线后不沿用旧坐标：下次接管从真实按下点重新记 */
    lastEpochMs = 0; lastFrameAt = 0; liveFps = 0; skewSamples = []; skewMs = 0; /* 延迟估算/实时帧率随连接重置 */
    meaFps = 0; fpsWinStart = 0; fpsWinN = 0;
    if (controller) { try { controller.stop(); } catch (e) {} controller = null; }
    if (stream) { try { stream.close(); } catch (e) {} stream = null; }
    trustTunnel = false; /* 下次连接重新探活，别把上一条隧道的结论带过去 */
    setScreenTexture(statusTex, "");
    setStatus(t("deskIdle"), "");
  }

  /* ---------- 控制 ---------- */
  function act(id) {
    /* 安卓导航键：先过只读/连接两道门，再要求接管（android_key 在播放器里也按接管门控） */
    if (String(id).startsWith("nav-")) {
      const def = NAV_DEFS.find((d) => d.id === id);
      if (!def) return;
      if (!controller || !lastState || !lastState.connected) { setStatus(t("deskNotConnected"), "error"); return; }
      if (inputBlocked()) { setStatus(t("deskReadOnly"), ""); return; }
      if (!controlling) { controller.toggleTakeover(); setStatus(t("deskNavNeedTakeover"), ""); drawControls(); return; }
      const ok = controller.sendAndroidKey(def.keycode);
      setStatus(ok ? t("deskNavSent").replace("{k}", t(def.label)) : t("deskNavNeedTakeover"), ok ? "success" : "");
      drawControls();
      return;
    }
    if (id === "power") { if (controller) disconnect(); else connect(); }
    else if ((id === "control" || id === "keyboard") && inputBlocked()) {
      setStatus(t("deskReadOnly"), "");
      return;
    }
    else if (id === "control") {
      if (!controller || !lastState || !lastState.connected) { setStatus(t("deskNotConnected"), "error"); return; }
      const want = !controlling;
      try { controller.toggleTakeover(); } catch (e) {}
      setStatus(want ? t("deskTakeoverOn") : t("deskObserveOn"), "");
    } else if (id === "keyboard") {
      focused = !focused;
      if (focused && !controlling) { act("control"); }
      if (opts.onFocusChange) opts.onFocusChange(focused);
      setStatus(focused ? t("deskKbFocused") : t("deskKbBlur"), "");
    }
    drawControls();
  }

  /* 控制条点击（uv ∈ [0,1]²，v 向上） */
  function pickControls(uv) {
    const px = uv.x * CTRL_PX_W;
    const list = ctrlLayout();
    for (let i = 0; i < list.length; i++) {
      if (px >= list[i].x && px <= list[i].x + list[i].w) { act(list[i].id); return true; }
    }
    return true; /* 空白处也吃掉 */
  }

  /* 导航键点击（uv ∈ [0,1]²，v 向上；画布 y 往下，所以先翻过来再比 band） */
  function pickNav(uv) {
    if (!navMesh || !uv) return false;
    const py = (1 - clamp01(uv.y)) * NAV_PX_H;
    for (const b of navLayout()) {
      if (py >= b.y && py <= b.y + b.h) { act(b.id); return true; }
    }
    return true; /* 底板上的空白也吃掉，别漏到屏幕 */
  }

  /* ---------- 输入注入（仅人类接管时真正发送，播放器内部再门控一次） ---------- */
  function canInput() { return !!(controller && controlling && lastState && lastState.connected); }
  function toXY(uv) { return { x: clamp01(uv.x), y: 1 - clamp01(uv.y) }; }
  let dragButton = 0;
  function pointerDown(uv) {
    if (!canInput()) return false;
    const { x, y } = toXY(uv);
    lastPointer = { x, y };
    dragButton = 0;
    controller.pointer(x, y);
    controller.button(x, y, dragButton, true, 1);
    drawControls();
    return true;
  }
  function pointerMove(uv) {
    if (!controller || !controlling) return false;
    const { x, y } = toXY(uv);
    lastPointer = { x, y };
    controller.pointer(x, y);
    return true;
  }
  function pointerUp(uv) {
    if (!controller || !controlling) return false;
    const ok = uv && Number.isFinite(uv.x) && Number.isFinite(uv.y);
    const { x, y } = ok ? toXY(uv) : (lastPointer || { x: 0.5, y: 0.5 });
    lastPointer = { x, y };
    controller.pointer(x, y);
    controller.button(x, y, dragButton, false, 1);
    return true;
  }
  function wheel(uv, deltaY) {
    if (!canInput()) return false;
    const { x, y } = toXY(uv);
    controller.scroll(x, y, 0, -deltaY);
    return true;
  }
  function key(ev, down) {
    if (!focused || !canInput()) return false;
    const tgt = ev.target;
    if (tgt && tgt.closest && tgt.closest("input,textarea,[contenteditable]")) return false;
    if (ev.code === "Escape") { if (down) act("keyboard"); return true; }
    if (ev.ctrlKey && ev.code === "KeyW") return false; /* 保留浏览器级快捷键 */
    if (down) controller.key(ev.code, ev.key, true, ev.repeat);
    else controller.key(ev.code, ev.key, false, false);
    if (ev.preventDefault) ev.preventDefault();
    return true;
  }
  function typeText(text) { if (canInput() && text) controller.sendText(text); }

  /* ---------- 生命周期 ---------- */
  /* 「进程在、画面死」是这台机器最阴的一种状态：meta 还在、状态栏还写着「已连接」，
     但一帧都不来（005 那边实测过 Mac 桥进程被回收后就是这个画面）。tick 里按帧龄判停滞，
     恢复时把原状态还回去，不占用有人工语义的状态文本（如「已开启人类接管」）。 */
  let stalledAt = 0, stalledPrev = null;
  function checkStall() {
    if (!(lastState && lastState.connected) || !lastFrameAt) { stalledAt = 0; stalledPrev = null; return; }
    const now = nowWall();
    const age = now - lastFrameAt;
    if (age > 6000 && !stalledAt) {
      stalledAt = lastFrameAt;
      stalledPrev = { text: lastStatus, kind: lastKind };
      setStatus(t("deskStalled").replace("{s}", String(Math.round(age / 1000))), "error");
    } else if (stalledAt && lastFrameAt > stalledAt) {
      stalledAt = 0;
      if (stalledPrev) setStatus(stalledPrev.text, stalledPrev.kind);
      stalledPrev = null;
    }
  }
  function tick(dt) {
    checkStall();
    if (jpegCanvas.width !== texCanvasW || jpegCanvas.height !== texCanvasH) {
      const old = jpegTex;
      jpegTex = makeJpegTex();
      jpegTex.needsUpdate = true;
      if (onScreenTex === old) setScreenTexture(jpegTex, "jpeg");
      old.dispose();
    }
    if (onScreenTex === jpegTex && nowWall() < jpegDirtyUntil) jpegTex.needsUpdate = true;
    else if (controller && !videoTex && video.readyState >= 2) {
      const vt = ensureVideoTex(); if (vt) setScreenTexture(vt, "video");
    }
  }
  function dispose() {
    disposed = true;
    clearRetry();
    try { disconnect(); } catch (e) {}
    setScreenTexture(null, "");
    statusTex.dispose(); ctrlTex.dispose(); jpegTex.dispose(); if (videoTex) videoTex.dispose();
    screenMat.dispose(); ctrl.material.dispose(); frameMat.dispose();
    screen.geometry.dispose(); ctrl.geometry.dispose(); frame.geometry.dispose(); neck.geometry.dispose(); base.geometry.dispose();
    if (navMesh) { navTex.dispose(); navMesh.geometry.dispose(); navMesh.material.dispose(); }
    try { video.pause(); video.removeAttribute("src"); video.load(); } catch (e) {}
  }

  const box = new THREE.Box3().setFromObject(root);
  setStatus(t("deskIdle"), "");
  connect();
  return {
    object: root, box, screen, config: cfg,
    pickControls, pickNav, pointerDown, pointerMove, pointerUp, wheel, key, typeText,
    isControlling: () => controlling, isFocused: () => focused,
    state: () => lastState, status: () => ({ text: lastStatus, kind: lastKind }),
    latency: latencyMs,
    probe: () => ({ fps: meaFps, samples: dbgSamples, kind: dbgKind, head: dbgHead, bytes: (lastState && lastState.frames) || 0 }),
    act, tick, dispose,
  };
}
