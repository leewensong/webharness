/* 房间共同文件 3D 端（需求 8 / 需求 10）：列表面板 + 分类型预览 + 世界摆放 + 文本编辑。
   面板为单槽位：列表 ↔ 预览共用一块 CanvasTexture 平面（世界内固定，不跟头）；
   世界摆放独立于面板常驻同步。轮询常驻低频（摆放同步 + 面板内容刷新共用一条数据流）。
   位姿约定：holder 内 model.position = -Box3中心（居中），pose.scale 作用于 holder，
   pose.position 即 holder 原点（摆放客户端算好底边落地）。所有客户端按同一约定渲染。
   架构不变量：权限只读 2D 合成结果（ctx.canEdit），不建第二套判断；3D 故障不影响 2D。 */

import * as THREE from "three";
import { modelFormatOf, parseModel } from "../model-loaders.js";
import { buildPicture, createMediaPlayer } from "./xr-world-objects.js";
import { buildDocScrollbox } from "./xr-file-doc.js";
import { createXRPropHost } from "./xr-prop-host.js";

const EDITABLE_KINDS = new Set(["markdown", "text", "svg"]);
/* 核心类型保留在底层；扩展 kind 由 propHost 注册，新增道具不再改这里。 */
const CORE_PLACEABLE_KINDS = new Set(["model", "image", "svg", "video", "audio", "markdown", "text"]);
const DOC_KINDS = new Set(["markdown", "text"]);
const isDoc = (f) => !!f && DOC_KINDS.has(f.kind);
/* 临时预览走聊天 3D 附件管线，只接 glTF 家族 */
const canTempPreview = (f) => !!f && f.kind === "model" && modelFormatOf(f.name, f.mime) === "gltf";
const POLL_MS = 2500;
const SAVE_THROTTLE_MS = 500;
const MAX_WORLD_SCALE = 20;
/* 调整条画布高（按钮行 96 高 + 下面一条闪讯行，沉浸式里没有 DOM 状态栏可用） */
const ADJ_BAR_H = 168;
const MEASURE_FONT = "13px 'SF Pro Text','PingFang SC','Noto Sans SC',sans-serif";

/* 列表面板（CSS px；纹理 ×2 设备像素） */
const LIST_W = 400, ROW_H = 52, LIST_HEAD = 46, LIST_ROWS = 8, LIST_PAD = 12;
/* 预览面板 */
const PV_W = 520, PV_HEAD = 46, PV_BAR = 60, PV_MAX_CONTENT = 900;
const KIND_ICON = {
  markdown: "📝", mermaid: "📊", text: "📄", svg: "🖼",
  image: "🖼", audio: "🎵", video: "🎬", model: "🧊", other: "📎",
};

export function createXRFiles(opts) {
  const t = opts.t || ((k) => k);
  const tf = opts.tf || ((k, v) => t(k));
  const scene = opts.scene;
  const camera = opts.camera;
  const api = opts.api;
  const token = opts.token || (() => null);
  const roomName = opts.roomName || (() => "");
  const canEdit = opts.canEdit || (() => false);
  const rasterizeDom = opts.rasterizeDom || null;
  const renderFileMarkdown = opts.renderFileMarkdown || null;
  const renderFileDoc = opts.renderFileDoc || opts.renderFileMarkdown || null;
  const placeChatModel = opts.placeChatModel || null;
  const removeChatModel = opts.removeChatModel || null;
  const statusEl = opts.statusEl;
  const pxPerM = opts.pxPerM || 1.12 / 356;
  const disposeObjectTree = opts.disposeObjectTree || (() => {});
  const hud = opts.hud;
  const relay = opts.relay || null; /* 通用网络能力：由具体插件决定是否使用 A2A */
  const propHost = opts.propHost || createXRPropHost(opts.xrPropPlugins || []);
  const isPlaceable = (f) => !!f && (CORE_PLACEABLE_KINDS.has(f.kind) || propHost.has(f.kind));
  const kindIcon = (kind) => propHost.has(kind) ? propHost.icon(kind) : (KIND_ICON[kind] || "📎");

  const group = new THREE.Group();
  const worldGroup = new THREE.Group();
  group.add(worldGroup);
  let disposed = false;

  /* ---------- 数据 ---------- */

  let filesCache = [];
  let revision = -1;        // 已见到的最高版本（含单文件 PUT），拒绝较早发出的 GET
  let listRevision = -1;    // 上次完整列表版本；PUT 不能代替其他文件的同步
  let pollTimer = null;
  const base = () => `/api/rooms/${encodeURIComponent(roomName())}/files`;

  async function fetchBlob(url) {
    const r = await fetch(url, { headers: token() ? { Authorization: "Bearer " + token() } : {} });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.blob();
  }
  async function fetchText(url) {
    const r = await fetch(url, { headers: token() ? { Authorization: "Bearer " + token() } : {} });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.text();
  }

  function relTime(sql) {
    if (!sql) return "";
    const d = new Date(String(sql).replace(" ", "T") + "Z");
    if (isNaN(d)) return "";
    const s = (Date.now() - d.getTime()) / 1000;
    if (s < 60) return tf("relJustNow");
    if (s < 3600) return tf("relMinutesAgo", { n: Math.floor(s / 60) });
    if (s < 86400) return tf("relHoursAgo", { n: Math.floor(s / 3600) });
    return tf("relDaysAgo", { n: Math.floor(s / 86400) });
  }

  function fmtKB(n) {
    return n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(1) + " KB" : (n / 1048576).toFixed(1) + " MB";
  }

  /* ---------- 面板（单槽位：列表 ↔ 预览） ---------- */

  const canvas = document.createElement("canvas");
  const g2 = canvas.getContext("2d");
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 4;
  const mat = new THREE.MeshBasicMaterial({ map: tex, toneMapped: false });
  const uiMesh = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), mat);
  group.add(uiMesh);
  uiMesh.visible = false;

  /* 视频内容平面（VideoTexture 没法画进 CanvasTexture，单独一层浮在内容区） */
  const videoMesh = new THREE.Mesh(
    new THREE.PlaneGeometry(1, 1),
    new THREE.MeshBasicMaterial({ color: 0x0b0f17, toneMapped: false })
  );
  group.add(videoMesh);
  videoMesh.visible = false;

  let view = "list";        // list | preview
  let open = false;         // 面板开关（勿与 window.open 撞名——必须显式声明）
  let curFile = null;
  let pv = null;            // 预览内容状态（分类型）
  let hotspots = [];        // [{x,y,w,h,act}] CSS px
  let listScroll = 0;
  let anchor = null;        // 打开时刻的位姿（世界内固定）
  let tempFileId = null;    // 临时模型仅属于当前预览，不能与常驻摆放叠在一起
  let tempPreviewRequest = null;

  function cssW() { return view === "list" ? LIST_W : PV_W; }
  function cssH() {
    if (view === "list") {
      const rows = Math.max(3, Math.min(filesCache.length, LIST_ROWS));
      return LIST_HEAD + rows * ROW_H + LIST_PAD * 2;
    }
    return PV_HEAD + (pv && pv.state === "ok" ? Math.min(pv.contentH, PV_MAX_CONTENT) : 240) + PV_BAR;
  }

  function contentRect() {
    const hCss = cssH();
    return { x: 0, y: PV_HEAD, w: cssW(), h: hCss - PV_HEAD - PV_BAR };
  }

  function placePanel() {
    const wCss = cssW(), hCss = cssH();
    const wWorld = wCss * pxPerM, hWorld = hCss * pxPerM;
    if (canvas.width !== wCss * 2 || canvas.height !== hCss * 2) {
      canvas.width = wCss * 2; canvas.height = hCss * 2;
    }
    uiMesh.scale.set(wWorld, hWorld, 1);
    if (anchor) {
      uiMesh.position.set(anchor.x, Math.max(hWorld / 2 + 0.25, anchor.y), anchor.z);
      uiMesh.rotation.y = anchor.rotY;
    }
    syncVideoMesh();
  }

  function syncVideoMesh() {
    if (!pv || pv.type !== "texture" || !pv.videoTex) { videoMesh.visible = false; return; }
    const r = contentRect();
    const wWorld = (r.w - 24) * pxPerM;
    const hWorldMax = (r.h - 12) * pxPerM;
    const vw = pv.video.videoWidth || 16, vh = pv.video.videoHeight || 9;
    let w = wWorld, h = w * (vh / vw);
    if (h > hWorldMax) { h = hWorldMax; w = h * (vw / vh); }
    videoMesh.scale.set(w, h, 1);
    const offX = Math.sin(uiMesh.rotation.y) * 0.012;
    const offZ = Math.cos(uiMesh.rotation.y) * 0.012;
    videoMesh.position.set(
      uiMesh.position.x + offX,
      uiMesh.position.y + (r.y + r.h / 2 - cssH() / 2) * pxPerM,
      uiMesh.position.z + offZ,
    );
    videoMesh.rotation.y = uiMesh.rotation.y;
    videoMesh.visible = true;
  }

  function computeAnchor() {
    const p = camera.getWorldPosition(new THREE.Vector3());
    const fwd = new THREE.Vector3(0, 0, -1).applyQuaternion(camera.getWorldQuaternion(new THREE.Quaternion()));
    fwd.y = 0;
    if (fwd.lengthSq() < 1e-6) fwd.set(0, 0, -1);
    fwd.normalize();
    const d = 1.45;
    anchor = {
      x: p.x + fwd.x * d,
      z: p.z + fwd.z * d,
      y: p.y - 0.55,
      rotY: Math.atan2(p.x - (p.x + fwd.x * d), p.z - (p.z + fwd.z * d)),
    };
  }

  function btnRect(i, n) {
    const bw = 100, gap = 10, h = 44;
    const x = PV_W - LIST_PAD - (n - i) * bw - (n - 1 - i) * gap;
    return { x, y: cssH() - PV_BAR + 8, w: bw, h };
  }

  /* ---------- 绘制 ---------- */

  function roundRect(g, x, y, w, h, r) {
    g.beginPath();
    g.moveTo(x + r, y);
    g.lineTo(x + w - r, y);
    g.quadraticCurveTo(x + w, y, x + w, y + r);
    g.lineTo(x + w, y + h - r);
    g.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    g.lineTo(x + r, y + h);
    g.quadraticCurveTo(x, y + h, x, y + h - r);
    g.lineTo(x, y + r);
    g.quadraticCurveTo(x, y, x + r, y);
    g.closePath();
  }

  function drawPanel() {
    if (disposed || !open) return;
    const wCss = cssW(), hCss = cssH();
    if (canvas.width !== wCss * 2 || canvas.height !== hCss * 2) placePanel();
    g2.save();
    g2.scale(2, 2);
    g2.clearRect(0, 0, wCss, hCss);
    g2.fillStyle = "rgba(10,15,24,0.92)";
    roundRect(g2, 0.5, 0.5, wCss - 1, hCss - 1, 14);
    g2.fill();
    g2.lineWidth = 2;
    g2.strokeStyle = "rgba(120,160,220,0.45)";
    g2.stroke();
    hotspots = [];
    menuHotspots = [];
    if (view === "list") drawList(wCss, hCss);
    else drawPreview(wCss, hCss);
    if (menu) { menu.items = menuItems(); drawActionMenu(wCss); } /* 浮层与最新可见状态同步 */
    /* 闪讯（撤销/收起/再显示的反馈；沉浸式看不到 DOM 状态栏） */
    const fmsg = performance.now() < flashUntil ? flashMsg : "";
    if (fmsg) {
      const fy = hCss - (view === "list" ? 14 : PV_BAR + 12);
      g2.font = "13px system-ui, sans-serif";
      const tw = Math.min(wCss - 40, g2.measureText(fmsg).width + 28);
      g2.fillStyle = "rgba(20,30,46,0.95)";
      roundRect(g2, (wCss - tw) / 2, fy - 20, tw, 26, 13);
      g2.fill();
      g2.fillStyle = "#9fc4ff";
      g2.textAlign = "center";
      g2.fillText(fmsg, wCss / 2, fy);
      g2.textAlign = "left";
    }
    g2.restore();
    if (mat.map !== tex) { mat.map = tex; mat.needsUpdate = true; }
    tex.needsUpdate = true;
    syncVideoMesh();
  }

  function headerBtn(g, x, label) {
    g.fillStyle = "rgba(46,64,96,0.65)";
    roundRect(g, x, 8, 54, 30, 15);
    g.fill();
    g.fillStyle = "#dfe8f4";
    g.font = "14px system-ui, sans-serif";
    g.textAlign = "center";
    g.textBaseline = "middle";
    g.fillText(label, x + 27, 24);
    g.textAlign = "left";
    g.textBaseline = "alphabetic";
    return { x, y: 8, w: 54, h: 30 };
  }

  function drawList(wCss, hCss) {
    const hs = headerBtn(g2, 12, "←");
    hs.act = "close";
    hotspots.push(hs);
    g2.fillStyle = "#dfe8f4";
    g2.font = "bold 16px system-ui, sans-serif";
    g2.fillText(t("xrFilesTitle"), 78, 24);
    g2.fillStyle = "#8fa3bd";
    g2.font = "12px system-ui, sans-serif";
    const n = filesCache.length;
    if (n) g2.fillText(tf("xrFilesCount", { n }), 78, 40);
    if (!n) {
      g2.fillStyle = "#7c90aa";
      g2.font = "13px system-ui, sans-serif";
      g2.textAlign = "center";
      g2.fillText(t("xrFilesEmpty"), wCss / 2, hCss / 2 + 4);
      g2.textAlign = "left";
      return;
    }
    const maxScroll = Math.max(0, n * ROW_H - (hCss - LIST_HEAD - LIST_PAD * 2));
    listScroll = Math.min(listScroll, maxScroll);
    g2.save();
    g2.beginPath();
    g2.rect(0, LIST_HEAD, wCss, hCss - LIST_HEAD - LIST_PAD);
    g2.clip();
    filesCache.forEach((f, i) => {
      const y = LIST_HEAD + i * ROW_H - listScroll;
      if (y + ROW_H < LIST_HEAD || y > hCss - LIST_PAD) return;
      if (i % 2 === 0) {
        g2.fillStyle = "rgba(255,255,255,0.045)";
        g2.fillRect(6, y, wCss - 12, ROW_H - 4);
      }
      g2.font = "19px system-ui, sans-serif";
      g2.fillText(kindIcon(f.kind), 15, y + 18);
      g2.fillStyle = "#eef3f9";
      g2.font = "14px system-ui, sans-serif";
      let name = f.name || "";
      const placeable = isPlaceable(f);
      while (g2.measureText(name).width > wCss - (placeable ? 160 : 130) && name.length > 2) name = name.slice(0, -2);
      g2.fillText(name, 46, y + 18);
      g2.fillStyle = "#7c90aa";
      g2.font = "11px system-ui, sans-serif";
      g2.fillText(`${f.updatedBy || ""} · ${relTime(f.updatedAt)} · ${fmtKB(f.size)}`, 46, y + 38, wCss - (placeable ? 164 : 62));
      if (placeable && canEdit()) {
        const pending = placementPending(f.id);
        const r = { x: wCss - 110, y: y + 4, w: 94, h: 28 };
        drawButton(g2, r, pending ? t("xrFileLoading") : t(f.world && f.world.visible ? "xrFileUnplace" : "xrFilePlace"), false, pending);
        /* 必须排在整行热点前：点开关不能同时进入预览。 */
        const top = Math.max(r.y, LIST_HEAD), bottom = Math.min(r.y + r.h, hCss - LIST_PAD);
        if (bottom > top) hotspots.push({ ...r, y: top, h: bottom - top, act: "togglePlace", fileId: f.id, dim: pending });
      }
      if (placeable && f.world && f.world.visible) {
        g2.fillStyle = "rgba(120,180,255,0.9)";
        g2.font = "11px system-ui, sans-serif";
        g2.textAlign = "right";
        g2.fillText(`${kindIcon(f.kind)} ${t("filePlaced")}`, wCss - 16, y + 43);
        g2.textAlign = "left";
      } else if (placeable && f.world && f.world.pose) {
        /* 摆过但已收起：标出来，便于知道哪些能在动作菜单里「再显示」 */
        g2.fillStyle = "#7c90aa";
        g2.font = "11px system-ui, sans-serif";
        g2.textAlign = "right";
        g2.fillText(t("xrFileHidden"), wCss - 16, y + 43);
        g2.textAlign = "left";
      }
    });
    g2.restore();
    hotspots.push({ x: 0, y: LIST_HEAD, w: wCss, h: hCss - LIST_HEAD - LIST_PAD, act: "row" });
  }

  function drawButton(g, r, label, active, dim) {
    g.fillStyle = dim ? "rgba(46,64,96,0.35)" : active ? "rgba(91,140,255,0.85)" : "rgba(46,64,96,0.65)";
    roundRect(g, r.x, r.y, r.w, r.h, 12);
    g.fill();
    g.lineWidth = 1.5;
    g.strokeStyle = dim ? "rgba(120,160,220,0.2)" : "rgba(91,140,255,0.6)";
    g.stroke();
    g.fillStyle = dim ? "#61708a" : "#dfe8f4";
    g.font = "13px system-ui, sans-serif";
    g.textAlign = "center";
    g.textBaseline = "middle";
    g.fillText(label, r.x + r.w / 2, r.y + r.h / 2 + 1);
    g.textAlign = "left";
    g.textBaseline = "alphabetic";
  }

  function previewButtons() {
    const btns = [];
    const editable = curFile && EDITABLE_KINDS.has(curFile.kind) && canEdit();
    if (pv && pv.type === "texture") {
      btns.push({ act: "play", label: pv.playing ? "⏸" : "▶" });
    }
    if (isPlaceable(curFile)) {
      if (canEdit()) btns.push({ act: "togglePlace", label: placementPending(curFile.id) ? t("xrFileLoading") : curFile.world && curFile.world.visible ? t("xrFileUnplace") : t("xrFilePlace"), dim: placementPending(curFile.id) });
      if (canTempPreview(curFile) && (!curFile.world || !curFile.world.visible)) btns.push({ act: "temp", label: t(tempFileId === curFile.id ? "xrFileHideModel" : "xrFileTemp") });
      btns.push({ act: "menu", label: "⋯ " + t("xrFileActions") }); /* 再显示/收起/撤销的集中入口 */
    }
    if (editable) btns.push({ act: "edit", label: t("xrFileEdit") });
    btns.push({ act: "close", label: t("xrFileClose") });
    return btns;
  }

  function drawButtons() {
    const btns = previewButtons();
    btns.forEach((b, i) => {
      const r = btnRect(i, btns.length);
      drawButton(g2, r, b.label, false, !!b.dim);
      hotspots.push({ ...r, act: b.act, dim: !!b.dim });
    });
  }

  function drawPreview(wCss, hCss) {
    const hs = headerBtn(g2, 12, "←");
    hs.act = "back";
    hotspots.push(hs);
    g2.fillStyle = "#dfe8f4";
    g2.font = "bold 15px system-ui, sans-serif";
    let title = curFile ? curFile.name : "";
    while (g2.measureText(title).width > wCss - 150 && title.length > 2) title = title.slice(0, -2);
    g2.fillText(title, 78, 26);
    if (curFile) {
      g2.fillStyle = "#7c90aa";
      g2.font = "11px system-ui, sans-serif";
      g2.fillText(`${curFile.updatedBy || ""} · ${relTime(curFile.updatedAt)} · ${fmtKB(curFile.size)}`, 78, 41);
    }
    const r = contentRect();
    if (!pv || pv.state === "loading") {
      g2.fillStyle = "#8fa3bd";
      g2.font = "15px system-ui, sans-serif";
      g2.textAlign = "center";
      g2.fillText(t("xrFileLoading"), wCss / 2, r.y + r.h / 2);
      g2.textAlign = "left";
    } else if (pv.state === "failed") {
      g2.fillStyle = "#c98a8a";
      g2.font = "15px system-ui, sans-serif";
      g2.textAlign = "center";
      g2.fillText(t("xrFileLoadFail"), wCss / 2, r.y + r.h / 2);
      g2.textAlign = "left";
    } else if (pv.type === "texture") {
      /* 视频在独立平面上；画布只留按钮，无内容热点 */
      if (mat.map !== tex) { mat.map = tex; mat.needsUpdate = true; }
    } else if (pv.type === "img") {
      const dw = Math.min(wCss - 32, pv.wCss);
      const scale = dw / pv.wCss;
      const fullDest = pv.fullH * scale;
      pv.scroll = Math.min(pv.scroll || 0, Math.max(0, fullDest - r.h));
      g2.fillStyle = pv.bg || "#10151d";
      g2.fillRect(8, r.y, wCss - 16, r.h);
      g2.save();
      g2.beginPath();
      g2.rect(8, r.y, wCss - 16, r.h);
      g2.clip();
      const sy = (pv.scroll || 0) / scale;
      const sh = Math.min(pv.fullH - sy, r.h / scale);
      g2.drawImage(pv.img, 0, sy, pv.wCss, sh, 8 + (wCss - 16 - dw) / 2, r.y, dw, sh * scale);
      g2.restore();
      if (fullDest > r.h) hotspots.push({ ...r, act: "scroll" });
    } else if (pv.type === "lines") {
      const lh = 22;
      const maxLines = Math.floor((r.h - 8) / lh);
      pv.scrollLine = Math.min(pv.scrollLine || 0, Math.max(0, pv.lines.length - maxLines));
      g2.fillStyle = pv.bg || "#10151d";
      g2.fillRect(8, r.y, wCss - 16, r.h);
      g2.save();
      g2.beginPath();
      g2.rect(8, r.y, wCss - 16, r.h);
      g2.clip();
      g2.font = MEASURE_FONT;
      g2.fillStyle = "#eef3f9";
      for (let i = 0; i < maxLines; i++) {
        const ln = pv.lines[(pv.scrollLine || 0) + i];
        if (ln === undefined) break;
        g2.fillText(ln, 16, r.y + 22 + i * lh);
      }
      g2.restore();
      if (pv.lines.length > maxLines) hotspots.push({ ...r, act: "scroll" });
    } else if (pv.type === "info") {
      g2.fillStyle = "#8fa3bd";
      g2.font = "14px system-ui, sans-serif";
      g2.textAlign = "center";
      const msg = curFile && (curFile.kind === "audio" || curFile.kind === "video" || curFile.kind === "other")
        ? t("xrFileView2d")
        : `${kindIcon(curFile.kind)}  ${curFile.name}`;
      g2.fillText(msg, wCss / 2, r.y + r.h / 2);
      g2.textAlign = "left";
    }
    if (pv && pv.type !== "texture") drawButtons();
    else drawButtons();
  }

  /* ---------- 动作菜单（预览页右上角的浮层，类似右键菜单）----------
     选中一个物体后在这里做「再显示 / 收起 / 临时预览 / 撤销」这类动作；
     点菜单外或 Esc 关闭。热点单独一列，判定优先于面板本身的热点。 */
  let menu = null;           /* { items: [{act,label,dim}] } */
  let menuHotspots = [];

  function menuItems() {
    const items = [];
    if (isPlaceable(curFile)) {
      const placed = !!(curFile.world && curFile.world.visible);
      if (canEdit()) items.push({ act: "menuReshow", label: placed ? t("xrFileUnplace") : t("xrFileReshow"), dim: placementPending(curFile.id) });
      if (!placed && placeChatModel && canTempPreview(curFile)) items.push({ act: "menuTemp", label: t(tempFileId === curFile.id ? "xrFileHideModel" : "xrFileTemp") });
      /* 随时可用的「找回」：拖飞/收起的物体一键回到面前 */
      if (canEdit() && placed) items.push({ act: "menuAdjust", label: t("xrFileAdjust"), dim: placementPending(curFile.id) });
      if (canEdit()) items.push({ act: "menuBring", label: t("xrFileBring"), dim: placementPending(curFile.id) });
      /* GLB 内置动画控制：仅已摆入且带动画；无动画不发条目（纯本地操作，无需 canEdit） */
      const rec = worldRecs.get(curFile.id);
      if (rec && rec.state === "ready" && rec.clips && rec.clips.length) {
        items.push({ act: "menuAnimToggle", label: (rec.animPaused ? "▶ " : "⏸ ") + t(rec.animPaused ? "xrFilePlay" : "xrFilePause") });
        if (rec.clips.length > 1) {
          items.push({ act: "menuAnimNext", label: "⇄ " + t("xrFileAnimNext") + " " + (rec.animIndex + 1) + "/" + rec.clips.length });
        }
      }
    }
    items.push({ act: "menuUndo", label: t("xrAdjUndo"), dim: undoStack.length === 0 });
    items.push({ act: "menuClose", label: t("xrFileClose") });
    return items;
  }
  function openMenu() {
    if (!curFile) return;
    menu = { items: menuItems() };
    drawPanel();
  }
  function closeMenu() {
    if (!menu) return;
    menu = null;
    menuHotspots = [];
    drawPanel();
  }

  const MENU_W = 230, MENU_ROW = 40, MENU_TITLE = 30, MENU_PAD = 10;
  function drawActionMenu(wCss) {
    const items = menu.items;
    const h = MENU_TITLE + items.length * MENU_ROW + MENU_PAD;
    const x = Math.max(8, wCss - MENU_W - 12), y = 50;
    g2.fillStyle = "rgba(14,20,32,0.97)";
    roundRect(g2, x, y, MENU_W, h, 12);
    g2.fill();
    g2.lineWidth = 2;
    g2.strokeStyle = "rgba(120,160,220,0.55)";
    g2.stroke();
    g2.fillStyle = "#8fa3bd";
    g2.font = "12px system-ui, sans-serif";
    let title = (curFile && curFile.name) || "";
    while (g2.measureText(title).width > MENU_W - 24 && title.length > 2) title = title.slice(0, -2);
    g2.fillText(title, x + 12, y + 20);
    items.forEach((it, i) => {
      const ry = y + MENU_TITLE + i * MENU_ROW;
      g2.fillStyle = it.dim ? "rgba(46,64,96,0.30)" : "rgba(46,64,96,0.7)";
      roundRect(g2, x + 8, ry + 2, MENU_W - 16, MENU_ROW - 6, 9);
      g2.fill();
      g2.fillStyle = it.dim ? "#61708a" : "#dfe8f4";
      g2.font = "14px system-ui, sans-serif";
      g2.fillText(it.label, x + 20, ry + MENU_ROW / 2 + 4);
      menuHotspots.push({ x: x + 8, y: ry + 2, w: MENU_W - 16, h: MENU_ROW - 6, act: it.act, dim: !!it.dim });
    });
  }
  async function runMenuAct(act) {
    const f = curFile;
    closeMenu();
    if (!f) return;
    if (act === "menuReshow") {
      toggleFilePlacement(f);
    } else if (act === "menuTemp") {
      toggleTempPreview(f);
    } else if (act === "menuAdjust") {
      if (f.world && f.world.visible) enterAdjust(f.id);
    } else if (act === "menuBring") {
      await bringToFront(f);
    } else if (act === "menuAnimToggle") {
      const rec = worldRecs.get(f.id);
      if (rec && rec.mixer) {
        rec.animPaused = !rec.animPaused;
        flash((rec.animPaused ? "⏸ " : "▶ ") + t(rec.animPaused ? "xrFilePause" : "xrFilePlay"));
      }
    } else if (act === "menuAnimNext") {
      const rec = worldRecs.get(f.id);
      if (rec && rec.mixer && rec.clips && rec.clips.length > 1) {
        rec.animIndex = (rec.animIndex + 1) % rec.clips.length;
        rec.action.stop();
        rec.action = rec.mixer.clipAction(rec.clips[rec.animIndex]);
        rec.action.play();
        rec.animPaused = false;
      }
    } else if (act === "menuUndo") {
      await undoLast();
    }
  }

  /* ---------- 打开 / 关闭 ---------- */

  function openPanel() {
    if (disposed || open) return;
    open = true;
    view = "list";
    curFile = null;
    pv = null;
    listScroll = 0;
    menu = null;
    menuHotspots = [];
    computeAnchor();
    placePanel();
    uiMesh.visible = true;
    drawPanel();
  }
  function closePanel() {
    if (!open) return;
    open = false;
    menu = null;
    menuHotspots = [];
    uiMesh.visible = false;
    closePreviewContent();
    placePanel();
    drawPanel();
  }
  function isOpen() { return open; }

  function clearTempPreview() {
    tempPreviewRequest = null;
    if (tempFileId == null) return;
    if (removeChatModel) removeChatModel("file:" + tempFileId);
    tempFileId = null;
  }
  async function toggleTempPreview(file) {
    if (!file || !placeChatModel || disposed) return;
    if (tempFileId === file.id) { clearTempPreview(); drawPanel(); return; }
    clearTempPreview();
    tempFileId = file.id;
    const request = tempPreviewRequest = {};
    drawPanel();
    const loaded = await placeChatModel("file:" + file.id, { downloadUrl: file.contentUrl });
    if (loaded === false && tempPreviewRequest === request) { tempFileId = null; tempPreviewRequest = null; drawPanel(); }
  }

  function closePreviewContent() {
    menu = null;            /* 换文件/回列表时动作菜单一并收掉 */
    menuHotspots = [];
    if (pv && pv.video) {
      try { pv.video.pause(); pv.video.removeAttribute("src"); pv.video.load(); } catch (e) {}
    }
    if (videoMesh.material.map) {
      videoMesh.material.map = null;
      videoMesh.material.color.set(0x0b0f17);
      videoMesh.material.needsUpdate = true;
    }
    if (pv && pv.videoTex) { pv.videoTex.dispose(); }
    if (pv && pv.objUrl) { URL.revokeObjectURL(pv.objUrl); }
    clearTempPreview();
    if (pv && pv.mdEl) { try { pv.mdEl.remove(); } catch (e) {} }
    videoMesh.visible = false;
    pv = null;
    curFile = null;
  }

  function openPreview(file) {
    if (disposed) return;
    if (!open) { open = true; computeAnchor(); uiMesh.visible = true; }
    closePreviewContent();
    view = "preview";
    curFile = file;
    pv = { state: "loading", type: "none", scroll: 0, scrollLine: 0, contentH: 240 };
    placePanel();
    drawPanel();
    loadPreviewContent(file);
  }
  function backToList() {
    closePreviewContent();
    view = "list";
    placePanel();
    drawPanel();
  }

  /* ---------- 分类型预览（任务 15） ---------- */

  function wrapText(text, maxW) {
    const mc = wrapText._c || (wrapText._c = document.createElement("canvas").getContext("2d"));
    mc.font = MEASURE_FONT;
    const lines = [];
    for (const para of String(text).replace(/\t/g, "    ").split("\n")) {
      let cur = "";
      for (const ch of para) {
        if (mc.measureText(cur + ch).width > maxW) { lines.push(cur); cur = ch; }
        else cur += ch;
      }
      lines.push(cur);
      if (lines.length > 4000) { lines.push("…"); break; }
    }
    return lines;
  }

  async function loadPreviewContent(file) {
    try {
      if (file.kind === "markdown") {
        if (!renderFileMarkdown || !rasterizeDom) throw new Error("no bridge");
        const el = await renderFileMarkdown(await fetchText(file.contentUrl));
        if (disposed || curFile !== file) { try { el.remove(); } catch (e) {} return; }
        try {
          const out = await rasterizeDom(el);
          if (disposed || curFile !== file) return;
          if (!out) throw new Error("raster fail");
          const dw = Math.min(PV_W - 32, out.wCss);
          pv = {
            state: "ok", type: "img", img: out.img, wCss: out.wCss, fullH: out.hCss, bg: out.bg,
            scroll: 0, contentH: out.hCss * (dw / out.wCss),
          };
        } finally {
          try { el.remove(); } catch (e) {}
        }
      } else if (file.kind === "image" || file.kind === "svg") {
        /* svg 同样走位图（createImageBitmap 不执行脚本） */
        const blob = await fetchBlob(file.contentUrl);
        const bmp = await createImageBitmap(blob);
        if (disposed || curFile !== file) { try { bmp.close(); } catch (e) {} return; }
        const wCss = PV_W - 32;
        const off = document.createElement("canvas");
        off.width = Math.min(wCss, bmp.width);
        off.height = Math.max(1, Math.round(off.width * (bmp.height / bmp.width)));
        off.getContext("2d").drawImage(bmp, 0, 0, off.width, off.height);
        try { bmp.close(); } catch (e) {}
        pv = {
          state: "ok", type: "img", img: off, wCss: off.width, fullH: off.height, bg: "#0b0f17",
          scroll: 0, contentH: off.height * (Math.min(wCss, off.width) / off.width),
        };
      } else if (file.kind === "text") {
        const text = await fetchText(file.contentUrl);
        if (disposed || curFile !== file) return;
        const lines = wrapText(text, PV_W - 40);
        pv = { state: "ok", type: "lines", lines, scrollLine: 0, contentH: Math.min(lines.length * 22, 700), bg: "#10151d" };
      } else if (propHost.has(file.kind)) {
        /* 插件预览只返回文本摘要；只有摆入世界时才 create，避免预览触发网络/媒体资源。 */
        let lines;
        try { lines = await propHost.preview(file.kind, { file, fetchText, fetchBlob, t, tf }); }
        catch (e) { lines = [t("xrFileLoadFail")]; }
        if (disposed || curFile !== file) return;
        pv = { state: "ok", type: "lines", lines, scrollLine: 0, contentH: Math.min(lines.length * 22, 700), bg: "#10151d" };
      } else if (file.kind === "video") {
        const blob = await fetchBlob(file.contentUrl);
        if (disposed || curFile !== file) return;
        const objUrl = URL.createObjectURL(blob);
        const video = document.createElement("video");
        video.src = objUrl;
        video.loop = true;
        video.muted = true;
        video.playsInline = true;
        const vtex = new THREE.VideoTexture(video);
        vtex.colorSpace = THREE.SRGBColorSpace;
        videoMesh.material.map = vtex;
        videoMesh.material.color.set(0xffffff);
        videoMesh.material.needsUpdate = true;
        pv = { state: "ok", type: "texture", video, videoTex: vtex, objUrl, playing: false, contentH: 480 };
        syncVideoMesh();
        video.addEventListener("loadeddata", () => { if (!disposed && pv && pv.video === video) { pv.videoTex.needsUpdate = true; syncVideoMesh(); } });
      } else {
        pv = { state: "ok", type: "info", contentH: 240 };
      }
    } catch (err) {
      if (!disposed && curFile === file) pv = { state: "failed", type: "none", contentH: 240 };
    }
    if (disposed) return;
    if (pv && pv.type === "texture") pv.contentH = 480;
    placePanel();
    drawPanel();
  }

  function toggleVideo() {
    if (!pv || pv.type !== "texture") return;
    if (pv.playing) { try { pv.video.pause(); } catch (e) {} pv.playing = false; }
    else { try { pv.video.play(); } catch (e) {} pv.playing = true; }
    drawPanel();
  }

  /* ---------- 编辑（任务 17）：HUD DOM textarea（dom-overlay/系统键盘） ---------- */

  let edit = null;
  let editRowEl = null;

  function buildEditRow() {
    if (!hud) return null;
    const row = document.createElement("div");
    row.className = "xr-file-edit hidden";
    row.innerHTML = `
      <textarea spellcheck="false"></textarea>
      <div class="xr-fe-btns">
        <button type="button" class="xr-btn" data-a="save"></button>
        <button type="button" class="xr-btn" data-a="cancel"></button>
        <span class="xr-fe-hint"></span>
      </div>`;
    const style = document.createElement("style");
    style.textContent = `
      #xrRoot .xr-file-edit { position: absolute; bottom: 58px; left: 50%; transform: translateX(-50%);
        width: min(560px, 72vw); display: flex; flex-direction: column; gap: 6px; z-index: 3; }
      #xrRoot .xr-file-edit.hidden { display: none; }
      #xrRoot .xr-file-edit textarea { width: 100%; height: 180px; resize: vertical;
        border: 1px solid #2c3d58; border-radius: 10px; background: rgba(16,22,34,0.9);
        color: #dfe8f4; font: 13px/1.5 "SF Mono", ui-monospace, monospace; padding: 8px 10px; outline: none; }
      #xrRoot .xr-file-edit textarea:focus { border-color: #5b8cff; }
      #xrRoot .xr-file-edit .xr-fe-btns { display: flex; gap: 8px; align-items: center; }
      #xrRoot .xr-file-edit .xr-fe-hint { color: #8fa3bd; font-size: 12px; flex: 1; text-align: right; }`;
    row.prepend(style);
    const area = row.querySelector("textarea");
    area.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "Escape") { e.preventDefault(); endEdit(); }
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); saveEdit(); }
    });
    area.addEventListener("keyup", (e) => e.stopPropagation());
    row.querySelector('[data-a="save"]').textContent = t("xrFileSave");
    row.querySelector('[data-a="cancel"]').textContent = t("xrFileCancel");
    row.querySelector('[data-a="save"]').addEventListener("click", saveEdit);
    row.querySelector('[data-a="cancel"]').addEventListener("click", endEdit);
    hud.appendChild(row);
    return row;
  }

  async function startEdit() {
    if (!curFile || !EDITABLE_KINDS.has(curFile.kind) || !canEdit() || disposed) return;
    let content = "";
    let meta = curFile;
    try {
      const single = await api(`${base()}/${curFile.id}`);
      meta = single.file;
      content = await fetchText(meta.contentUrl);
    } catch (err) {
      if (statusEl) statusEl.textContent = (err && err.message) || t("xrFileLoadFail");
      return;
    }
    if (disposed) return;
    if (!editRowEl) editRowEl = buildEditRow();
    if (!editRowEl) {
      if (statusEl) statusEl.textContent = t("xrFileView2d");
      return;
    }
    edit = { file: meta, base: meta.updatedAt };
    const area = editRowEl.querySelector("textarea");
    area.value = content;
    editRowEl.querySelector(".xr-fe-hint").textContent =
      /[一-鿿]/.test(content) || content.length > 400 ? t("xrFileEdit2dHint") : "";
    editRowEl.classList.remove("hidden");
    try { area.focus(); } catch (e) {}
  }
  function endEdit() {
    if (editRowEl) editRowEl.classList.add("hidden");
    edit = null;
  }
  async function saveEdit() {
    if (!edit || !editRowEl) return;
    const text = editRowEl.querySelector("textarea").value;
    try {
      const payload = await api(`${base()}/${edit.file.id}`, {
        method: "PUT",
        body: JSON.stringify({ content: text, baseUpdatedAt: edit.base }),
      });
      edit = { file: payload.file, base: payload.file.updatedAt };
      if (statusEl) statusEl.textContent = t("xrFileSaved");
      pollOnce();
    } catch (err) {
      const msg = err && err.message ? err.message : "";
      if (err && err.status === 409) {
        if (statusEl) statusEl.textContent = t("xrFileConflict");
        try {
          const single = await api(`${base()}/${edit.file.id}`);
          const latest = await fetchText(single.file.contentUrl);
          editRowEl.querySelector("textarea").value = latest;
          edit.base = single.file.updatedAt;
        } catch (e) {}
      } else if (statusEl) {
        statusEl.textContent = msg || t("xrSendFail");
      }
    }
  }

  /* ---------- 世界摆放（任务 16） ---------- */

  const worldRecs = new Map(); // fileId → { holder, file, state, box, pendingPlace }
  const placementBusy = new Set();

  function placementPending(id) {
    const rec = worldRecs.get(id);
    return placementBusy.has(id) || !!(rec && (rec.pendingPlace || rec.placing));
  }
  function toggleFilePlacement(file) {
    const latest = filesCache.find((f) => f.id === file.id);
    if (!latest || placementPending(latest.id)) return;
    if (latest.world && latest.world.visible) unplaceFile(latest);
    else placeFile(latest);
  }
  function currentWorldRec(rec) {
    return !disposed && worldRecs.get(rec.file.id) === rec;
  }

  function applyPose(rec) {
    if (adjust && adjust.fileId === rec.file.id) return; /* 调整中本地位姿优先 */
    const pose = (rec.file.world && rec.file.world.pose) || {};
    const pos = pose.position || [0, 0.5, 0];
    const rot = pose.rotation || [0, 0, 0];
    const sc = pose.scale || [1, 1, 1];
    rec.holder.position.set(pos[0], pos[1], pos[2]);
    rec.holder.rotation.set(rot[0] || 0, rot[1] || 0, rot[2] || 0);
    const s = Math.max(0.01, Math.abs(sc[0]));
    rec.holder.scale.set(s, s, s);
    rec.spinY = Number(pose.spin) || 0; /* 绕 Y 自转（度/秒），tick() 每帧累加 */
  }

  function removeWorld(id) {
    const rec = worldRecs.get(id);
    if (!rec) return;
    if (rec.doc) {
      try { rec.doc.dispose(); } catch (e) {}
      rec.doc = null;
    }
    if (rec.mixer) {
      rec.mixer.stopAllAction();
      rec.mixer.uncacheRoot(rec.mixer.getRoot());
      rec.mixer = null;
    }
    if (rec.media) { try { rec.media.dispose(); } catch (e) {} rec.media = null; }
    if (rec.prop) { try { rec.prop.dispose(); } catch (e) {} rec.prop = null; }
    if (saveTimers.has(id)) { clearTimeout(saveTimers.get(id)); saveTimers.delete(id); }
    worldGroup.remove(rec.holder);
    disposeObjectTree(rec.holder);
    worldRecs.delete(id);
    if (adjust && adjust.fileId === id) exitAdjust(false);
  }

  function newRec(file) {
    const holder = new THREE.Group();
    const wire = new THREE.Mesh(
      new THREE.BoxGeometry(1, 1, 1),
      new THREE.MeshBasicMaterial({ color: 0x3d5a8a, wireframe: true })
    );
    wire.position.y = 0.5;
    holder.add(wire);
    holder.userData.fileId = file.id;
    worldGroup.add(holder);
    const rec = { holder, file, state: "loading", box: null, pendingPlace: false };
    worldRecs.set(file.id, rec);
    return rec;
  }

  function syncWorld() {
    const want = filesCache.filter((f) => isPlaceable(f) && f.world && f.world.visible);
    const wantIds = new Set(want.map((f) => f.id));
    for (const [id, rec] of worldRecs) {
      const latest = filesCache.find((f) => f.id === id && isPlaceable(f));
      /* 首次摆放先加载、再写 visible=true；不能让别的文件的轮询更新取消它。 */
      if (!latest || (!wantIds.has(id) && !rec.pendingPlace && !rec.placing)) removeWorld(id);
      else rec.file = latest;
    }
    for (const f of want) {
      if (tempFileId === f.id) clearTempPreview();
      let rec = worldRecs.get(f.id);
      if (!rec) {
        rec = newRec(f);
        applyPose(rec);
        loadWorldModel(rec);
      } else {
        /* 文件内容被替换（updatedAt 变化）→ 重建模型；加载中不重建，等这轮完成后再看 */
        if (rec.loadedAt && f.updatedAt !== rec.loadedAt && rec.state !== "loading") {
          removeWorld(f.id);
          rec = newRec(f);
          applyPose(rec);
          loadWorldModel(rec);
        } else {
          rec.file = f;
          rec.pendingPlace = false; /* 另一客户端已摆入，按远端位姿显示，不重新计算 */
          rec.pendingScale = null;
          rec.pendingRespawn = false;
          /* 本地还有未落库的位姿（节流计时器/在途 PUT）时，绝不能用轮询里的旧位姿覆盖：
             拖到一半被 2.5s 轮询拉回去、松手瞬间弹回原点都是这个原因。 */
          if (rec.state === "ready" && !localPosePending(rec.file.id)) applyPose(rec);
        }
      }
    }
  }

  function loadWorldModel(rec) {
    (async () => {
      try {
        rec.loadedAt = rec.file.updatedAt; /* 内容替换后 syncWorld 据此重建模型 */
        const kind = rec.file.kind;
        let model, animations = [], box = null;
        if (kind === "video" || kind === "audio") {
          const media = await createMediaPlayer({
            file: rec.file, fetchBlob, fetchText, token,
            hud, t, flash, camera,
            isPresenting: opts.isPresenting || (() => false),
            storageKey: `wh.xrplayer.${roomName()}.${rec.file.id}`,
          });
          if (!currentWorldRec(rec)) { media.dispose(); return; }
          rec.media = media;
          model = media.object;
          box = media.box.clone();
        } else if (propHost.has(kind)) {
          const prop = await propHost.create(kind, {
            file: rec.file, fetchText, fetchBlob, token, relay, t, tf, hud, camera,
            canEdit: () => opts.canEdit(),
            isPresenting: opts.isPresenting || (() => false),
            onStatus: (text, kind2) => {
              if (statusEl && kind2 === "error" && text) statusEl.textContent = `${kindIcon(kind)} ${text}`;
            },
          });
          if (!currentWorldRec(rec)) { prop.dispose(); return; }
          rec.prop = prop;
          model = prop.object;
          box = prop.box.clone();
        } else if (isDoc(rec.file)) {
          /* 文本 / 富文本 → 文档卷轴（渲染结果 + 滚行条），和模型一样可拖放调整 */
          const doc = await buildDocScrollbox({
            file: rec.file,
            fetchText, renderFileDoc, rasterizeDom, t,
            meta: `${rec.file.updatedBy || ""} · ${relTime(rec.file.updatedAt)} · ${fmtKB(rec.file.size)}`,
          });
          if (!currentWorldRec(rec)) { doc.dispose(); return; }
          rec.doc = doc;
          model = doc.object;
          box = doc.box.clone();
        } else {
          const blob = await fetchBlob(rec.file.contentUrl);
          if (!currentWorldRec(rec)) return;
          if (kind === "image" || kind === "svg") {
            const pic = await buildPicture(blob);
            model = pic.object;
            box = pic.box.clone();
          } else {
            const format = modelFormatOf(rec.file.name, rec.file.mime) || "gltf";
            const parsed = await parseModel(format, await blob.arrayBuffer(), { renderer: opts.renderer });
            model = parsed.object;
            animations = parsed.animations;
          }
        }
        /* 同 id 收起后再显示会建立新 rec；旧回调不能复活旧物体或泄漏资源。 */
        if (!currentWorldRec(rec)) { if (model) disposeObjectTree(model); return; }
        if (!model) throw new Error("empty model");
        if (!box) box = new THREE.Box3().setFromObject(model);
        const center = box.getCenter(new THREE.Vector3());
        model.position.copy(center).negate();
        const placeholder = rec.holder.children[0];
        rec.holder.remove(placeholder);
        disposeObjectTree(placeholder);
        rec.holder.add(model);
        rec.box = box;
        rec.state = "ready";
        /* GLB/GLTF 内置动画（建议 #4）：只播第一段，避免互相覆盖的 clips 同时启动；
           mixer 作用在 model 内部节点上，与 holder 的摆放位姿分层不冲突。 */
        const clips = Array.isArray(animations) ? animations : [];
        rec.clips = clips;
        rec.mixer = null;
        if (clips.length) {
          rec.mixer = new THREE.AnimationMixer(model);
          rec.animIndex = 0;
          rec.animPaused = false;
          rec.action = rec.mixer.clipAction(clips[0]);
          rec.action.play();
        }
        if (rec.pendingPlace) doInitialPlace(rec, { scale: rec.pendingScale, respawn: !!rec.pendingRespawn });
        else applyPose(rec);
      } catch (err) {
        if (currentWorldRec(rec)) {
          rec.state = "failed";
          if (statusEl) statusEl.textContent = t("xrFileLoadFail");
          if (rec.pendingPlace) { rec.pendingPlace = false; rec.pendingScale = null; rec.pendingRespawn = false; removeWorld(rec.file.id); }
          drawPanel();
        }
      }
    })();
  }

  /* 「跑远/越界」判定：超出房间合理范围（拖飞、抬到天上、落到地下）→ 再显示时复位。
     阈值取略大于展厅墙半径 6m；房间场景外壳更大时也留有余量。 */
  const SAFE_RADIUS = 6.5;
  const SAFE_MAX_Y = 5;
  const SAFE_MIN_Y = -0.5;
  function poseIsLost(pose) {
    if (!pose || !Array.isArray(pose.position)) return true;
    const [x, y, z] = pose.position;
    if (![x, y, z].every(Number.isFinite)) return true;
    return Math.hypot(x, z) > SAFE_RADIUS || y > SAFE_MAX_Y || y < SAFE_MIN_Y;
  }

  /* 道具类（有真实米制尺寸的插件对象）按 1:1 摆放，不做「归一化到 1m」——
     看板 2.4m 宽归一化后只有 1m，会又小又矮。 */
  const NATURAL_SCALE_KINDS = new Set(["desk", "task_board"]);

  /* 每类道具的初始落点：dist = 用户面前距离，lift = 底边离地高度（看板抬到桌面以上） */
  function naturalPlacement(kind) {
    if (kind === "task_board") return { dist: 2.6, lift: 0.9 };
    return { dist: 1.6, lift: 0 };
  }

  /* 用户正前方的落点：面前 dist 米、限制在半径 5.5m 内（别放到墙外）、面向用户。
     y 需要知道物体原始包围盒，所以由调用方（doInitialPlace 或 frontPose）结合 box 计算。 */
  function frontSpot(dist = 1.6) {
    const p = camera.getWorldPosition(new THREE.Vector3());
    const fwd = new THREE.Vector3(0, 0, -1).applyQuaternion(camera.getWorldQuaternion(new THREE.Quaternion()));
    fwd.y = 0;
    if (fwd.lengthSq() < 1e-6) fwd.set(0, 0, -1); else fwd.normalize();
    let x = p.x + fwd.x * dist;
    let z = p.z + fwd.z * dist;
    const hr = Math.hypot(x, z);
    if (hr > 5.5) { x *= 5.5 / hr; z *= 5.5 / hr; }
    return { x, z, yaw: Math.atan2(p.x - x, p.z - z) };
  }

  /* 已就绪对象的「放到我面前」位姿（保留当前缩放，底边落地/落到该类道具的默认高度） */
  function frontPose(rec, scaleOpt) {
    const kind = (rec.file && rec.file.kind) || "";
    const preset = naturalPlacement(kind);
    const spot = frontSpot(preset.dist);
    const size = rec.box ? rec.box.getSize(new THREE.Vector3()) : new THREE.Vector3(0.5, 1, 0.5);
    const s = Number.isFinite(scaleOpt) && scaleOpt > 0 ? scaleOpt : rec.holder.scale.x || 1;
    return {
      position: [+spot.x.toFixed(4), +((size.y / 2) * s + preset.lift).toFixed(4), +spot.z.toFixed(4)],
      rotation: [0, +spot.yaw.toFixed(4), 0],
      scale: [+s.toFixed(4), +s.toFixed(4), +s.toFixed(4)],
    };
  }

  /* 摆入（任务 16）：**已收起过的**按服务端保留的位姿复现；位姿跑远/越界时复位到
     用户正前方（保留原缩放）；只在从未摆过时才按 Box3 ~1m 归一化算初始位姿。 */
  async function placeFile(file) {
    if (!canEdit()) { if (statusEl) statusEl.textContent = t("xrFileNoPerm"); return; }
    if (disposed || placementPending(file.id)) return;
    file = filesCache.find((f) => f.id === file.id);
    if (!file || (file.world && file.world.visible)) return;
    if (tempFileId === file.id) clearTempPreview();
    const stored = file.world && file.world.pose;
    if (stored && stored.position) {
      /* 拖飞/越界过：不按原位姿复现，复位到用户正前方（保留原缩放） */
      if (poseIsLost(stored)) {
        const scale0 = Array.isArray(stored.scale) ? stored.scale[0] : null;
        let rec0 = worldRecs.get(file.id);
        if (!rec0) {
          rec0 = newRec(file);
          rec0.pendingPlace = true;
          rec0.pendingScale = scale0;
          rec0.pendingRespawn = true;
          loadWorldModel(rec0);
          drawPanel();
          return;
        }
        if (rec0.state !== "ready") {
          rec0.pendingPlace = true;
          rec0.pendingScale = scale0;
          rec0.pendingRespawn = true;
          return;
        }
        if (rec0.placing) return;
        doInitialPlace(rec0, { scale: scale0, respawn: true });
        return;
      }
      const undo = pushUndo(file, "place", snapshotOf(file)); /* 再显示可撤销（撤销 = 又收起来） */
      placementBusy.add(file.id);
      drawPanel();
      try {
        await putPlacement(file.id, {
          visible: true,
          position: stored.position,
          rotation: stored.rotation || [0, 0, 0],
          scale: stored.scale || [1, 1, 1],
          ...(stored.spin != null ? { spin: stored.spin } : {}),
        });
        flash(t("xrFilePoseRestored"));
      } catch (err) {
        removeUndo(undo);
        if (statusEl) statusEl.textContent = (err && err.message) || t("xrSendFail");
      } finally {
        placementBusy.delete(file.id);
        drawPanel();
      }
      return;
    }
    let rec = worldRecs.get(file.id);
    if (!rec) {
      rec = newRec(file);
      rec.pendingPlace = true;
      loadWorldModel(rec);
      drawPanel();
      return;
    }
    if (rec.state !== "ready") { rec.pendingPlace = true; return; }
    if (rec.placing) return;
    rec.pendingPlace = false;
    doInitialPlace(rec);
  }

  async function doInitialPlace(rec, opts) {
    if (!currentWorldRec(rec) || rec.placing || rec.state !== "ready") return;
    rec.placing = true;
    rec.pendingPlace = false;
    const o = opts || {};
    const kind = (rec.file && rec.file.kind) || "";
    const preset = naturalPlacement(kind);
    const spot = frontSpot(preset.dist);
    const rotY = spot.yaw;
    const size = rec.box.getSize(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z) || 1;
    /* 复位/放到我面前：保留原缩放；首次摆入：道具按 1:1 真实尺寸，其它归一化到约 1m */
    const natural = NATURAL_SCALE_KINDS.has(kind);
    const s = Number.isFinite(o.scale) && o.scale > 0
      ? THREE.MathUtils.clamp(o.scale, 0.02, MAX_WORLD_SCALE)
      : natural ? 1 : THREE.MathUtils.clamp(1.0 / maxDim, 0.02, MAX_WORLD_SCALE);
    const undoFile = filesCache.find((f) => f.id === rec.file.id);
    const undo = undoFile && !(undoFile.world && undoFile.world.visible) ? pushUndo(undoFile, "place", snapshotOf(undoFile)) : null;
    try {
      const payload = await api(`${base()}/${rec.file.id}/placement`, {
        method: "PUT",
        body: JSON.stringify({
          visible: true,
          position: [+spot.x.toFixed(4), +((size.y / 2) * s + preset.lift).toFixed(4), +spot.z.toFixed(4)],
          rotation: [0, +rotY.toFixed(4), 0],
          scale: [s, s, s],
        }),
      });
      if (!currentWorldRec(rec)) return;
      applyFilePayload(payload.file, payload.revision);
      flash(o.respawn ? t("xrFileRespawned") : t("xrFilePlace"));
    } catch (err) {
      removeUndo(undo); /* 只移除本次失败操作，不能弹掉其他文件的并发操作 */
      if (currentWorldRec(rec)) removeWorld(rec.file.id);
      if (statusEl) statusEl.textContent = (err && err.message) || t("xrSendFail");
    } finally {
      rec.placing = false;
      drawPanel();
    }
  }

  /* 「放到我面前」：不管已显示/已收起、拖到多远，都拉回用户正前方（保留缩放）。
     已就绪 → 直接算位姿写服务端；未显示/未就绪 → 加载完成后走 doInitialPlace。 */
  async function bringToFront(file) {
    if (!canEdit()) { if (statusEl) statusEl.textContent = t("xrFileNoPerm"); return; }
    if (disposed || placementPending(file.id)) return;
    file = filesCache.find((f) => f.id === file.id);
    if (!file) return;
    if (tempFileId === file.id) clearTempPreview();
    const stored = file.world && file.world.pose;
    const scale0 = Array.isArray(stored && stored.scale) ? stored.scale[0] : null;
    const visible = !!(file.world && file.world.visible);
    const rec = worldRecs.get(file.id);
    if (visible && rec && rec.state === "ready" && rec.box) {
      if (rec.placing) return;
      /* 道具类「找回」时复位到真实尺寸：先前被归一化/手滑缩小的看板一次就恢复正常大小 */
      const pose = frontPose(rec, NATURAL_SCALE_KINDS.has(file.kind) ? 1 : scale0);
      const undo = pushUndo(file, "move", snapshotOf(file));
      placementBusy.add(file.id);
      drawPanel();
      try {
        await putPlacement(file.id, {
          visible: true,
          ...pose,
          ...(stored && stored.spin != null ? { spin: stored.spin } : {}),
        });
        flash(t("xrFileBrought"));
      } catch (err) {
        removeUndo(undo);
        if (statusEl) statusEl.textContent = (err && err.message) || t("xrSendFail");
      } finally {
        placementBusy.delete(file.id);
        drawPanel();
      }
      return;
    }
    let r2 = rec;
    if (!r2) {
      r2 = newRec(file);
      r2.pendingPlace = true;
      r2.pendingScale = scale0;
      r2.pendingRespawn = true;
      loadWorldModel(r2);
      drawPanel();
      return;
    }
    if (r2.state !== "ready") {
      r2.pendingPlace = true;
      r2.pendingScale = scale0;
      r2.pendingRespawn = true;
      drawPanel();
      return;
    }
    if (r2.placing) return;
    doInitialPlace(r2, { scale: scale0, respawn: true });
  }

  function applyFilePayload(f2, rev) {
    const i = filesCache.findIndex((x) => x.id === f2.id);
    if (i >= 0) filesCache[i] = f2;
    if (rev != null) revision = Math.max(revision, rev);
    const rec = worldRecs.get(f2.id);
    if (rec) rec.file = f2;
    syncWorld();
    if (view === "preview" && curFile && curFile.id === f2.id) { curFile = f2; drawPanel(); }
    else if (view === "list") drawPanel();
  }

  async function unplaceFile(file) {
    if (!canEdit()) { if (statusEl) statusEl.textContent = t("xrFileNoPerm"); return; }
    if (disposed || placementPending(file.id)) return;
    file = filesCache.find((f) => f.id === file.id);
    if (!file || !file.world || !file.world.visible) return;
    const localPose = poseOf(file.id);
    /* 结束调整会先发出最后一次位姿保存；等待它完成后再 PUT visible=false，
       否则立即点击隐藏会丢掉刚才的调整，或被较慢的 visible=true 覆盖。 */
    if (adjust && adjust.fileId === file.id) exitAdjust();
    placementBusy.add(file.id);
    if (saveTimers.has(file.id)) { clearTimeout(saveTimers.get(file.id)); saveTimers.delete(file.id); }
    const before = snapshotOf(file);
    if (localPose) Object.assign(before, localPose);
    const undo = pushUndo(file, "unplace", before); /* 收起可撤销：撤销时按保留位姿再显示 */
    drawPanel();
    try {
      /* 已发出的拖拽保存也要先完成，否则它的 visible=true 会把模型重新显示。 */
      if (poseWrites.has(file.id)) await poseWrites.get(file.id).catch(() => {});
      if (disposed) return;
      const payload = await api(`${base()}/${file.id}/placement`, { method: "PUT", body: JSON.stringify({ visible: false }) });
      if (disposed) return;
      applyFilePayload(payload.file, payload.revision);
      flash(t("xrFileUnplace"));
    } catch (err) {
      removeUndo(undo);
      if (statusEl) statusEl.textContent = (err && err.message) || t("xrSendFail");
    } finally {
      placementBusy.delete(file.id);
      drawPanel();
    }
  }

  /* 拖拽节流保存：500ms 合并；松手立即保存 */
  const saveTimers = new Map();
  const poseWrites = new Map();
  function poseOf(fileId) {
    const rec = worldRecs.get(fileId);
    if (!rec) return null;
    return {
      position: [+rec.holder.position.x.toFixed(4), +rec.holder.position.y.toFixed(4), +rec.holder.position.z.toFixed(4)],
      rotation: [0, +rec.holder.rotation.y.toFixed(4), 0],
      scale: [+rec.holder.scale.x.toFixed(4), +rec.holder.scale.y.toFixed(4), +rec.holder.scale.z.toFixed(4)],
    };
  }
  async function putPose(fileId) {
    const pose = poseOf(fileId);
    if (!pose || disposed || placementBusy.has(fileId)) return;
    const previous = poseWrites.get(fileId);
    const write = (async () => {
      if (previous) await previous.catch(() => {});
      if (disposed) return;
      return api(`${base()}/${fileId}/placement`, {
        method: "PUT", body: JSON.stringify({ visible: true, ...pose }),
      });
    })();
    poseWrites.set(fileId, write);
    try {
      const payload = await write;
      /* 写成功就把服务端版本号吃进来：否则轮询里一条「发出早于这次保存、带回旧位姿的 GET」
         版本号不会低于本地，守卫拦不住 → applyPose 把刚拖到的地方拉回去（松手弹回原点）。
         同时把这条文件的世界位姿换成自己刚写的，缓存与场景别各说各话。 */
      if (payload && payload.revision != null) revision = Math.max(revision, payload.revision);
      if (payload && payload.file) {
        const i = filesCache.findIndex((f) => f.id === fileId);
        if (i >= 0) filesCache[i] = payload.file;
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = (err && err.message) || t("xrSendFail");
    } finally {
      if (poseWrites.get(fileId) === write) poseWrites.delete(fileId);
    }
  }
  /* 本地位姿是否还在路上（节流计时器未触发或 PUT 未回包） */
  function localPosePending(fileId) {
    return !!(fileId != null && (saveTimers.has(fileId) || poseWrites.has(fileId)));
  }
  function scheduleSave(fileId) {
    if (saveTimers.has(fileId)) return;
    saveTimers.set(fileId, setTimeout(() => {
      saveTimers.delete(fileId);
      putPose(fileId);
    }, SAVE_THROTTLE_MS));
  }
  function flushSave(fileId) {
    if (saveTimers.has(fileId)) { clearTimeout(saveTimers.get(fileId)); saveTimers.delete(fileId); }
    putPose(fileId);
  }

  /* ---------- 撤销（全局栈，20 步）----------
     一条「操作」入栈一次：一次调整会话（进入调整 → 退出，且位姿确有变化）算一条；
     收起 / 摆入（再显示）各算一条。撤销回退栈顶那条（可能是别的物体）并选中它；
     调整中按撤销 = 放弃本次未提交的调整（回到进入调整时的位姿，不入栈）。 */
  const UNDO_MAX = 20;
  const undoStack = [];      /* { fileId, name, before, label } */
  let adjBasis = null;       /* 本次调整会话开始时的快照 */
  let flashMsg = "";
  let flashUntil = 0;
  const UNDO_LABEL_KEY = { move: "xrAdjMove", rotate: "xrAdjRotate", scale: "xrAdjScale", place: "xrFilePlace", unplace: "xrFileUnplace" };

  let flashTimer = null;
  /* 闪讯：画在调整条 / 面板画布上（沉浸式里没有 DOM 状态栏），到点再重绘一次清掉 */
  function flash(text, ms) {
    const hold = ms || 2500;
    flashMsg = String(text || "");
    flashUntil = performance.now() + hold;
    redrawFlash();
    if (flashTimer) clearTimeout(flashTimer);
    flashTimer = setTimeout(() => { flashTimer = null; redrawFlash(); }, hold + 60);
  }
  function redrawFlash() {
    if (adjBarMesh && adjBarMesh.visible) drawAdjustBar();
    if (open) drawPanel();
  }

  /* 位姿快照：收起后没有 rec，但 payload 里仍带着服务端保留的 world.pose */
  function snapshotOf(file) {
    const w = (file && file.world) || null;
    const p = (w && w.pose) || {};
    return {
      visible: !!(w && w.visible),
      position: p.position || null,
      rotation: p.rotation || null,
      scale: p.scale || null,
      spin: p.spin == null ? null : p.spin,
    };
  }
  function samePose(a, b) {
    const vec = (v, d) => (Array.isArray(v) && v.length >= 3 ? v : d);
    const A = [vec(a.position, [0, 0, 0]), vec(a.rotation, [0, 0, 0]), vec(a.scale, [1, 1, 1])];
    const B = [vec(b.position, [0, 0, 0]), vec(b.rotation, [0, 0, 0]), vec(b.scale, [1, 1, 1])];
    for (let i = 0; i < 3; i++) {
      for (let j = 0; j < 3; j++) if (Math.abs(A[i][j] - B[i][j]) > 1e-3) return false;
    }
    return true;
  }
  function pushUndo(file, label, before) {
    if (!file) return;
    const item = { fileId: file.id, name: file.name || "", before, label };
    undoStack.push(item);
    while (undoStack.length > UNDO_MAX) undoStack.shift();
    return item;
  }
  function removeUndo(item) {
    const i = undoStack.indexOf(item);
    if (i >= 0) undoStack.splice(i, 1);
  }
  function placementBody(snap) {
    const body = { visible: !!snap.visible };
    if (snap.position) body.position = snap.position;
    if (snap.rotation) body.rotation = snap.rotation;
    if (snap.scale) body.scale = snap.scale;
    if (snap.spin != null) body.spin = snap.spin;
    return body;
  }
  async function putPlacement(fileId, body) {
    const payload = await api(`${base()}/${fileId}/placement`, { method: "PUT", body: JSON.stringify(body) });
    if (!disposed) applyFilePayload(payload.file, payload.revision);
    return payload;
  }

  async function undoLast() {
    /* 调整中：放弃本次未提交的调整 */
    if (adjust && adjBasis && adjBasis.fileId === adjust.fileId) {
      const before = adjBasis.before;
      const rec = worldRecs.get(adjust.fileId);
      if (rec && rec.state === "ready") {
        const pos = before.position || [0, 0.5, 0];
        rec.holder.position.set(pos[0], pos[1], pos[2]);
        rec.holder.rotation.set(0, (before.rotation || [0, 0, 0])[1] || 0, 0);
        const s = Math.max(0.01, Math.abs((before.scale || [1, 1, 1])[0]));
        rec.holder.scale.set(s, s, s);
      }
      adjBasis = null;
      flash(t("xrAdjDiscard"));
      return;
    }
    const item = undoStack.pop();
    if (!item) { flash(t("xrUndoEmpty")); return; }
    const file = filesCache.find((f) => f.id === item.fileId);
    if (!file) { flash(t("xrUndoGone")); return; }
    try {
      await putPlacement(file.id, placementBody(item.before));
      const what = t(UNDO_LABEL_KEY[item.label] || "xrAdjMove");
      flash(tf("xrUndoDone", { what: `${what} · ${item.name}` }));
      /* 选中被撤销的对象：世界里在就进调整（顺手可再调），否则（已收起）打开它的预览页 */
      const rec = worldRecs.get(file.id);
      if (rec && rec.state === "ready" && !adjust) enterAdjust(file.id);
      else if (open) openPreview(filesCache.find((f) => f.id === file.id) || file);
    } catch (err) {
      flash((err && err.message) || t("xrSendFail"));
    }
  }

  /* ---------- 调整模式（移动 / 旋转 / 缩放 / 收起 / 撤销 / 完成） ---------- */

  let adjust = null; // { fileId, submode, rotRaw }

  /* 旋转步进：拖动与摇杆都吸附到 5° 的倍数（rotRaw 保存摇杆的连续累计值，
     否则每帧对已吸附值取整会吃掉增量、永远转不动） */
  const ROT_STEP = THREE.MathUtils.degToRad(5);
  function snapRot(a) { return Math.round(a / ROT_STEP) * ROT_STEP; }

  /* 升降：Shift+拖 / 滚轮 / 右摇杆上下。底边不低于地面，中心不高于 5m */
  let shiftDown = false;
  const onShiftKey = (e) => { shiftDown = !!e.shiftKey; };
  const onShiftBlur = () => { shiftDown = false; };
  window.addEventListener("keydown", onShiftKey);
  window.addEventListener("keyup", onShiftKey);
  window.addEventListener("blur", onShiftBlur);
  const LIFT_MAX_Y = 5;
  function clampLiftY(rec, y) {
    const halfH = rec.box ? (rec.box.getSize(new THREE.Vector3()).y * rec.holder.scale.y) / 2 : 0;
    return THREE.MathUtils.clamp(y, halfH, Math.max(halfH, LIFT_MAX_Y));
  }
  /* 滚轮升降：仅移动模式且指着正在调整的模型；返回 true = 已消费 */
  function liftByWheel(ray, deltaY) {
    if (disposed || !adjust || adjust.submode !== "move") return false;
    const w = worldPick(ray);
    if (!w || w.fileId !== adjust.fileId) return false;
    const rec = worldRecs.get(adjust.fileId);
    if (!rec) return false;
    const step = -Math.sign(deltaY) * 0.05; /* 每格 5cm，滚轮向上 = 升高 */
    rec.holder.position.y = clampLiftY(rec, rec.holder.position.y + step);
    scheduleSave(adjust.fileId);
    return true;
  }

  const adjBarMesh = (() => {
    const c = document.createElement("canvas");
    c.width = 1000; c.height = ADJ_BAR_H;
    const gg = c.getContext("2d");
    const mesh = new THREE.Mesh(
      new THREE.PlaneGeometry(1, 1),
      new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(c), transparent: true, depthWrite: false, toneMapped: false })
    );
    mesh.material.map.colorSpace = THREE.SRGBColorSpace;
    mesh.userData = { c, g: gg };
    mesh.visible = false;
    group.add(mesh);
    return mesh;
  })();

  const ADJ_BTNS = [
    ["move", "xrAdjMove"], ["rotate", "xrAdjRotate"], ["scale", "xrAdjScale"],
    ["unplace", "xrFileUnplace"], ["undo", "xrAdjUndo"], ["done", "xrAdjDone"],
  ];
  const adjBtnRect = (i) => ({ x: 16 + i * 166, y: 16, w: 150, h: 96 });

  function drawAdjustBar() {
    const { c, g } = adjBarMesh.userData;
    g.clearRect(0, 0, c.width, c.height);
    g.fillStyle = "rgba(10,15,24,0.9)";
    roundRect(g, 2, 2, c.width - 4, c.height - 4, 26);
    g.fill();
    g.lineWidth = 4;
    g.strokeStyle = "rgba(120,160,220,0.5)";
    g.stroke();
    ADJ_BTNS.forEach(([act, key], i) => {
      const r = adjBtnRect(i);
      const dim = act === "unplace" ? !canEdit() : act === "undo" ? undoStack.length === 0 : false;
      g.fillStyle = dim ? "rgba(46,64,96,0.35)" : adjust && adjust.submode === act ? "rgba(91,140,255,0.9)" : "rgba(46,64,96,0.65)";
      roundRect(g, r.x, r.y, r.w, r.h, 20);
      g.fill();
      g.fillStyle = dim ? "#61708a" : "#dfe8f4";
      g.font = "bold 40px system-ui, sans-serif";
      g.textAlign = "center";
      g.textBaseline = "middle";
      g.fillText(t(key), r.x + r.w / 2, r.y + r.h / 2);
    });
    /* 闪讯行（沉浸式里 statusEl 看不到，所以画在条上） */
    const msg = performance.now() < flashUntil ? flashMsg : "";
    if (msg) {
      g.fillStyle = "#9fc4ff";
      g.font = "26px system-ui, sans-serif";
      g.textAlign = "center";
      g.textBaseline = "middle";
      g.fillText(msg, c.width / 2, ADJ_BAR_H - 30);
    }
    g.textAlign = "left";
    g.textBaseline = "alphabetic";
    adjBarMesh.material.map.needsUpdate = true;
  }

  function enterAdjust(fileId) {
    if (!canEdit()) { if (statusEl) statusEl.textContent = t("xrFileNoPerm"); return; }
    const rec = worldRecs.get(fileId);
    if (!rec) return;
    /* 记下会话开始时的位姿：退出时若确有变化，就作为一条可撤销操作入栈 */
    const file = filesCache.find((f) => f.id === fileId);
    adjBasis = file ? { fileId, before: snapshotOf(file) } : null;
    adjust = { fileId, submode: "move", rotRaw: null };
    drawAdjustBar();
    adjBarMesh.visible = true;
    adjBarMesh.scale.set(1.05, 1.05 * (ADJ_BAR_H / 1000), 1);
    placeAdjustBar();
    if (statusEl) statusEl.textContent = t("xrAdjHint");
  }

  /* 调整条跟手：模型被拖走/拖高/缩小时条跟着走，否则「完成」会留在原地找不到。
     同时把它钳进画面：看板这类 2.4m 宽的道具贴脸时，物体顶部中心会落在屏幕外，
     条跟着出屏就等于按钮消失。做法＝取物体顶部在相机空间的位置，z 压到 1.2m，
     x/y 按 FOV 的安全边距钳制，朝向始终对着相机。 */
  function placeAdjustBar() {
    if (!adjust) return;
    const rec = worldRecs.get(adjust.fileId);
    if (!rec) return;
    const wp = rec.holder.getWorldPosition(new THREE.Vector3());
    const size = rec.box ? rec.box.getSize(new THREE.Vector3()) : new THREE.Vector3(1, 1, 1);
    const top = new THREE.Vector3(wp.x, wp.y + Math.max(0.35, (size.y * rec.holder.scale.y) / 2 + 0.3), wp.z);
    const local = top.clone().applyMatrix4(camera.matrixWorldInverse);
    const z = local.z < -1.2 ? local.z : -1.2;           /* 物体太近/在身后：退到 1.2m */
    const tanH = Math.tan((camera.fov * Math.PI) / 360);
    const halfW = 1.05 / 2;
    const halfH = (1.05 * (ADJ_BAR_H / 1000)) / 2;
    const maxX = Math.max(0, Math.abs(z) * tanH * camera.aspect * 0.86 - halfW);
    const maxY = Math.max(0, Math.abs(z) * tanH * 0.86 - halfH);
    const inCam = new THREE.Vector3(
      THREE.MathUtils.clamp(local.x, -maxX, maxX),
      THREE.MathUtils.clamp(local.y, -maxY, maxY),
      z,
    );
    const world = camera.localToWorld(inCam);
    adjBarMesh.position.copy(group.worldToLocal(world));
    const e = new THREE.Euler().setFromQuaternion(camera.getWorldQuaternion(new THREE.Quaternion()), "YXZ");
    adjBarMesh.rotation.y = e.y;
  }
  function exitAdjust(save) {
    if (adjust && save !== false) {
      flushSave(adjust.fileId);
      const base = adjBasis;
      const file = filesCache.find((f) => f.id === adjust.fileId);
      const pose = poseOf(adjust.fileId);
      if (base && base.fileId === adjust.fileId && file && pose && !samePose(base.before, pose)) {
        pushUndo(file, adjust.submode, base.before); /* 一次调整会话 = 一条撤销 */
      }
    }
    adjBasis = null;
    adjust = null;
    adjBarMesh.visible = false;
    if (statusEl && statusEl.textContent === t("xrAdjHint")) statusEl.textContent = "";
  }
  function adjusting() { return !!adjust; }

  function adjBarPick(ray) {
    if (!adjBarMesh.visible) return null;
    const hits = ray.intersectObject(adjBarMesh, false);
    if (!hits.length) return null;
    const uv = hits[0].uv;
    const px = uv.x * 1000, py = (1 - uv.y) * ADJ_BAR_H;
    for (let i = 0; i < ADJ_BTNS.length; i++) {
      const r = adjBtnRect(i);
      if (px >= r.x && px <= r.x + r.w && py >= r.y && py <= r.y + r.h) return ADJ_BTNS[i][0];
    }
    return "bar";
  }

  /* ---------- 射线交互（桌面 + 手柄统一入口） ---------- */

  function uiHit(ray) {
    if (!open || !uiMesh.visible) return null;
    const hits = ray.intersectObject(uiMesh, false);
    if (!hits.length) return null;
    const uv = hits[0].uv;
    return { px: uv.x * cssW(), py: (1 - uv.y) * cssH() };
  }

  function worldPick(ray) {
    const hits = ray.intersectObjects(worldGroup.children, true);
    for (const h of hits) {
      let o = h.object;
      while (o && o.parent !== worldGroup) o = o.parent;
      if (o && o.userData.fileId != null) {
        const part = h.object.userData.mediaPart || h.object.userData.docPart || null;
        return { fileId: o.userData.fileId, part, uv: h.uv };
      }
    }
    return null;
  }

  /* 射线命中文档卷轴 → { rec, doc, uv }；其余世界对象或射线先命中文件面板时返回 null */
  function docAtRay(ray) {
    if (uiHit(ray)) return null; /* 面板浮在物体前面：不能隔着面板拖动卷轴 */
    const w = worldPick(ray);
    if (!w || !w.uv) return null;
    const rec = worldRecs.get(w.fileId);
    if (!rec || !rec.doc) return null;
    return { rec, doc: rec.doc, uv: w.uv };
  }

  /* 返回 true = 已消费（点击落在文件 UI 或世界模型上） */
  function handlePick(ray) {
    if (disposed) return false;
    if (adjBarMesh.visible) {
      const act = adjBarPick(ray);
      if (act) {
        if (act === "move" || act === "rotate" || act === "scale") {
          adjust.submode = act;
          const rec0 = worldRecs.get(adjust.fileId);
          adjust.rotRaw = act === "rotate" && rec0 ? rec0.holder.rotation.y : null;
          drawAdjustBar();
        }
        else if (act === "done") exitAdjust();
        else if (act === "undo") undoLast();
        else if (act === "unplace" && adjust) { const f = filesCache.find((x) => x.id === adjust.fileId); if (f) unplaceFile(f); }
        return true;
      }
    }
    /* 动作菜单优先：点在菜单上就执行，点在菜单外则关掉菜单并吃掉这一次点击 */
    if (menu) {
      const mhit = uiHit(ray);
      if (mhit) {
        const spot = menuHotspots.find((h) => mhit.px >= h.x && mhit.px <= h.x + h.w && mhit.py >= h.y && mhit.py <= h.y + h.h);
        if (spot && !spot.dim) runMenuAct(spot.act);
        else closeMenu();
        return true;
      }
    }
    const hit = uiHit(ray);
    if (hit) {
      const spot = hotspots.find((h) => hit.px >= h.x && hit.px <= h.x + h.w && hit.py >= h.y && hit.py <= h.y + h.h);
      if (spot && !spot.dim) {
        if (view === "list") {
          if (spot.act === "close") closePanel();
          else if (spot.act === "togglePlace") {
            const f = filesCache.find((f) => f.id === spot.fileId);
            if (f) toggleFilePlacement(f);
          }
          else if (spot.act === "row") {
            const idx = Math.floor((hit.py - LIST_HEAD + listScroll) / ROW_H);
            const f = filesCache[idx];
            if (f) openPreview(f);
          }
        } else if (spot.act === "back") backToList();
        else if (spot.act === "close") { endEdit(); closePanel(); }
        else if (spot.act === "menu") openMenu();
        else if (spot.act === "edit") startEdit();
        else if (spot.act === "togglePlace") { if (curFile) toggleFilePlacement(curFile); }
        else if (spot.act === "temp") {
          if (curFile) toggleTempPreview(curFile);
        } else if (spot.act === "play") toggleVideo();
      }
      return true;
    }
    /* 插件自行决定是否消费点击；未消费时沿用通用摆放调整。
       严格 `=== true`：插件若误把 pick 写成 async，返回的 Promise 恒为真会吞掉所有点击，
       让该道具永远选不中、也就改不了位置和大小。宁可当作「没消费」放行给通用摆放。 */
    const mp = worldPick(ray);
    if (mp) {
      const rec = worldRecs.get(mp.fileId);
      if (rec && rec.prop && rec.prop.pick(mp) === true) return true;
    }
    /* 核心播放器控制条：直接播放控制，不进入摆放调整（调整中也可用） */
    if (mp && mp.part === "controls") {
      const rec = worldRecs.get(mp.fileId);
      if (rec && rec.media && mp.uv) { rec.media.pickControls(mp.uv); return true; }
    }
    /* 文档卷轴滚行条：点击 = 跳转，不进入摆放调整（点正文仍可选中拖动） */
    const docHit = docAtRay(ray);
    if (docHit && docHit.doc.clickAt(docHit.uv)) return true;
    if (adjBarMesh.visible) return false; /* 调整中：点模型外的空白仍留给消息墙，但不再选新模型 */
    const w = worldPick(ray);
    if (w) {
      if (adjust && adjust.fileId === w.fileId) return true; /* 已选中：拖拽由 beginDrag 接管 */
      enterAdjust(w.fileId);
      return true;
    }
    return false;
  }

  /* 按下 → 可能成为拖拽（模型移动 / 面板滚动 / 文档滚行条）；返回拖拽对象或 null */
  function beginDrag(ray) {
    if (disposed) return null;
    /* 插件可接管按下/拖动；返回非 false 的拖拽状态即进入插件输入路由。 */
    {
      const w0 = worldPick(ray);
      if (w0) {
        const rec0 = worldRecs.get(w0.fileId);
        if (rec0 && rec0.prop) {
          const propState = rec0.prop.pointerDown(w0);
          /* hit0：按下时的命中，抬起时若拿不到新射线就沿用它，别把「在哪抬起」丢掉 */
          if (propState !== false && propState != null) return { kind: "xrfile-prop", fileId: w0.fileId, propState, hit0: w0 };
        }
      }
    }
    /* 文档卷轴的滚行条优先于摆放调整：按在拇指/轨道上 = 滚动，不是移动物体 */
    const docHit = docAtRay(ray);
    if (docHit) {
      const grab = docHit.doc.pickScrollbar(docHit.uv);
      if (grab) return { kind: "xrfile-doc", fileId: docHit.rec.file.id, grab: grab.grab };
    }
    if (adjust) {
      const w = worldPick(ray);
      if (w && w.fileId === adjust.fileId && w.part !== "controls") {
        const rec = worldRecs.get(adjust.fileId);
        const drag = {
          kind: "xrfile-model", fileId: adjust.fileId, submode: adjust.submode,
          pos0: rec.holder.position.clone(), rot0: rec.holder.rotation.y,
        };
        if (drag.submode === "move" && shiftDown) {
          /* Shift+拖 = 升降：过模型、面向相机的竖直平面，只取 y 变化 */
          const c = rec.holder.position;
          const n = new THREE.Vector3().subVectors(camera.getWorldPosition(new THREE.Vector3()), c).setY(0);
          if (n.lengthSq() < 1e-6) n.set(0, 0, 1); else n.normalize();
          drag.plane = new THREE.Plane().setFromNormalAndCoplanarPoint(n, c.clone());
          const p = new THREE.Vector3();
          if (ray.ray.intersectPlane(drag.plane, p)) drag.ly0 = p.y;
          drag.lift = true;
        } else if (drag.submode === "move") {
          /* 水平面过模型当前高度（不是 y=0）：抬高后抓点仍贴着指针 */
          const gp = new THREE.Vector3();
          drag.plane = new THREE.Plane(new THREE.Vector3(0, 1, 0), -rec.holder.position.y);
          if (ray.ray.intersectPlane(drag.plane, gp)) { drag.gx0 = gp.x; drag.gz0 = gp.z; }
        } else if (drag.submode === "rotate") {
          /* 绕物体中心的方位角：用「过物体高度的水平面」求交。此前用过面向相机的
             竖直平面——交点被锁在该平面内的一条直线上，角度只能停在 0/±90°，
             手感就是「只能 90° 一跳」。 */
          const c = rec.holder.position;
          drag.planeH = new THREE.Plane(new THREE.Vector3(0, 1, 0), -c.y);
          const p = new THREE.Vector3();
          if (ray.ray.intersectPlane(drag.planeH, p)) {
            drag.a0 = Math.atan2(p.x - c.x, p.z - c.z);
          }
        } else if (drag.submode === "scale") {
          const c = rec.holder.position;
          const n = new THREE.Vector3(0, 0, -1).applyQuaternion(camera.getWorldQuaternion(new THREE.Quaternion()));
          drag.plane = new THREE.Plane().setFromNormalAndCoplanarPoint(n, c.clone());
          const p = new THREE.Vector3();
          drag.scY0 = ray.ray.intersectPlane(drag.plane, p) ? p.y : c.y;
          drag.sc0 = rec.holder.scale.x;   /* 起始缩放：每帧都乘 holder 会指数失控 */
        }
        return drag;
      }
      return null;
    }
    const hit = uiHit(ray);
    if (hit) {
      const spot = hotspots.find((h) =>
        hit.px >= h.x && hit.px <= h.x + h.w && hit.py >= h.y && hit.py <= h.y + h.h);
      /* 具体按钮必须在 selectstart 时立即执行。若把它当成整行拖拽，
         某些 WebXR 浏览器/手柄只可靠地派发 selectstart，用户就会看到
         「隐藏/显示」和「关闭/返回」都没有反应；只有内容区/整行才进入
         滚动拖拽，抬起时再补一次点击。 */
      if (spot && spot.act !== "scroll" && !(view === "list" && spot.act === "row")) return null;
      if (spot) {
        return {
          kind: "xrfile-panel", py: hit.py,
          listScroll0: listScroll,
          pvScroll0: pv ? pv.scroll || 0 : 0,
          pvLine0: pv ? pv.scrollLine || 0 : 0,
        };
      }
    }
    return null;
  }

  function dragMove(drag, ray) {
    if (disposed || !drag) return;
    if (drag.kind === "xrfile-panel") {
      const hit = uiHit(ray);
      if (!hit) return;
      const dy = hit.py - drag.py;
      drag.moved = Math.max(drag.moved || 0, Math.abs(dy));
      if (view === "list") {
        const maxScroll = Math.max(0, filesCache.length * ROW_H - (cssH() - LIST_HEAD - LIST_PAD * 2));
        listScroll = Math.min(Math.max(0, drag.listScroll0 - dy), maxScroll);
        drawPanel();
      } else if (pv && pv.type === "img") {
        const r = contentRect();
        const dw = Math.min(cssW() - 32, pv.wCss);
        const scale = dw / pv.wCss;
        const maxDest = Math.max(0, pv.fullH * scale - r.h);
        pv.scroll = Math.min(Math.max(0, drag.pvScroll0 - dy), maxDest);
        drawPanel();
      } else if (pv && pv.type === "lines") {
        const r = contentRect();
        const maxLines = Math.floor((r.h - 8) / 22);
        pv.scrollLine = Math.min(Math.max(0, Math.round(drag.pvLine0 - dy / 22)), Math.max(0, pv.lines.length - maxLines));
        drawPanel();
      }
      return;
    }
    if (drag.kind === "xrfile-prop") {
      const rec = worldRecs.get(drag.fileId);
      if (rec && rec.prop) {
        const hit = worldPick(ray);
        drag.lastHit = hit; /* 抬起时没有射线就沿用它，保证指针坐标连续 */
        rec.prop.pointerMove(hit && hit.fileId === drag.fileId ? hit : null, drag.propState);
      }
      return;
    }
    if (drag.kind === "xrfile-doc") {
      const rec = worldRecs.get(drag.fileId);
      if (rec && rec.doc) {
        drag.moved = Math.max(drag.moved || 0, 1);
        rec.doc.dragRay(ray, drag.grab);
      }
      return;
    }
    if (drag.kind !== "xrfile-model") return;
    const rec = worldRecs.get(drag.fileId);
    if (!rec) return;
    if (drag.submode === "move" && drag.lift) {
      const p = new THREE.Vector3();
      if (drag.ly0 != null && drag.plane && ray.ray.intersectPlane(drag.plane, p)) {
        rec.holder.position.y = clampLiftY(rec, drag.pos0.y + (p.y - drag.ly0));
        scheduleSave(drag.fileId);
      }
    } else if (drag.submode === "move") {
      const p = new THREE.Vector3();
      if (drag.plane && ray.ray.intersectPlane(drag.plane, p)) {
        if (drag.gx0 != null) {
          rec.holder.position.x = drag.pos0.x + (p.x - drag.gx0);
          rec.holder.position.z = drag.pos0.z + (p.z - drag.gz0);
        }
        scheduleSave(drag.fileId);
      }
    } else if (drag.submode === "rotate") {
      const p = new THREE.Vector3();
      if (drag.planeH && drag.a0 != null && ray.ray.intersectPlane(drag.planeH, p)) {
        const c = rec.holder.position;
        const dx = p.x - c.x, dz = p.z - c.z;
        const r = Math.hypot(dx, dz);
        /* 交点太近（角度不稳）或太远（射线近乎平行于水平面）时跳过该帧 */
        if (r > 0.1 && r < 40) {
          let da = Math.atan2(dx, dz) - drag.a0;
          while (da > Math.PI) da -= Math.PI * 2;
          while (da < -Math.PI) da += Math.PI * 2;
          rec.holder.rotation.y = snapRot(drag.rot0 + da); /* 5° 步进 */
          scheduleSave(drag.fileId);
        }
      }
    } else if (drag.submode === "scale") {
      const p = new THREE.Vector3();
      if (drag.plane && ray.ray.intersectPlane(drag.plane, p)) {
        const s = THREE.MathUtils.clamp(drag.sc0 * Math.exp((p.y - drag.scY0) * 1.6), 0.05, MAX_WORLD_SCALE);
        rec.holder.scale.setScalar(s);
        scheduleSave(drag.fileId);
      }
    }
  }
  function dragEnd(drag, ray) {
    if (!drag) return;
    if (drag.kind === "xrfile-prop") {
      const rec = worldRecs.get(drag.fileId);
      if (rec && rec.prop) {
        const state = drag.propState;
        /* 抬起必须带上「在哪抬起」：以前一律传 null，插件的 pointerUp 只能退回屏幕中心，
           于是远端看到的是「在按钮上按下、在屏幕正中松开」——按钮点不动、拖窗口松手回弹都是它。
           优先用抬起那一刻的射线，没有射线（取消/会话结束/单测）就用拖动中最后一次命中、再退到按下点。 */
        const released = ray ? worldPick(ray) : null;
        const hit = (released && released.fileId === drag.fileId ? released : null)
          || (drag.lastHit && drag.lastHit.fileId === drag.fileId ? drag.lastHit : null)
          || (drag.hit0 && drag.hit0.fileId === drag.fileId ? drag.hit0 : null);
        rec.prop.pointerUp(hit, state);
        /* 插件接管了按下/抬起（例如看板抓卡片），但判成「没拖动 = 单击」时，
           它没法自己进摆放调整；用 requestSelect 把这次点击还给宿主的选中流程，
           否则「点卡片选中整块看板」会失效。 */
        if (state && state.requestSelect) enterAdjust(drag.fileId);
      }
      return;
    }
    if (drag.kind === "xrfile-model") flushSave(drag.fileId);
  }

  /* 手柄摇杆（调整中）：左手柄平移、右手柄旋转/缩放；返回 true 表示已消费 */
  function xrJoystick(hand, ax, ay, dt) {
    if (disposed || !adjust) return false;
    const rec = worldRecs.get(adjust.fileId);
    if (!rec) return false;
    const dead = (v) => (Math.abs(v) > 0.15 ? v : 0);
    if (hand === "left") {
      const lax = dead(ax), lay = dead(ay);
      if (adjust.submode === "move" && (lax || lay)) {
        const fwd = new THREE.Vector3();
        camera.getWorldDirection(fwd);
        fwd.y = 0;
        if (fwd.lengthSq() < 1e-6) fwd.set(0, 0, -1); else fwd.normalize();
        const right = new THREE.Vector3().crossVectors(fwd, camera.up).normalize();
        rec.holder.position.addScaledVector(fwd, -lay * dt * 0.6).addScaledVector(right, lax * dt * 0.6);
        scheduleSave(adjust.fileId);
      }
      return true;
    }
    const rax = dead(ax), rayY = dead(ay);
    if (adjust.submode === "move") {
      /* 移动模式下右摇杆上下 = 升降（推上 = 升高）；左右留给 45° 转身 */
      if (rayY) {
        rec.holder.position.y = clampLiftY(rec, rec.holder.position.y - rayY * dt * 0.6);
        scheduleSave(adjust.fileId);
      }
      return !!rayY;
    }
    if (adjust.submode === "rotate" && rax) {
      if (adjust.rotRaw == null) adjust.rotRaw = rec.holder.rotation.y;
      adjust.rotRaw -= rax * dt * 0.9;
      rec.holder.rotation.y = snapRot(adjust.rotRaw); /* 5° 步进（连续累计值再吸附） */
      scheduleSave(adjust.fileId);
    } else if (adjust.submode === "scale" && rayY) {
      const s = THREE.MathUtils.clamp(rec.holder.scale.x * (1 - rayY * dt * 0.7), 0.05, MAX_WORLD_SCALE);
      rec.holder.scale.setScalar(s);
      scheduleSave(adjust.fileId);
    }
    return true;
  }

  function scrollPanelContentBy(dy) {
    if (!open) return false;
    if (view === "list") {
      const maxScroll = Math.max(0, filesCache.length * ROW_H - (cssH() - LIST_HEAD - LIST_PAD * 2));
      const before = listScroll;
      listScroll = Math.min(Math.max(0, listScroll + dy), maxScroll);
      if (listScroll !== before) { drawPanel(); return true; }
      return false;
    }
    if (pv && pv.type === "img") {
      const r = contentRect();
      const dw = Math.min(cssW() - 32, pv.wCss);
      const scale = dw / pv.wCss;
      const maxDest = Math.max(0, pv.fullH * scale - r.h);
      const before = pv.scroll || 0;
      pv.scroll = Math.min(Math.max(0, before + dy), maxDest);
      if (pv.scroll !== before) { drawPanel(); return true; }
      return false;
    }
    if (pv && pv.type === "lines") {
      const r = contentRect();
      const maxLines = Math.floor((r.h - 8) / 22);
      const before = pv.scrollLine || 0;
      pv.scrollLine = Math.min(Math.max(0, before + Math.round(dy / 22)), Math.max(0, pv.lines.length - maxLines));
      if (pv.scrollLine !== before) { drawPanel(); return true; }
      return false;
    }
    return false;
  }

  function hoverPanel(ray) {
    if (!open) return false;
    return !!uiHit(ray);
  }

  /* 滚轮指着世界里的文档卷轴 = 滚动正文（优先于摄像机推进/升降）；返回 true 表示已消费 */
  function scrollWorldBy(ray, deltaY) {
    if (disposed) return false;
    /* 插件优先消费世界滚轮（例如远程桌面），否则走核心文档卷轴。 */
    {
      const w = worldPick(ray);
      if (w) {
        const rec = worldRecs.get(w.fileId);
        if (rec && rec.prop && rec.prop.wheel(w, deltaY)) return true;
      }
    }
    const docHit = docAtRay(ray);
    if (!docHit) return false;
    return docHit.doc.scrollBy(deltaY * 0.55);
  }

  /* 通用插件键盘/悬停路由：只有声明键盘焦点的实例接收按键。 */
  function propKey(ev, down) {
    if (disposed) return false;
    for (const rec of worldRecs.values()) {
      if (rec.prop && rec.prop.isFocused()) return rec.prop.key(ev, down);
    }
    return false;
  }
  function propHover(ray) {
    if (disposed) return false;
    const w = worldPick(ray);
    if (!w) return false;
    const rec = worldRecs.get(w.fileId);
    return !!(rec && rec.prop && rec.prop.hover(w));
  }
  function escStack() {
    if (edit) { endEdit(); return true; }
    for (const rec of worldRecs.values()) {
      /* 插件键盘焦点先于 3D 全局 Esc；插件可自行清理按键/接管状态。 */
      if (rec.prop && rec.prop.isFocused()) {
        if (rec.prop.escape) { if (rec.prop.escape()) return true; }
        else if (rec.prop.key({ code: "Escape" }, true)) return true;
      }
    }
    if (adjust) { exitAdjust(); return true; }
    if (menu) { closeMenu(); return true; }
    if (open) { closePanel(); return true; }
    return false;
  }

  /* ---------- 轮询（常驻：世界摆放同步 + 面板内容刷新） ---------- */

  let polling = false;
  async function pollOnce() {
    if (disposed || polling || !roomName()) return;
    polling = true;
    try {
      const data = await api(base());
      if (disposed || data.revision < revision) return; /* GET 发出后本机可能已完成了更新 */
      const changed = data.revision !== listRevision;
      revision = data.revision;
      listRevision = data.revision;
      filesCache = data.files || [];
      if (changed) {
        syncWorld();
        if (view === "preview" && curFile && !filesCache.some((f) => f.id === curFile.id)) backToList();
        else if (view === "preview" && isPlaceable(curFile)) {
          curFile = filesCache.find((f) => f.id === curFile.id); /* 下一次开关必须读最新 visible */
        }
      }
      if (open && (changed || view === "list")) drawPanel();
    } catch (err) { /* 静默重试；房间归档等由 2D 端主导退出 */ }
    finally { polling = false; }
  }
  pollTimer = setInterval(pollOnce, POLL_MS);
  pollOnce();

  function tick(dt) { /* 动画钩子：摆入模型的自转推进（v2.28.2）+ GLB 内置动画推进 */
    if (!dt) return;
    for (const rec of worldRecs.values()) {
      if (rec.spinY && rec.state === "ready" && !(adjust && adjust.fileId === rec.file.id)) {
        rec.holder.rotation.y += (rec.spinY * Math.PI) / 180 * dt;
      }
      if (rec.mixer && rec.state === "ready" && !rec.animPaused) rec.mixer.update(dt);
      if (rec.media && rec.state === "ready") rec.media.tick(dt);
      if (rec.prop && rec.state === "ready") rec.prop.tick(dt);
    }
    if (adjust) placeAdjustBar(); /* 调整条跟手（拖走/拖高/缩放时都得跟着） */
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    if (pollTimer) clearInterval(pollTimer);
    window.removeEventListener("keydown", onShiftKey);
    window.removeEventListener("keyup", onShiftKey);
    window.removeEventListener("blur", onShiftBlur);
    for (const tm of Array.from(saveTimers.values())) clearTimeout(tm);
    saveTimers.clear();
    for (const id of Array.from(worldRecs.keys())) removeWorld(id);
    closePreviewContent();
    endEdit();
    adjBarMesh.material.map.dispose();
    adjBarMesh.material.dispose();
    mat.dispose();
    tex.dispose();
    videoMesh.material.dispose();
  }

  /* 面板 CSS 坐标 → 射线（验证用；_dbg.rayAt / _dbg.click 共用）。PlaneGeometry(1,1)
     的几何本地坐标就是 -0.5..0.5（缩放在 object 矩阵上），本地点直接用 CSS 比例 */
  function dbgRayAt(px, py) {
    const local = new THREE.Vector3(px / cssW() - 0.5, 0.5 - py / cssH(), 0.01);
    const target = uiMesh.localToWorld(local);
    const origin = camera.getWorldPosition(new THREE.Vector3());
    return new THREE.Raycaster(origin, target.sub(origin).normalize());
  }

  return {
    group, openPanel, closePanel, isOpen,
    handlePick, beginDrag, dragMove, dragEnd, xrJoystick,
    scrollPanelContentBy, hoverPanel, scrollWorldBy, adjusting, exitAdjust, escStack, liftByWheel,
    propKey, propHover,
    tick, dispose,
    /* __xrDebug 验证面：构造射线 / 读内部状态（不进正式交互路径） */
    _dbg: {
      state: () => ({
        view, open,
        curFileId: curFile && curFile.id,
        pvType: pv && pv.type, pvState: pv && pv.state,
        listScroll, hotspots: hotspots.map((h) => ({ ...h })),
        world: worldRecs.size,
        adjust: adjust ? adjust.submode : null,
        panelW: cssW(), panelH: cssH(),
      }),
      /* 通用插件验证面；desks 保留为旧 E2E 的兼容投影，不再参与正式交互。 */
      props: () => [...worldRecs.values()].filter((r) => r.prop).map((r) => ({
        id: r.file.id, kind: r.file.kind, debug: r.prop.debug ? r.prop.debug() : null,
      })),
      desks: () => [...worldRecs.values()].filter((r) => r.prop && r.file.kind === "desk").map((r) => ({
        id: r.file.id, ...(r.prop.debug ? r.prop.debug() : {}),
      })),
      openById: (id) => {
        const f = filesCache.find((x) => String(x.id) === String(id));
        if (f) openPreview(f);
        return !!f;
      },
      rayAt: (px, py) => dbgRayAt(px, py),
      click: (px, py) => handlePick(dbgRayAt(px, py)),
      /* 文档卷轴验证面：读滚动状态 / 从文档 CSS 坐标构造射线（走真实拾取与拖拽路径） */
      docState: (id) => {
        const r = worldRecs.get(Number(id) || id);
        return r && r.doc ? r.doc.state() : null;
      },
      docRay: (id, px, py) => {
        const r = worldRecs.get(Number(id) || id);
        if (!r || !r.doc) return null;
        const s = r.doc.state();
        const size = r.box.getSize(new THREE.Vector3());
        const local = new THREE.Vector3(
          (px / s.w - 0.5) * size.x,
          (0.5 - py / s.h) * size.y,
          0.02
        );
        const target = r.doc.object.localToWorld(local);
        const origin = camera.getWorldPosition(new THREE.Vector3());
        return new THREE.Raycaster(origin, target.sub(origin).normalize());
      },
      /* 撤销 / 动作菜单 / 闪讯（本轮新增功能的验证面） */
      undoState: () => ({
        n: undoStack.length,
        top: undoStack.length
          ? { name: undoStack[undoStack.length - 1].name, label: undoStack[undoStack.length - 1].label }
          : null,
        basis: adjBasis ? adjBasis.fileId : null,
      }),
      undo: () => undoLast(),
      menuItems: () => (menu ? menu.items.map((i) => ({ act: i.act, label: i.label, dim: !!i.dim })) : null),
      menuRects: () => menuHotspots.map((h) => ({ ...h })),
      /* GLB 内置动画验证面：clips 段数 / 当前段 / 是否暂停 / mixer 时钟 */
      anim: (id) => {
        const f = curFile && curFile.id === id ? curFile : filesCache.find((x) => x.id === id);
        const rec = f && worldRecs.get(f.id);
        if (!rec || !rec.mixer) return null;
        return { clips: rec.clips.length, index: rec.animIndex, paused: !!rec.animPaused, time: rec.mixer.time };
      },
      flash: () => (performance.now() < flashUntil ? flashMsg : ""),
      /* 画布像素断言：某横带里「较亮的已绘制像素」数量（验证闪讯/文字真的画上去了） */
      barPixels: (y0, y1) => {
        const c = adjBarMesh.userData.c;
        const ctx = c.getContext("2d");
        const a = Math.max(0, Math.round(y0)), b = Math.min(c.height, Math.round(y1));
        if (b <= a) return 0;
        const d = ctx.getImageData(0, a, c.width, b - a).data;
        let bright = 0;
        for (let i = 0; i < d.length; i += 4) {
          if (d[i + 3] > 40 && d[i] + d[i + 1] + d[i + 2] > 240) bright++;
        }
        return bright;
      },
      files: () => filesCache.map((f) => ({
        id: f.id, name: f.name, kind: f.kind,
        visible: !!(f.world && f.world.visible),
        hasPose: !!(f.world && f.world.pose),
        pose: (f.world && f.world.pose) || null,
      })),
      placeById: (id) => { const f = filesCache.find((x) => String(x.id) === String(id)); if (f) placeFile(f); return !!f; },
      unplaceById: (id) => { const f = filesCache.find((x) => String(x.id) === String(id)); if (f) unplaceFile(f); return !!f; },
      nudge: (dx, dy, dz) => {
        const rec = adjust && worldRecs.get(adjust.fileId);
        if (!rec) return null;
        rec.holder.position.x += dx || 0;
        rec.holder.position.y += dy || 0;
        rec.holder.position.z += dz || 0;
        return rec.holder.position.toArray().map((v) => +v.toFixed(3));
      },
      rayTo: (x, y, z) => {
        const origin = camera.getWorldPosition(new THREE.Vector3());
        const target = new THREE.Vector3(x, y, z);
        return new THREE.Raycaster(origin, target.sub(origin).normalize());
      },
      worldPos: (id) => {
        const r = worldRecs.get(Number(id) || id);
        return r ? r.holder.getWorldPosition(new THREE.Vector3()).toArray().map((v) => +v.toFixed(3)) : null;
      },
      rotOf: (id) => {
        const r = worldRecs.get(Number(id) || id);
        return r ? { rad: +r.holder.rotation.y.toFixed(4), deg: +(r.holder.rotation.y * 180 / Math.PI).toFixed(2) } : null;
      },
      setSubmode: (m) => {
        if (!adjust) return null;
        adjust.submode = m;
        const r = worldRecs.get(adjust.fileId);
        adjust.rotRaw = m === "rotate" && r ? r.holder.rotation.y : null;
        drawAdjustBar();
        return adjust.submode;
      },
      canvasInfo: () => ({ w: canvas.width, h: canvas.height, head: canvas.toDataURL("image/png").slice(0, 64) }),
      forceDraw: () => drawPanel(),
      canEdit: () => canEdit(),
      tryAdjust: (id) => { enterAdjust(Number(id) || id); return adjust ? adjust.submode : null; },
    },
  };
}
