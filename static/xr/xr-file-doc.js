/* 文档卷轴（共同文件里的 markdown / text）：世界内摆放的一块「可滚动的纸」。
   内容仍走 2D 渲染管线（renderFileDoc → rasterizeDom，与消息面板同一套克隆/内联/
   foreignObject 栅格化），3D 端只负责裁视口、画滚行条，不做第二套内容解析。
   交互：右侧滚行条可拖动（鼠标 / 手柄射线），滚轮在物体上滚动；物体本身仍由
   xr-files 的摆放层管理（点击选中 → 移动 / 旋转 / 缩放 / 收起）。 */

import * as THREE from "three";

/* CSS px（纹理 ×2 设备像素）；内容区宽度与 2D 栅格化宽度一致 → 1:1 不出缩放糊字 */
const DOC_W = 640, DOC_PAD = 12, DOC_SB_W = 22, DOC_HEAD = 56, DOC_VIEW_H = 760, DOC_BOT = 12;
const DOC_CONTENT_W = DOC_W - DOC_PAD * 2 - DOC_SB_W;
const DOC_H = DOC_HEAD + DOC_VIEW_H + DOC_BOT;
const TRACK_W = 8, TRACK_Y = DOC_HEAD + 8, TRACK_H = DOC_VIEW_H - 16;
const TRACK_X = DOC_W - DOC_PAD - DOC_SB_W + (DOC_SB_W - TRACK_W) / 2;
/* WebKit（iOS / Vision Pro）单张 2D Canvas 面积上限为 16,777,216 px（4096×4096）。
   宽度 594×2=1188 px 时，RASTER_MAX_H 取 6800（高 13600 px，面积 16.15M）留有安全余量。 */
const RASTER_MAX_H = 6800;
const TEXT_FONT = "13px ui-monospace, SFMono-Regular, Menlo, monospace";
const UI_FONT = "system-ui, 'PingFang SC', 'Noto Sans SC', sans-serif";
const WORLD_W = DOC_W / DOC_H;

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

/* 桥不可用或栅格化失败时的纯文本兜底：保证摆入的文档至少可读（不阻塞摆放） */
function plainRaster(text) {
  const pad = 14, lineH = 22;
  const mc = document.createElement("canvas").getContext("2d");
  mc.font = TEXT_FONT;
  const maxLines = Math.floor((RASTER_MAX_H - pad * 2) / lineH);
  const lines = [];
  let clipped = false;
  let budget = 400000; /* 兜底只处理前 400k 字符，避免超大文件在摆入瞬间卡死 */
  for (const para of String(text).replace(/\t/g, "    ").split("\n")) {
    let cur = "";
    for (const ch of para) {
      if (--budget < 0) { clipped = true; break; }
      if (mc.measureText(cur + ch).width > DOC_CONTENT_W - pad * 2) { lines.push(cur); cur = ch; }
      else cur += ch;
    }
    lines.push(cur);
    if (clipped) { lines.push("…"); break; }
    if (lines.length >= maxLines) { lines.push("…"); clipped = true; break; }
  }
  const hCss = Math.min(RASTER_MAX_H, lines.length * lineH + pad * 2);
  const canvas = document.createElement("canvas");
  let dpr = 2;
  canvas.width = DOC_CONTENT_W * dpr;
  canvas.height = hCss * dpr;
  let g = canvas.getContext("2d");
  if (!g) {
    dpr = 1;
    canvas.width = DOC_CONTENT_W;
    canvas.height = hCss;
    g = canvas.getContext("2d");
  }
  if (g) {
    if (dpr > 1) g.scale(dpr, dpr);
    g.fillStyle = "#0b0f17";
    g.fillRect(0, 0, DOC_CONTENT_W, hCss);
    g.font = TEXT_FONT;
    g.fillStyle = "#dfe8f4";
    lines.forEach((ln, i) => g.fillText(ln, pad, pad + 16 + i * lineH));
  }
  return { img: canvas, srcW: DOC_CONTENT_W, srcH: hCss, pxPerCss: dpr, bg: "#0b0f17", truncated: clipped };
}

async function rasterizeContent(opts) {
  const text = await opts.fetchText(opts.file.contentUrl);
  if (opts.renderFileDoc && opts.rasterizeDom) {
    let el = null;
    try {
      el = await opts.renderFileDoc(text, opts.file.kind, DOC_CONTENT_W);
      const fullH = el.offsetHeight;
      const out = await opts.rasterizeDom(el);
      if (out && out.img) {
        return {
          img: out.img, srcW: out.wCss, srcH: out.hCss, pxPerCss: 1,
          bg: out.bg || "#0b0f17", truncated: fullH > out.hCss + 2,
        };
      }
    } catch (e) { /* 桥或栅格化失败 → 纯文本兜底 */ }
    finally { if (el) { try { el.remove(); } catch (e) {} } }
  }
  return plainRaster(text);
}

/* 返回 { object, box, pickScrollbar, clickAt, dragTo, scrollBy, state, dispose }
   uv 约定与 three 的 PlaneGeometry 一致：(0,0) 左下、(1,1) 右上。 */
export async function buildDocScrollbox(opts) {
  const t = opts.t || ((k) => k);
  const file = opts.file;
  const src = await rasterizeContent(opts);

  const canvas = document.createElement("canvas");
  canvas.width = DOC_W * 2;
  canvas.height = DOC_H * 2;
  const g = canvas.getContext("2d");
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 4;

  const mesh = new THREE.Mesh(
    new THREE.PlaneGeometry(WORLD_W, 1),
    new THREE.MeshBasicMaterial({ map: tex, toneMapped: false })
  );
  mesh.userData.docPart = "body";

  const doc = {
    img: src.img, srcW: src.srcW, srcH: src.srcH, pxPerCss: src.pxPerCss || 1,
    bg: src.bg, truncated: !!src.truncated,
    scroll: 0, maxScroll: 0, thumbY: TRACK_Y, thumbH: TRACK_H,
    viewSrc: DOC_VIEW_H,
  };

  function draw() {
    const scale = doc.srcW ? DOC_CONTENT_W / doc.srcW : 1;
    doc.viewSrc = DOC_VIEW_H / scale;
    doc.maxScroll = Math.max(0, doc.srcH - doc.viewSrc);
    doc.scroll = Math.min(Math.max(0, doc.scroll), doc.maxScroll);

    g.setTransform(2, 0, 0, 2, 0, 0);
    g.clearRect(0, 0, DOC_W, DOC_H);
    g.fillStyle = "#0e141f";
    roundRect(g, 0.5, 0.5, DOC_W - 1, DOC_H - 1, 14);
    g.fill();
    g.lineWidth = 2;
    g.strokeStyle = "rgba(120,160,220,0.5)";
    g.stroke();

    /* 标题栏 */
    g.font = `bold 16px ${UI_FONT}`;
    g.fillStyle = "#dfe8f4";
    g.fillText(file.kind === "markdown" ? "📝" : "📄", DOC_PAD, 28);
    let title = String(file.name || "");
    const titleMax = DOC_W - DOC_PAD * 2 - 32;
    while (title.length > 2 && g.measureText(title).width > titleMax) title = title.slice(0, -2);
    g.fillText(title, DOC_PAD + 28, 28);
    g.font = `11px ${UI_FONT}`;
    g.fillStyle = "#7c90aa";
    g.fillText(String(opts.meta || ""), DOC_PAD + 28, 45, DOC_W - DOC_PAD * 2 - 32);
    g.fillStyle = "rgba(120,160,220,0.18)";
    g.fillRect(DOC_PAD, DOC_HEAD - 1, DOC_W - DOC_PAD * 2, 1);

    /* 内容视口 */
    g.save();
    g.beginPath();
    g.rect(DOC_PAD, DOC_HEAD, DOC_CONTENT_W, DOC_VIEW_H);
    g.clip();
    g.fillStyle = doc.bg;
    g.fillRect(DOC_PAD, DOC_HEAD, DOC_CONTENT_W, DOC_VIEW_H);
    const sh = Math.min(doc.viewSrc, doc.srcH - doc.scroll);
    if (sh > 0) {
      g.drawImage(
        doc.img,
        0, doc.scroll * doc.pxPerCss, doc.srcW * doc.pxPerCss, sh * doc.pxPerCss,
        DOC_PAD, DOC_HEAD, DOC_CONTENT_W, sh * scale
      );
    }
    if (doc.truncated && doc.maxScroll > 0 && doc.scroll >= doc.maxScroll - 1) {
      const msg = t("xrDocTruncated");
      g.font = `12px ${UI_FONT}`;
      const tw = g.measureText(msg).width + 24;
      g.fillStyle = "rgba(9,13,20,0.82)";
      roundRect(g, DOC_PAD + (DOC_CONTENT_W - tw) / 2, DOC_HEAD + DOC_VIEW_H - 36, tw, 26, 13);
      g.fill();
      g.fillStyle = "#cdd9ea";
      g.textAlign = "center";
      g.fillText(msg, DOC_PAD + DOC_CONTENT_W / 2, DOC_HEAD + DOC_VIEW_H - 18);
      g.textAlign = "left";
    }
    g.restore();

    /* 滚行条 */
    g.fillStyle = "rgba(255,255,255,0.08)";
    roundRect(g, TRACK_X, TRACK_Y, TRACK_W, TRACK_H, TRACK_W / 2);
    g.fill();
    if (doc.maxScroll > 0) {
      const frac = Math.min(1, doc.viewSrc / Math.max(1, doc.srcH));
      doc.thumbH = Math.max(48, TRACK_H * frac);
      doc.thumbY = TRACK_Y + (TRACK_H - doc.thumbH) * (doc.scroll / doc.maxScroll);
      g.fillStyle = "rgba(150,185,235,0.85)";
      roundRect(g, TRACK_X, doc.thumbY, TRACK_W, doc.thumbH, TRACK_W / 2);
      g.fill();
    } else {
      doc.thumbY = TRACK_Y;
      doc.thumbH = TRACK_H;
    }
    tex.needsUpdate = true;
  }

  function uvPx(uv) {
    return { px: uv.x * DOC_W, py: (1 - uv.y) * DOC_H };
  }
  function inTrack(py, px) {
    return px >= DOC_W - DOC_PAD - DOC_SB_W && px <= DOC_W - DOC_PAD
      && py >= TRACK_Y - 8 && py <= TRACK_Y + TRACK_H + 8;
  }
  function scrollFromThumbTop(top) {
    if (!(doc.maxScroll > 0)) return 0;
    const k = Math.min(1, Math.max(0, (top - TRACK_Y) / Math.max(1, TRACK_H - doc.thumbH)));
    return k * doc.maxScroll;
  }
  function setScroll(y) {
    const v = Math.min(Math.max(0, y), doc.maxScroll);
    if (Math.abs(v - doc.scroll) < 0.5) return false;
    doc.scroll = v;
    draw();
    return true;
  }

  /* 按下滚行条：返回抓取偏移（CSS px）并先让拇指跟到按下点；不在滚行条上返回 null */
  function pickScrollbar(uv) {
    if (!(doc.maxScroll > 0)) return null;
    const { px, py } = uvPx(uv);
    if (!inTrack(py, px)) return null;
    const onThumb = py >= doc.thumbY && py <= doc.thumbY + doc.thumbH;
    const grab = onThumb ? py - doc.thumbY : doc.thumbH / 2;
    setScroll(scrollFromThumbTop(py - grab));
    return { grab };
  }
  /* 拖动滚行条（射线版）：用文档所在的无限平面求交，指针滑出面板也继续跟手 */
  const _plane = new THREE.Plane();
  const _normal = new THREE.Vector3();
  const _origin = new THREE.Vector3();
  const _hit = new THREE.Vector3();
  function dragRay(ray, grab) {
    if (!(doc.maxScroll > 0)) return false;
    mesh.updateWorldMatrix(true, false);
    _normal.set(0, 0, 1).transformDirection(mesh.matrixWorld);
    _origin.setFromMatrixPosition(mesh.matrixWorld);
    _plane.setFromNormalAndCoplanarPoint(_normal, _origin);
    if (!ray.ray.intersectPlane(_plane, _hit)) return false;
    mesh.worldToLocal(_hit);
    const py = (0.5 - _hit.y) * DOC_H;
    return setScroll(scrollFromThumbTop(Math.min(DOC_H, Math.max(0, py)) - grab));
  }
  /* 点击滚行条：跳转；点在内容区返回 false（交给摆放层选中） */
  function clickAt(uv) {
    if (!(doc.maxScroll > 0)) return false;
    const { px, py } = uvPx(uv);
    if (!inTrack(py, px)) return false;
    setScroll(scrollFromThumbTop(py - doc.thumbH / 2));
    return true;
  }
  function scrollBy(dyCss) {
    if (!(doc.maxScroll > 0)) return false;
    return setScroll(doc.scroll + dyCss);
  }
  function state() {
    return {
      w: DOC_W, h: DOC_H,
      scroll: +doc.scroll.toFixed(1), maxScroll: +doc.maxScroll.toFixed(1),
      thumbY: +doc.thumbY.toFixed(1), thumbH: +doc.thumbH.toFixed(1),
      srcH: doc.srcH, srcW: doc.srcW, viewSrc: +doc.viewSrc.toFixed(1),
      truncated: doc.truncated,
    };
  }
  function dispose() {
    tex.dispose();
    mesh.material.dispose();
    mesh.geometry.dispose();
    if (doc.img && typeof HTMLCanvasElement !== "undefined" && doc.img instanceof HTMLCanvasElement) {
      doc.img.width = 0;
      doc.img.height = 0;
    }
    doc.img = null;
    canvas.width = 0;
    canvas.height = 0;
  }

  draw();
  return {
    object: mesh,
    box: new THREE.Box3(
      new THREE.Vector3(-WORLD_W / 2, -0.5, -0.02),
      new THREE.Vector3(WORLD_W / 2, 0.5, 0.02)
    ),
    pickScrollbar, dragRay, clickAt, scrollBy, state, dispose,
  };
}
