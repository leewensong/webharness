/* 共同文件的非模型世界对象（需求 13/14）：图片盒子 + 媒体播放器。
   与 xr-files.js 的世界摆放层同一约定：返回的 object 以几何中心为原点，box 为本地包围盒
   （最长边 1），holder 的位姿/缩放由摆放层统一套用。

   播放器（参考 FPP）：
   - 投影：平面（实体屏幕）/ VR180 / VR360。180/360 用**同一个全球面**，片元按视线方向
     采样 equirect 贴图，180 只丢弃后半（|longitude| > π/2），不靠半球几何。
   - 球面只跟随观看者的**位置**（FPP 的 makeInsideSphereXRViewMatrix 只去平移、保留旋转），
     朝向在切到 180/360 的那一刻对齐观看者视线后**固定不动**——转头能看到不同角度。
   - 立体：2D / 左右 / 上下。three 的 XR 渲染列表按 ArrayCamera 构建，object.layers 不按眼
     过滤，所以不用图层；改为 `material.onBeforeRender` 里按当前绘制相机（子相机 layer 约定：
     右眼 mask 含 bit2=4）设 uEye，单网格每眼各画一次，片元里再裁左右/上下半屏。
   - 片源、投影、立体、播放进度都是本地状态，不写服务器。 */

import * as THREE from "three";

const TEX_MAX = 2048;
const FRAME_COLOR = 0x2a3447;

/* ---------- 图片盒子 ---------- */

function fitBitmap(bmp) {
  const k = Math.min(1, TEX_MAX / Math.max(bmp.width, bmp.height));
  const c = document.createElement("canvas");
  c.width = Math.max(1, Math.round(bmp.width * k));
  c.height = Math.max(1, Math.round(bmp.height * k));
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  return c;
}

/* 图片 → 薄盒（相框）：正反两面贴图、侧边中性色；长宽按原图比例、最长边 1 */
export async function buildPicture(blob) {
  const bmp = await createImageBitmap(blob);
  let canvas;
  try { canvas = fitBitmap(bmp); } finally { try { bmp.close(); } catch (e) {} }
  const aspect = canvas.width / canvas.height;
  const w = aspect >= 1 ? 1 : aspect;
  const h = aspect >= 1 ? 1 / aspect : 1;
  const d = 0.03;
  const front = new THREE.CanvasTexture(canvas);
  front.colorSpace = THREE.SRGBColorSpace;
  front.anisotropy = 4;
  const back = front.clone();
  back.wrapS = THREE.RepeatWrapping;
  back.repeat.x = -1;
  back.needsUpdate = true;
  const edge = new THREE.MeshStandardMaterial({ color: FRAME_COLOR, roughness: 0.7 });
  const mats = [
    edge, edge, edge, edge,
    new THREE.MeshBasicMaterial({ map: front, toneMapped: false }),
    new THREE.MeshBasicMaterial({ map: back, toneMapped: false }),
  ];
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mats);
  return { object: mesh, box: new THREE.Box3(new THREE.Vector3(-w / 2, -h / 2, -d / 2), new THREE.Vector3(w / 2, h / 2, d / 2)) };
}

/* ---------- 媒体播放器 ---------- */

const FW = 1.0, FH = 0.76, FD = 0.04;          /* 外框 */
const SW = 0.94, SH = 0.46;                     /* 平面屏幕 16:9 */
const CW = 0.94, CH = 0.20;                     /* 控制条（两行：按钮 + 进度） */
const SCREEN_Y = FH / 2 - 0.02 - SH / 2;
const CTRL_Y = -FH / 2 + 0.02 + CH / 2;
const DOME_R = 2.4;                             /* 球面半径（本地单位；scale≈1 时约 2.4m） */
const CTRL_PX_W = 1024, CTRL_PX_H = Math.round(CTRL_PX_W * CH / CW);
const BTN_ROW_H = 100, BTN_GAP = 6, BTN_W = 112, BTN_X0 = 12;
const BAR_X0 = 12, BAR_X1 = 900;

const PROJECTIONS = ["flat", "180", "360"];
const STEREOS = ["mono", "sbs", "ou"];
/* uStereo 统一编码：0 = 2D，1 = 上下(OU)，2 = 左右(SBS) */
const STEREO_CODE = { mono: 0, ou: 1, sbs: 2 };

function fmtTime(s) {
  if (!isFinite(s) || s < 0) return "--:--";
  s = Math.floor(s);
  const m = Math.floor(s / 60), r = s % 60;
  return m >= 60 ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}:${String(r).padStart(2, "0")}` : `${m}:${String(r).padStart(2, "0")}`;
}

function isHlsUrl(url) {
  return /mpegurl/i.test(url || "") || /\.m3u8(\?|#|$)/i.test(url || "");
}

let hlsLoad = null;
function loadHls() {
  if (window.Hls) return Promise.resolve(window.Hls);
  if (!hlsLoad) {
    hlsLoad = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "/static/vendor/hls/hls.light.min.js";
      s.onload = () => (window.Hls ? resolve(window.Hls) : reject(new Error("hls.js missing")));
      s.onerror = () => { hlsLoad = null; reject(new Error("hls.js load failed")); };
      document.head.appendChild(s);
    });
  }
  return hlsLoad;
}

/* 按眼裁切：uEye 由 onBeforeRender 按当前绘制相机设置（0=左，1=右）。
   上下(OU)：左眼 = 画面上半（flipY 下 v∈[0.5,1]）；左右(SBS)：左眼 = 画面左半。 */
const EYE_SPLIT_GLSL = /* glsl */`
  uniform float uStereo;
  uniform float uEye;
  vec2 applyEye(vec2 uv) {
    if (uStereo > 1.5) {
      uv.x = uv.x * 0.5 + (uEye > 0.5 ? 0.5 : 0.0);
    } else if (uStereo > 0.5) {
      uv.y = uv.y * 0.5 + (uEye > 0.5 ? 0.0 : 0.5);
    }
    return uv;
  }`;

const COLOR_OUT_GLSL = /* glsl */`
  #include <colorspace_fragment>`;

/* 平面屏幕材质：uv 来自 PlaneGeometry */
function flatVideoMaterial(texture, stereoCode) {
  return new THREE.ShaderMaterial({
    uniforms: {
      map: { value: texture },
      uStereo: { value: stereoCode },
      uEye: { value: 0 },
    },
    vertexShader: /* glsl */`
      varying vec2 vUv;
      void main() { vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`,
    fragmentShader: /* glsl */`
      uniform sampler2D map;
      varying vec2 vUv;
      ${EYE_SPLIT_GLSL}
      void main() {
        vec2 uv = applyEye(vUv);
        gl_FragColor = texture2D(map, uv);
        ${COLOR_OUT_GLSL}
      }`,
    toneMapped: false,
  });
}

/* 球面材质：按视线方向采样 equirect（180 丢弃后半）；与 FPP 的 sampleERP 一致。
   vDir 为球面本地方向（球心在原点、由 domeGroup 控制朝向与位置）。 */
function domeVideoMaterial(texture, stereoCode, projectionCode) {
  return new THREE.ShaderMaterial({
    uniforms: {
      map: { value: texture },
      uStereo: { value: stereoCode },
      uEye: { value: 0 },
      uProj180: { value: projectionCode === "180" ? 1 : 0 },
    },
    vertexShader: /* glsl */`
      varying vec3 vDir;
      void main() {
        vDir = normalize(position);
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
      }`,
    fragmentShader: /* glsl */`
      uniform sampler2D map;
      uniform float uProj180;
      varying vec3 vDir;
      ${EYE_SPLIT_GLSL}
      const float PI = 3.141592653589793;
      void main() {
        vec3 dir = normalize(vDir);
        float lon = atan(dir.x, dir.z);
        float lat = asin(clamp(dir.y, -1.0, 1.0));
        vec2 uv;
        if (uProj180 > 0.5) {
          if (abs(lon) > PI * 0.5) discard;
          uv = vec2(lon / PI + 0.5, 0.5 + lat / PI);
        } else {
          uv = vec2(lon / (PI * 2.0) + 0.5, 0.5 + lat / PI);
        }
        uv = applyEye(uv);
        gl_FragColor = texture2D(map, uv);
        ${COLOR_OUT_GLSL}
      }`,
    side: THREE.BackSide,
    depthWrite: false,
    toneMapped: false,
  });
}

/* three 的 WebXR：左眼子相机 mask 含 bit1(2)，右眼含 bit2(4)；桌面相机 mask=1。
   所以「含 4 = 右眼，否则左眼」；二维下按左眼裁切显示（与 FPP 桌面一致）。 */
function eyeFromCamera(camera) {
  return camera && camera.layers && (camera.layers.mask & 4) ? 1 : 0;
}
function bindEyeUniform(material) {
  material.onBeforeRender = (renderer, scene, camera) => {
    material.uniforms.uEye.value = eyeFromCamera(camera);
  };
}

/* opts: { file, fetchBlob(url), fetchText(url), token(), hud?, t?, flash?, camera?,
   storageKey? }。返回 { object, box, pickControls(uv), tick(dt), dispose(), _dbg }。
   媒体缺省静音、不自动播放；投影/立体/自定义片源按 storageKey 存 localStorage（本地，不共享）。 */
export async function createMediaPlayer(opts) {
  const file = opts.file;
  const t = opts.t || ((k) => k);
  const flash = opts.flash || (() => {});
  const audioOnly = file.kind === "audio";
  const video = document.createElement("video");
  video.playsInline = true;
  video.muted = true;
  video.preload = "auto";
  video.crossOrigin = "anonymous";

  const storageKey = opts.storageKey || ("wh.xrplayer." + (file.id || "x"));
  const mode = { proj: "flat", stereo: "mono", src: "" }; /* src="" = 文件自带片源 */
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
    if (PROJECTIONS.includes(saved.proj)) mode.proj = saved.proj;
    if (STEREOS.includes(saved.stereo)) mode.stereo = saved.stereo;
    if (typeof saved.src === "string") mode.src = saved.src;
  } catch (e) {}
  if (audioOnly) mode.proj = "flat"; /* 音频无投影意义 */
  function saveMode() {
    try { localStorage.setItem(storageKey, JSON.stringify(mode)); } catch (e) {}
  }

  let objUrl = null, hls = null;
  function cleanupSource() {
    if (hls) { try { hls.destroy(); } catch (e) {} hls = null; }
    try { video.pause(); } catch (e) {}
    try { video.removeAttribute("src"); video.load(); } catch (e) {}
    if (objUrl) { URL.revokeObjectURL(objUrl); objUrl = null; }
  }

  /* 片源 = 文件内容（默认）或自定义 URL；HLS 优先原生，否则 hls.js */
  async function attachSource(src) {
    cleanupSource();
    const url = src || file.contentUrl;
    if (isHlsUrl(url)) {
      const absUrl = new URL(url, location.href).href;
      if (video.canPlayType("application/vnd.apple.mpegurl")) {
        /* 原生 HLS 带不了 Authorization：文件源鉴权取回播放列表；外链直接给地址 */
        if (url === file.contentUrl) {
          const text = await opts.fetchText(url);
          objUrl = URL.createObjectURL(new Blob([text], { type: "application/vnd.apple.mpegurl" }));
          video.src = objUrl;
        } else {
          video.src = absUrl;
        }
      } else {
        const Hls = await loadHls();
        if (!Hls.isSupported()) throw new Error("HLS not supported");
        hls = new Hls({
          xhrSetup: (xhr, reqUrl) => {
            const tk = opts.token && opts.token();
            if (tk && new URL(reqUrl, location.href).origin === location.origin && /\/api\//.test(reqUrl)) {
              xhr.setRequestHeader("Authorization", "Bearer " + tk);
            }
          },
        });
        hls.loadSource(absUrl);
        hls.attachMedia(video);
      }
    } else if (url === file.contentUrl || url.startsWith("/")) {
      const blob = await opts.fetchBlob(url);
      objUrl = URL.createObjectURL(blob);
      video.src = objUrl;
    } else {
      video.src = url;
    }
    drawControls();
  }

  const root = new THREE.Group();
  const frameMat = new THREE.MeshStandardMaterial({ color: FRAME_COLOR, roughness: 0.6, metalness: 0.1 });
  const frame = new THREE.Mesh(new THREE.BoxGeometry(FW, FH, FD), frameMat);
  root.add(frame);

  /* 纹理：视频 → VideoTexture（单一）；音频 → 封面卡 */
  let screenTex;
  if (audioOnly) {
    const c = document.createElement("canvas");
    c.width = 960; c.height = 540;
    const g = c.getContext("2d");
    const grad = g.createLinearGradient(0, 0, 960, 540);
    grad.addColorStop(0, "#1b2740"); grad.addColorStop(1, "#33264a");
    g.fillStyle = grad; g.fillRect(0, 0, 960, 540);
    g.textAlign = "center";
    g.font = "160px system-ui, sans-serif";
    g.fillText("🎵", 480, 280);
    g.fillStyle = "#e6edf7";
    g.font = "34px system-ui, sans-serif";
    let name = file.name || "";
    while (g.measureText(name).width > 880 && name.length > 2) name = name.slice(0, -2);
    g.fillText(name, 480, 420);
    screenTex = new THREE.CanvasTexture(c);
    screenTex.colorSpace = THREE.SRGBColorSpace;
  } else {
    screenTex = new THREE.VideoTexture(video);
    screenTex.colorSpace = THREE.SRGBColorSpace;
    screenTex.minFilter = THREE.LinearFilter;
    screenTex.magFilter = THREE.LinearFilter;
  }

  /* 平面屏幕（单网格；每眼各画一次，uEye 在 onBeforeRender 里换） */
  const screenMat = audioOnly
    ? new THREE.MeshBasicMaterial({ map: screenTex, toneMapped: false })
    : flatVideoMaterial(screenTex, STEREO_CODE[mode.stereo]);
  if (!audioOnly) bindEyeUniform(screenMat);
  const screen = new THREE.Mesh(new THREE.PlaneGeometry(SW, SH), screenMat);
  screen.position.set(0, SCREEN_Y, FD / 2 + 0.001);
  root.add(screen);

  /* 球面：单位球 + domeGroup 的缩放/位置/朝向；180/360 共用，投影差异在片元里 */
  const domeGroup = new THREE.Group();
  domeGroup.position.set(0, SCREEN_Y, 0);
  domeGroup.scale.setScalar(DOME_R);
  root.add(domeGroup);
  const domeMat = audioOnly
    ? new THREE.MeshBasicMaterial({ map: screenTex, side: THREE.BackSide, toneMapped: false, depthWrite: false })
    : domeVideoMaterial(screenTex, STEREO_CODE[mode.stereo], mode.proj);
  if (!audioOnly) bindEyeUniform(domeMat);
  const dome = new THREE.Mesh(new THREE.SphereGeometry(1, 64, 40), domeMat);
  dome.raycast = () => {}; /* 球面不参与拾取，避免点到球面就进入摆放调整 */
  domeGroup.add(dome);

  let domeYaw = 0;
  const _v = new THREE.Vector3(), _q = new THREE.Quaternion();

  /* 切到 180/360 的那一刻把画面中心（球本地 +Z）对齐当前视线；之后固定，不随头转 */
  function alignDomeToCamera() {
    if (!opts.camera) { domeYaw = 0; domeGroup.rotation.y = 0; return; }
    root.updateWorldMatrix(true, false);
    opts.camera.getWorldDirection(_v);
    _v.y = 0;
    if (_v.lengthSq() < 1e-6) _v.set(0, 0, -1); else _v.normalize();
    const camYaw = Math.atan2(_v.x, _v.z);
    _v.set(0, 0, 1).applyQuaternion(root.getWorldQuaternion(_q));
    _v.y = 0;
    const rootYaw = _v.lengthSq() < 1e-6 ? 0 : Math.atan2(_v.x, _v.z);
    domeYaw = camYaw - rootYaw;
    domeGroup.rotation.y = domeYaw;
  }

  function applyModes() {
    const code = STEREO_CODE[mode.stereo];
    if (screenMat.uniforms) screenMat.uniforms.uStereo.value = code;
    if (domeMat.uniforms) {
      domeMat.uniforms.uStereo.value = code;
      domeMat.uniforms.uProj180.value = mode.proj === "180" ? 1 : 0;
    }
    refreshVisibility();
  }

  function refreshVisibility() {
    const flat = mode.proj === "flat";
    screen.visible = flat;
    dome.visible = !flat && !audioOnly;
  }

  /* 球心跟随观看者位置（不跟朝向），离开播放器附近则回到原处（FPP 只去平移的做法） */
  function updateDomeFollow() {
    if (mode.proj === "flat" || !opts.camera) return;
    const camera = opts.camera;
    root.updateWorldMatrix(true, false);
    camera.getWorldPosition(_v);
    const rootPos = root.getWorldPosition(new THREE.Vector3());
    const holderScale = root.parent ? Math.abs(root.parent.scale.x) || 1 : 1;
    if (_v.distanceTo(rootPos) < DOME_R * holderScale * 1.6) {
      domeGroup.position.copy(root.worldToLocal(_v.clone()));
    } else {
      domeGroup.position.set(0, SCREEN_Y, 0);
    }
    domeGroup.rotation.y = domeYaw; /* 始终固定，只有切投影时更新 */
  }

  /* ---------- 控制条 ---------- */

  const cc = document.createElement("canvas");
  cc.width = CTRL_PX_W; cc.height = CTRL_PX_H;
  const cg = cc.getContext("2d");
  const ctrlTex = new THREE.CanvasTexture(cc);
  ctrlTex.colorSpace = THREE.SRGBColorSpace;
  const ctrlMat = new THREE.MeshBasicMaterial({ map: ctrlTex, toneMapped: false });
  const controls = new THREE.Mesh(new THREE.PlaneGeometry(CW, CH), ctrlMat);
  controls.position.set(0, CTRL_Y, FD / 2 + 0.001);
  controls.userData.mediaPart = "controls";
  root.add(controls);

  let failed = false;
  video.addEventListener("error", () => { failed = true; drawControls(); });
  video.addEventListener("loadedmetadata", () => drawControls());

  function btnList() {
    const icons = ["back", "play", "fwd", "mute", "loop"];
    const list = icons.map((a) => ({ act: a, label: {
      back: "⏪10", play: video.paused ? "▶" : "⏸", fwd: "10⏩",
      mute: video.muted ? "🔇" : "🔊", loop: "🔁",
    }[a], on: (a === "loop" && video.loop) || (a === "mute" && !video.muted) }));
    if (!audioOnly) {
      list.push({ act: "proj", label: { flat: t("xrPlayerProjFlat"), 180: t("xrPlayerProj180"), 360: t("xrPlayerProj360") }[mode.proj], on: mode.proj !== "flat" });
      list.push({ act: "stereo", label: { mono: t("xrPlayerStereoMono"), sbs: t("xrPlayerStereoSbs"), ou: t("xrPlayerStereoOu") }[mode.stereo], on: mode.stereo !== "mono" });
    }
    list.push({ act: "src", label: t("xrPlayerSrc"), on: !!mode.src });
    return list;
  }

  function drawControls() {
    const g = cg, H = CTRL_PX_H;
    g.clearRect(0, 0, CTRL_PX_W, H);
    g.fillStyle = "#121a28";
    g.fillRect(0, 0, CTRL_PX_W, H);
    btnList().forEach((b, i) => {
      const x = BTN_X0 + i * (BTN_W + BTN_GAP);
      g.fillStyle = b.on ? "rgba(91,140,255,0.8)" : "rgba(46,64,96,0.85)";
      g.beginPath();
      if (g.roundRect) g.roundRect(x, 8, BTN_W, BTN_ROW_H - 14, 14); else g.rect(x, 8, BTN_W, BTN_ROW_H - 14);
      g.fill();
      g.fillStyle = "#e6edf7";
      g.font = /^[\x00-\x7F]+$/.test(b.label) ? "30px system-ui, sans-serif" : "34px system-ui, sans-serif";
      g.textAlign = "center";
      g.textBaseline = "middle";
      g.fillText(b.label, x + BTN_W / 2, 8 + (BTN_ROW_H - 14) / 2 + 2);
    });
    const dur = video.duration, cur = video.currentTime;
    const frac = isFinite(dur) && dur > 0 ? Math.min(1, cur / dur) : 0;
    const by = BTN_ROW_H + (H - BTN_ROW_H) / 2;
    g.fillStyle = "rgba(255,255,255,0.18)";
    g.fillRect(BAR_X0, by - 6, BAR_X1 - BAR_X0, 12);
    g.fillStyle = "#5b8cff";
    g.fillRect(BAR_X0, by - 6, (BAR_X1 - BAR_X0) * frac, 12);
    g.beginPath();
    g.arc(BAR_X0 + (BAR_X1 - BAR_X0) * frac, by, 14, 0, Math.PI * 2);
    g.fill();
    g.fillStyle = failed ? "#e08a8a" : "#c6d2e3";
    g.font = "28px system-ui, sans-serif";
    g.textAlign = "right";
    g.fillText(failed ? "✕ error" : `${fmtTime(cur)} / ${fmtTime(dur)}`, CTRL_PX_W - 12, by + 1);
    g.textAlign = "left";
    g.textBaseline = "alphabetic";
    ctrlTex.needsUpdate = true;
  }

  function setProjection(p) {
    if (!PROJECTIONS.includes(p)) return;
    if (audioOnly) return;
    const wasFlat = mode.proj === "flat";
    mode.proj = p;
    if (p !== "flat") alignDomeToCamera();
    else if (!wasFlat) {
      /* 回到平面时球体隐藏，位姿复位 */
      domeGroup.position.set(0, SCREEN_Y, 0);
    }
    saveMode();
    applyModes();
  }

  function setStereo(s) {
    if (!STEREOS.includes(s) || audioOnly) return;
    mode.stereo = s;
    saveMode();
    applyModes();
  }

  function act(name) {
    try {
      if (name === "play") { if (video.paused) video.play().catch(() => {}); else video.pause(); }
      else if (name === "back") video.currentTime = Math.max(0, video.currentTime - 10);
      else if (name === "fwd") video.currentTime = Math.min(isFinite(video.duration) ? video.duration : video.currentTime + 10, video.currentTime + 10);
      else if (name === "mute") video.muted = !video.muted;
      else if (name === "loop") video.loop = !video.loop;
      else if (name === "proj") {
        if (audioOnly) return;
        setProjection(PROJECTIONS[(PROJECTIONS.indexOf(mode.proj) + 1) % PROJECTIONS.length]);
      }
      else if (name === "stereo") {
        if (audioOnly) return;
        setStereo(STEREOS[(STEREOS.indexOf(mode.stereo) + 1) % STEREOS.length]);
      }
      else if (name === "src") { openSourceEditor(); return; }
    } catch (e) {}
    drawControls();
  }

  /* 控制条 uv → 按钮 / 进度条；命中返回 true（已消费，不进入摆放调整） */
  function pickControls(uv) {
    const px = uv.x * CTRL_PX_W, py = (1 - uv.y) * CTRL_PX_H;
    const list = btnList();
    if (py <= BTN_ROW_H) {
      for (let i = 0; i < list.length; i++) {
        const x = BTN_X0 + i * (BTN_W + BTN_GAP);
        if (px >= x && px <= x + BTN_W) { act(list[i].act); return true; }
      }
      return true;
    }
    if (px >= BAR_X0 - 10 && px <= BAR_X1 + 10 && isFinite(video.duration) && video.duration > 0) {
      video.currentTime = THREE.MathUtils.clamp((px - BAR_X0) / (BAR_X1 - BAR_X0), 0, 1) * video.duration;
      drawControls();
    }
    return true; /* 控制条空白处也吃掉点击，避免误入调整 */
  }

  /* ---------- 更换片源（HUD DOM 输入，沉浸式走系统键盘） ---------- */

  let srcRowEl = null;
  function buildSrcRow() {
    if (!opts.hud) return null;
    const row = document.createElement("div");
    row.className = "xr-player-src hidden";
    row.innerHTML = `
      <div class="xr-ps-title"></div>
      <input type="url" inputmode="url" spellcheck="false" />
      <div class="xr-ps-btns">
        <button type="button" class="xr-btn" data-a="apply"></button>
        <button type="button" class="xr-btn" data-a="reset"></button>
        <button type="button" class="xr-btn" data-a="cancel"></button>
        <span class="xr-ps-hint"></span>
      </div>`;
    const style = document.createElement("style");
    style.textContent = `
      #xrRoot .xr-player-src { position: absolute; bottom: 58px; left: 50%; transform: translateX(-50%);
        width: min(620px, 78vw); display: flex; flex-direction: column; gap: 6px; z-index: 4; }
      #xrRoot .xr-player-src.hidden { display: none; }
      #xrRoot .xr-player-src .xr-ps-title { color: #dfe8f4; font-size: 13px; }
      #xrRoot .xr-player-src input { width: 100%; border: 1px solid #2c3d58; border-radius: 10px;
        background: rgba(16,22,34,0.92); color: #dfe8f4; font: 13px/1.5 "SF Mono", ui-monospace, monospace;
        padding: 8px 10px; outline: none; }
      #xrRoot .xr-player-src input:focus { border-color: #5b8cff; }
      #xrRoot .xr-player-src .xr-ps-btns { display: flex; gap: 8px; align-items: center; }
      #xrRoot .xr-player-src .xr-ps-hint { color: #8fa3bd; font-size: 12px; flex: 1; text-align: right; }`;
    row.prepend(style);
    row.querySelector(".xr-ps-title").textContent = t("xrPlayerSrcTitle");
    const input = row.querySelector("input");
    input.placeholder = t("xrPlayerSrcPlaceholder");
    input.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "Escape") { e.preventDefault(); closeSourceEditor(); }
      if (e.key === "Enter") { e.preventDefault(); applySourceEditor(); }
    });
    input.addEventListener("keyup", (e) => e.stopPropagation());
    row.querySelector('[data-a="apply"]').textContent = t("xrPlayerSrcApply");
    row.querySelector('[data-a="reset"]').textContent = t("xrPlayerSrcReset");
    row.querySelector('[data-a="cancel"]').textContent = t("xrPlayerSrcCancel");
    row.querySelector('[data-a="apply"]').addEventListener("click", () => applySourceEditor());
    row.querySelector('[data-a="reset"]').addEventListener("click", () => { input.value = ""; applySourceEditor(); });
    row.querySelector('[data-a="cancel"]').addEventListener("click", () => closeSourceEditor());
    opts.hud.appendChild(row);
    return row;
  }

  function openSourceEditor() {
    if (!srcRowEl) srcRowEl = buildSrcRow();
    if (!srcRowEl) { flash(t("xrPlayerSrcNeeds2d")); return; }
    srcRowEl.querySelector("input").value = mode.src || "";
    srcRowEl.classList.remove("hidden");
    try { srcRowEl.querySelector("input").focus(); } catch (e) {}
  }
  function closeSourceEditor() {
    if (srcRowEl) srcRowEl.classList.add("hidden");
  }
  async function applySourceEditor() {
    if (!srcRowEl) return;
    const hint = srcRowEl.querySelector(".xr-ps-hint");
    const raw = srcRowEl.querySelector("input").value.trim();
    if (raw && !/^https?:\/\//i.test(raw) && !raw.startsWith("/")) {
      hint.textContent = t("xrPlayerSrcInvalid");
      return;
    }
    hint.textContent = "";
    try {
      mode.src = raw;
      saveMode();
      await attachSource(mode.src);
      flash(raw ? t("xrPlayerSrcApplied") : t("xrPlayerSrcResetDone"));
      closeSourceEditor();
    } catch (err) {
      hint.textContent = (err && err.message) || t("xrFileLoadFail");
    }
    drawControls();
  }

  /* ---------- 生命周期 ---------- */

  let acc = 0;
  function tick(dt) {
    updateDomeFollow();
    if (video.paused) return;
    acc += dt;
    if (acc >= 0.25) { acc = 0; drawControls(); }
  }

  function pause() { try { video.pause(); } catch (e) {} drawControls(); }

  function dispose() {
    try { video.pause(); } catch (e) {}
    if (hls) { try { hls.destroy(); } catch (e) {} hls = null; }
    try { video.removeAttribute("src"); video.load(); } catch (e) {}
    if (objUrl) { URL.revokeObjectURL(objUrl); objUrl = null; }
    if (srcRowEl) { try { srcRowEl.remove(); } catch (e) {} srcRowEl = null; }
    screenTex.dispose();
    ctrlTex.dispose();
  }

  await attachSource(mode.src);
  if (mode.proj !== "flat") alignDomeToCamera();
  applyModes();

  return {
    object: root,
    box: new THREE.Box3(new THREE.Vector3(-FW / 2, -FH / 2, -FD / 2), new THREE.Vector3(FW / 2, FH / 2, FD / 2)),
    controls, pickControls, tick, pause, dispose,
    _dbg: {
      video, act, mode,
      screen, dome, domeGroup,
      setProjection, setStereo,
      setSource: async (src) => { mode.src = src || ""; saveMode(); await attachSource(mode.src); drawControls(); },
      setProbeTexture: (texture) => {
        if (screenMat.uniforms) screenMat.uniforms.map.value = texture;
        if (domeMat.uniforms) domeMat.uniforms.map.value = texture;
      },
      uniforms: () => ({
        screen: screenMat.uniforms ? { uStereo: screenMat.uniforms.uStereo.value, uEye: screenMat.uniforms.uEye.value } : null,
        dome: domeMat.uniforms ? { uStereo: domeMat.uniforms.uStereo.value, uEye: domeMat.uniforms.uEye.value, uProj180: domeMat.uniforms.uProj180.value } : null,
        yaw: domeYaw,
      }),
      refreshVisibility,
    },
  };
}
