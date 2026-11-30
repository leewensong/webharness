/* ==== vendored：CUA 实时桌面播放器（MSE 装管 / fMP4 追帧 / JPEG 回落 / 断线重连 / 键鼠消息）====
   来源（唯一真源，不要在这里改逻辑）：
     CUA 仓库 cua-core/webtester/assets/live-desktop.js
   同步命令（在 CUA 仓库根目录执行）：
     { printf '%s\n' "$(sed -n '1,8p' /Users/apple/Documents/Newproj/2026/Chatroom/static/xr/cua-live-desktop.js)"; cat cua-core/webtester/assets/live-desktop.js; } > /Users/apple/Documents/Newproj/2026/Chatroom/static/xr/cua-live-desktop.js
   行为测试在来源仓库：cua-core/webtester/assets/live-desktop.node-test.js
   =============================================================================== */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.CuaLiveDesktop = api;
  }
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';

  const FRAME_FMP4 = 0x01;
  const FRAME_JPEG = 0x02;

  function parseBinaryFrame(buffer) {
    const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer || 0);
    if (bytes.byteLength < 5) {
      throw new Error('Live desktop frame too short');
    }
    const kindByte = bytes[0];
    if (kindByte !== FRAME_FMP4 && kindByte !== FRAME_JPEG) {
      throw new Error('Unknown live desktop frame type: ' + kindByte);
    }
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const headerLen = view.getUint32(1, false);
    if (headerLen <= 0 || headerLen > 65536 || 5 + headerLen > bytes.byteLength) {
      throw new Error('Invalid live desktop header length: ' + headerLen);
    }
    const headerBytes = bytes.subarray(5, 5 + headerLen);
    const headerText = new TextDecoder('utf-8').decode(headerBytes);
    const header = JSON.parse(headerText);
    const payload = bytes.subarray(5 + headerLen);
    return {
      kind: kindByte === FRAME_FMP4 ? 'fmp4' : 'jpeg',
      header,
      payload,
    };
  }

  const clamp01 = (v) => Math.min(1, Math.max(0, Number(v) || 0));

  function normalizePointer(clientX, clientY, rect) {
    if (!rect || !Number.isFinite(rect.width) || !Number.isFinite(rect.height) || rect.width <= 0 || rect.height <= 0) {
      return { x: 0, y: 0 };
    }
    const rawX = (clientX - rect.left) / rect.width;
    const rawY = (clientY - rect.top) / rect.height;
    return {
      x: Math.max(0, Math.min(1, Number.isFinite(rawX) ? rawX : 0)),
      y: Math.max(0, Math.min(1, Number.isFinite(rawY) ? rawY : 0)),
    };
  }

  function buildWsUrl(baseHttpUrl, wsPath, params) {
    const base = new URL(baseHttpUrl || (typeof location !== 'undefined' ? location.href : 'http://127.0.0.1:7860/tester/'));
    const wsProto = base.protocol === 'https:' ? 'wss:' : 'ws:';
    const path = wsPath && wsPath.startsWith('/') ? wsPath : '/tester/live-desktop/ws';
    const url = new URL(wsProto + '//' + base.host + path);
    if (params && typeof params === 'object') {
      for (const [key, val] of Object.entries(params)) {
        if (val !== undefined && val !== null && String(val) !== '') {
          url.searchParams.set(key, String(val));
        }
      }
    }
    return url.toString();
  }

  function mediaSourceConstructor(scope) {
    const s = scope || (typeof window !== 'undefined' ? window : globalThis);
    return s.MediaSource || s.ManagedMediaSource || s.WebKitMediaSource || null;
  }

  function supportsHevcMse(scope) {
    const MS = mediaSourceConstructor(scope);
    if (!MS || typeof MS.isTypeSupported !== 'function') return false;
    return (
      MS.isTypeSupported('video/mp4; codecs="hvc1.1.6.L120.90"') ||
      MS.isTypeSupported('video/mp4; codecs="hvc1.1.6.L93.B0"') ||
      MS.isTypeSupported('video/mp4; codecs="hev1.1.6.L93.B0"')
    );
  }

  function preferredFormat(scope, requested) {
    const req = String(requested || 'auto').toLowerCase();
    if (req === 'jpeg' || req === 'hevc-fmp4' || req === 'avc-fmp4') return req;
    const MS = mediaSourceConstructor(scope);
    if (!MS) return 'jpeg';
    return 'auto';
  }

  function createController(options) {
    const opts = options || {};
    const doc = opts.document || (typeof document !== 'undefined' ? document : null);
    const win = opts.window || (typeof window !== 'undefined' ? window : globalThis);
    const videoEl = opts.videoEl;
    const canvasEl = opts.canvasEl;
    const stageEl = opts.stageEl;

    let ws = null;
    let connected = false;
    let liveActive = false;
    let livePausedForHuman = false;
    let controlEnabled = false;
    /* meta 给的能力位（不是运行时接管态）：
       capture_granted = 这张票能不能看；input_granted = 这张票能不能注入。
       只读档（授权页选「仅观察」）会给 input_granted:false，桌面三键据此置灰，
       别再拿 control_enabled 判 —— 它默认 false，接管被接受后才 true。 */
    let inputGranted = null;      /* null = 对端没报，按「未知」处理（保持可点） */
    let captureGranted = null;
    let sessionGen = 0;
    let serverConfig = null;
    let platform = '';
    let videoWidth = 0;
    let videoHeight = 0;
    let lastCodec = '';
    let activeFormat = '';
    let frameCount = 0;
    let fallbackRequested = false;

    // MSE state
    let mediaSource = null;
    let sourceBuffer = null;
    let objectURL = '';
    let appendQueue = [];
    let hasKeyframe = false;
    let mseCodec = '';
    let mseGen = 0;
    let mseWatchdog = null;
    let mseLastVideoTime = -1;
    let mseStallTicks = 0;
    let mseConsecutiveStalls = 0;
    // v2.40.4: MSE 两级自愈。一次 sourceBuffer.decode error 不再直接掉 jpeg，
    // 先重建解码器 + 请求关键帧继续走 avc；10 秒内累计 3 次才降级。
    let mseFailureTimes = [];
    let mseResetCount = 0;
    let mseResetTimer = null;
    let lastMseError = null;
    let lastPacketMeta = null;

    // Jitter buffer: the live stream is consumed at a fixed 200 ms cadence, but
    // on relayed paths (A2A tunnel, slow links) fragments arrive in bursts with
    // gaps of 400-800 ms. Chasing the live edge with a fixed 100 ms buffer makes
    // the decoder underrun on every burst, so the catch-up target follows the
    // observed arrival gap instead of a hard-coded constant.
    // Latency budget (wilson 11679: 800-1000 ms felt on a bursty path). The
    // buffer only has to cover the burst period; anything beyond that is
    // latency without robustness, so cap it and let a real underrun recover
    // through the existing hard-seek instead.
    // v2.40.3: 目标缓冲从「1.2 × 观测到的最大间隔」改成「1.2 × 滑窗 p90」。
    // 007/005 的实测：云端编码端 gap p50 100 ms / p90 101 ms / max 104 ms 非常稳，
    // 但经 A2A 隧道后 p50 99.6 ms、55/349 片 >150 ms、max 315 ms —— 尖峰是隧道排队，
    // 用 max 会把目标缓冲顶到 378 ms（315×1.2）。p90（≈152 ms → 183 ms）只让尖峰
    // 造成短暂追赶，稳态少 ~195 ms。
    const JITTER_WINDOW = 20;
    const JITTER_TARGET_MIN = 0.15;
    const JITTER_TARGET_MAX = 0.4;
    let lastFrameArrival = 0;
    let haveArrival = false;
    let gapSamples = [];
    let lastTargetAhead = JITTER_TARGET_MIN;

    function nextArrivalGap(now) {
      const t = typeof now === 'number' ? now : win.performance?.now?.();
      if (typeof t !== 'number') return;
      if (haveArrival) {
        const gap = (t - lastFrameArrival) / 1000;
        // Ignore sub-frame gaps and absurd ones (tab was hidden, long stall).
        if (gap >= 0.05 && gap <= 5) {
          gapSamples.push(gap);
          if (gapSamples.length > JITTER_WINDOW) gapSamples.shift();
        }
      }
      lastFrameArrival = t;
      haveArrival = true;
    }

    function percentile(sorted, p) {
      if (!sorted.length) return 0;
      const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil(sorted.length * p) - 1));
      return sorted[idx];
    }

    function targetAhead() {
      const sorted = gapSamples.slice().sort((a, b) => a - b);
      const p90 = percentile(sorted, 0.9);
      const t = Math.min(JITTER_TARGET_MAX, Math.max(JITTER_TARGET_MIN, p90 * 1.2));
      lastTargetAhead = t;
      return t;
    }

    // Input state
    let pointerRaf = 0;
    let pendingPointer = null;
    let jpegBusy = false;
    let latestJpeg = null;

    function emitState(patch) {
      if (typeof opts.onState === 'function') {
        opts.onState({
          connected,
          liveActive,
          pausedForHuman: livePausedForHuman,
          controlEnabled,
          inputGranted,
          captureGranted,
          platform,
          width: videoWidth,
          height: videoHeight,
          codec: lastCodec,
          format: activeFormat,
          frames: frameCount,
          error: lastMseError,
          ...(patch || {}),
        });
      }
    }

    function emitStatus(text, kind) {
      if (typeof opts.onStatus === 'function') {
        opts.onStatus(text, kind || '');
      }
    }

    function teardownMse() {
      mseGen++;
      if (mseWatchdog) {
        clearInterval(mseWatchdog);
        mseWatchdog = null;
      }
      appendQueue = [];
      hasKeyframe = false;
      mseCodec = '';
      mseLastVideoTime = -1;
      mseStallTicks = 0;
      lastFrameArrival = 0;
      haveArrival = false;
      gapSamples = [];
      lastTargetAhead = JITTER_TARGET_MIN;
      if (sourceBuffer) {
        try {
          if (mediaSource && mediaSource.readyState === 'open' && sourceBuffer.updating) {
            sourceBuffer.abort();
          }
        } catch {}
        sourceBuffer = null;
      }
      if (mediaSource) {
        try {
          if (mediaSource.readyState === 'open') mediaSource.endOfStream();
        } catch {}
        mediaSource = null;
      }
      if (videoEl) {
        videoEl.hidden = true;
        try { videoEl.removeAttribute('src'); } catch {}
        try { if ('srcObject' in videoEl) videoEl.srcObject = null; } catch {}
      }
      if (objectURL && typeof win.URL?.revokeObjectURL === 'function') {
        win.URL.revokeObjectURL(objectURL);
        objectURL = '';
      }
    }

    function teardownCanvas() {
      latestJpeg = null;
      jpegBusy = false;
      if (canvasEl) canvasEl.hidden = true;
    }

    function sendJson(obj) {
      if (!ws || ws.readyState !== 1) return false;
      try {
        ws.send(JSON.stringify(obj));
        return true;
      } catch {
        return false;
      }
    }

    function requestJpegFallback(reason) {
      if (fallbackRequested || !connected) return;
      fallbackRequested = true;
      if (mseResetTimer) {
        clearTimeout(mseResetTimer);
        mseResetTimer = null;
      }
      teardownMse();
      emitStatus(reason + '，正在自动切换为 JPEG 兼容实时流…', '');
      sendJson({ type: 'configure', format: 'jpeg' });
    }

    // v2.40.4: 第一级自愈 —— 重建 MediaSource 并让云端重启管线发一份新的 init。
    // 只有 10 秒窗口内累计 3 次失败（或重建后 6 秒仍无画面）才落到 jpeg。
    function handleMseFailure(reason, detail) {
      if (!connected || !liveActive || activeFormat === 'jpeg' || fallbackRequested) return;
      const now = Date.now();
      mseFailureTimes = mseFailureTimes.filter((t) => now - t < 10000);
      mseFailureTimes.push(now);
      lastMseError = {
        reason,
        at: now,
        code: detail && detail.code != null ? detail.code : null,
        message: detail && detail.message ? String(detail.message) : null,
        seq: lastPacketMeta ? lastPacketMeta.seq : null,
        keyframe: lastPacketMeta ? lastPacketMeta.key : null,
        bytes: lastPacketMeta ? lastPacketMeta.bytes : null,
      };
      if (mseFailureTimes.length >= 3) {
        requestJpegFallback(reason);
        return;
      }
      mseResetCount++;
      teardownMse();
      emitStatus('MSE 解码异常，正在重建解码器（' + mseResetCount + '/2）…', '');
      // keyframe 会让云端重启管线，新管线第一片带 reset=true（含 init），
      // 前端在 handleFmp4Packet 里用 forceReset 重新建 MediaSource。
      sendJson({ type: 'keyframe' });
      if (mseResetTimer) clearTimeout(mseResetTimer);
      if (typeof setTimeout === 'function') {
        mseResetTimer = setTimeout(() => {
          mseResetTimer = null;
          if (connected && liveActive && activeFormat !== 'jpeg') {
            requestJpegFallback('重建解码器后 6 秒仍无画面');
          }
        }, 6000);
      }
    }

    function drainMseQueue() {
      if (!sourceBuffer || sourceBuffer.updating || !mediaSource || mediaSource.readyState !== 'open') return;
      if (appendQueue.length === 0) {
        try {
          if (videoEl && videoEl.buffered && videoEl.buffered.length > 0) {
            const lastIdx = videoEl.buffered.length - 1;
            const firstStart = videoEl.buffered.start(0);
            const lastStart = videoEl.buffered.start(lastIdx);
            const end = videoEl.buffered.end(lastIdx);
            const ahead = end - videoEl.currentTime;
            const target = targetAhead();
            if (videoEl.readyState >= 1 && (videoEl.currentTime < lastStart || ahead > target + 0.6)) {
              // Only hard-seek when we are way past the target; land on the
              // target (not the live edge) so the next burst cannot underrun us.
              videoEl.currentTime = Math.max(lastStart, end - target);
              videoEl.playbackRate = 1.0;
            } else if (videoEl.readyState >= 1 && ahead > target + 0.15) {
              videoEl.playbackRate = 1.15;
            } else if (videoEl.readyState >= 1 && ahead > target) {
              videoEl.playbackRate = 1.06;
            } else {
              videoEl.playbackRate = 1.0;
            }
            const cutoff = Math.min(end - 3.0, videoEl.currentTime - 1.0);
            if (cutoff > firstStart + 0.5) {
              sourceBuffer.remove(firstStart, cutoff);
              return;
            }
          }
          if (videoEl && videoEl.paused) {
            videoEl.play().catch(() => {});
          }
        } catch {}
        return;
      }
      if (appendQueue.length > 30) {
        let lastKey = -1;
        for (let i = appendQueue.length - 1; i >= 0; i--) {
          if (appendQueue[i].isKey) { lastKey = i; break; }
        }
        if (lastKey > 0) {
          appendQueue.splice(0, lastKey);
        } else if (lastKey < 0) {
          appendQueue = [];
          hasKeyframe = false;
          sendJson({ type: 'keyframe' });
          return;
        }
      }
      const chunk = appendQueue.shift();
      try {
        sourceBuffer.appendBuffer(chunk.payload);
      } catch (err) {
        requestJpegFallback('MSE appendBuffer 异常 (' + (err?.message || err) + ')');
      }
    }

    function ensureMse(codec, width, height, forceReset = false) {
      const MS = mediaSourceConstructor(win);
      if (!MS || !videoEl) {
        requestJpegFallback('当前浏览器不支持 MediaSource');
        return false;
      }
      const mime = 'video/mp4; codecs="' + codec + '"';
      let chosenMime = '';
      if (typeof MS.isTypeSupported !== 'function' || MS.isTypeSupported(mime)) {
        chosenMime = mime;
      } else if (codec.startsWith('avc1.') && MS.isTypeSupported('video/mp4; codecs="avc1.42E01E"')) {
        chosenMime = 'video/mp4; codecs="avc1.42E01E"';
      } else {
        requestJpegFallback('浏览器不支持硬解编码 ' + codec);
        return false;
      }
      if (forceReset || !mediaSource || mseCodec !== codec) {
        teardownMse();
        teardownCanvas();
        const gen = mseGen;
        mseCodec = codec;
        mediaSource = new MS();
        videoEl.muted = true;
        if (MS === win.ManagedMediaSource && 'srcObject' in videoEl) {
          videoEl.disableRemotePlayback = true;
          videoEl.srcObject = mediaSource;
        } else {
          objectURL = win.URL.createObjectURL(mediaSource);
          videoEl.src = objectURL;
        }
        videoEl.hidden = false;
        if (!videoEl._cuaLiveMetaBound && typeof videoEl.addEventListener === 'function') {
          videoEl._cuaLiveMetaBound = true;
          videoEl.addEventListener('loadedmetadata', () => {
            videoEl.play?.().catch?.(() => {});
          });
          videoEl.addEventListener('error', () => {
            if (mseCodec && mediaSource && liveActive && activeFormat !== 'jpeg') {
              const err = videoEl.error;
              handleMseFailure('浏览器视频元素解码错误', err ? { code: err.code, message: err.message } : null);
            }
          });
        }
        mediaSource.addEventListener('sourceopen', () => {
          if (gen !== mseGen || !mediaSource) return;
          try {
            sourceBuffer = mediaSource.addSourceBuffer(chosenMime);
            sourceBuffer.mode = 'segments';
            sourceBuffer.addEventListener('updateend', () => {
              if (gen === mseGen) drainMseQueue();
            });
            sourceBuffer.addEventListener('error', () => {
              if (gen === mseGen) handleMseFailure('MSE SourceBuffer 解码错误', null);
            });
            drainMseQueue();
          } catch (err) {
            requestJpegFallback('初始化 SourceBuffer 失败 (' + (err?.message || err) + ')');
          }
        });
        mediaSource.addEventListener('error', () => {
          if (gen === mseGen) handleMseFailure('MediaSource 出错', null);
        });
        if (typeof setInterval === 'function') {
          let prevFrames = frameCount;
          /* 低帧率流（Android 8~9fps）会周期性欠载：缓冲追到末端、currentTime 停住，
             但 frames 还在涨。以前每 3 拍就发一次 keyframe，宿主收到就把整条管线重启（reset），
             重启后又得从头攒缓冲 —— 于是 3 秒一循环，永远看不到画面。
             现在：连续 6 拍（≈6s）才算停滞，且两次请求至少隔 10 秒，避免把对端拖进重启循环。 */
          let lastKeyframeAsk = 0;
          /* 对端静默（隧道换了进程、旧 socket 还挂着但不再送包）时，光靠"停滞"文案永远等不到恢复：
             socket 没关、onclose 不触发、重连链根本不会跑。加一条硬超时——15 秒没有新包就主动关掉，
             交给既有的 onclose → 1.5/3/5 秒退避重连。这是 01:31 那次"隧道切换后永久停住"的兜底。 */
          let silentSince = 0;
          const SILENT_CLOSE_MS = 15000;
          mseWatchdog = setInterval(() => {
            if (gen !== mseGen || !liveActive || activeFormat === 'jpeg' || (doc && doc.hidden)) return;
            const lastPktAt = lastPacketMeta && lastPacketMeta.at ? lastPacketMeta.at : 0;
            if (!lastPktAt) { if (!silentSince) silentSince = Date.now(); }
            else silentSince = 0;
            const silentFor = lastPktAt ? Date.now() - lastPktAt : (silentSince ? Date.now() - silentSince : 0);
            if (silentFor > SILENT_CLOSE_MS) {
              silentSince = 0;
              emitStatus('对端 15 秒无数据，正在重新建立连接…', '');
              try { if (ws) ws.close(4009, 'silent'); } catch (e) {}
              return;
            }
            if (videoEl.error) {
              const e = videoEl.error;
              handleMseFailure('视频解码出错', e ? { code: e.code, message: e.message } : null);
              return;
            }
            if (frameCount > prevFrames) {
              prevFrames = frameCount;
              const ct = Number(videoEl.currentTime || 0);
              if (mseLastVideoTime >= 0 && Math.abs(ct - mseLastVideoTime) < 0.001) {
                mseStallTicks++;
                if (mseStallTicks >= 6) {
                  mseStallTicks = 0;
                  mseConsecutiveStalls++;
                  if (platform === 'macos' && mseConsecutiveStalls >= 2) {
                    requestJpegFallback('HEVC 播放连续停滞');
                  } else if (Date.now() - lastKeyframeAsk > 10000) {
                    lastKeyframeAsk = Date.now();
                    emitStatus('画面停滞，正在请求关键帧恢复…', '');
                    sendJson({ type: 'keyframe' });
                  }
                }
              } else {
                mseStallTicks = 0;
                mseConsecutiveStalls = 0;
                mseLastVideoTime = ct;
              }
            } else {
              mseStallTicks = 0;
            }
          }, 1000);
        }
      }
      return true;
    }

    function handleFmp4Packet(frame) {
      const h = frame.header || {};
      const codec = String(h.codec || 'hvc1.1.6.L120.90');
      const isReset = !!h.reset;
      const isKey = !!h.keyframe || isReset;
      if (h.width) videoWidth = h.width;
      if (h.height) videoHeight = h.height;
      lastCodec = codec;
      activeFormat = codec.startsWith('hvc1') || codec.startsWith('hev1') ? 'hevc-fmp4' : 'avc-fmp4';

      const bytes = frame.payload && typeof frame.payload.byteLength === 'number'
        ? frame.payload.byteLength
        : (frame.payload && frame.payload.length) || 0;
      lastPacketMeta = { seq: h.seq != null ? h.seq : null, key: isKey, bytes, at: Date.now() };
      if (isReset) {
        if (!ensureMse(codec, videoWidth, videoHeight, true)) return;
        hasKeyframe = true;
      } else if (!hasKeyframe || !mediaSource || mseCodec !== codec) {
        return;
      }
      if (mseResetTimer) {
        clearTimeout(mseResetTimer);
        mseResetTimer = null;
      }
      frameCount++;
      nextArrivalGap();
      appendQueue.push({ payload: frame.payload, isKey });
      drainMseQueue();
      emitState();
    }

    function drawJpegBytes(bytes) {
      if (!canvasEl) return;
      if (typeof win.createImageBitmap === 'function' && typeof win.Blob === 'function') {
        const blob = new win.Blob([bytes], { type: 'image/jpeg' });
        win.createImageBitmap(blob).then((bmp) => {
          jpegBusy = false;
          if (!liveActive || activeFormat !== 'jpeg') {
            bmp.close?.();
            return;
          }
          if (canvasEl.width !== bmp.width || canvasEl.height !== bmp.height) {
            canvasEl.width = bmp.width;
            canvasEl.height = bmp.height;
          }
          const ctx = canvasEl.getContext('2d');
          ctx?.drawImage(bmp, 0, 0);
          bmp.close?.();
          if (latestJpeg) {
            const next = latestJpeg;
            latestJpeg = null;
            jpegBusy = true;
            drawJpegBytes(next);
          }
        }).catch(() => { jpegBusy = false; });
      } else if (typeof win.Image === 'function' && typeof win.Blob === 'function') {
        const url = win.URL.createObjectURL(new win.Blob([bytes], { type: 'image/jpeg' }));
        const img = new win.Image();
        img.onload = () => {
          jpegBusy = false;
          win.URL.revokeObjectURL(url);
          if (!liveActive || activeFormat !== 'jpeg') return;
          if (canvasEl.width !== img.width || canvasEl.height !== img.height) {
            canvasEl.width = img.width;
            canvasEl.height = img.height;
          }
          canvasEl.getContext('2d')?.drawImage(img, 0, 0);
        };
        img.onerror = () => { jpegBusy = false; win.URL.revokeObjectURL(url); };
        img.src = url;
      } else {
        jpegBusy = false;
      }
    }

    function handleJpegPacket(frame) {
      const h = frame.header || {};
      if (h.width) videoWidth = h.width;
      if (h.height) videoHeight = h.height;
      lastCodec = 'jpeg';
      activeFormat = 'jpeg';
      const bytes = frame.payload && typeof frame.payload.byteLength === 'number'
        ? frame.payload.byteLength
        : (frame.payload && frame.payload.length) || 0;
      lastPacketMeta = { seq: h.seq != null ? h.seq : null, key: true, bytes, at: Date.now() };
      teardownMse();
      if (canvasEl) canvasEl.hidden = false;
      frameCount++;
      emitState();
      if (jpegBusy) {
        latestJpeg = frame.payload;
        return;
      }
      jpegBusy = true;
      drawJpegBytes(frame.payload);
    }

    function activeSurfaceElement() {
      if (videoEl && !videoEl.hidden) return videoEl;
      if (canvasEl && !canvasEl.hidden) return canvasEl;
      return stageEl || videoEl || canvasEl;
    }

    function bindInputListeners() {
      if (!stageEl || stageEl._cuaLiveBound) return;
      stageEl._cuaLiveBound = true;

      stageEl.addEventListener('contextmenu', (ev) => {
        if (controlEnabled) ev.preventDefault();
      });

      stageEl.addEventListener('pointerdown', (ev) => {
        stageEl.focus?.();
        if (!controlEnabled || !livePausedForHuman) {
          emitStatus('当前为「仅观察」模式；如需操作受控端，请先点击「人类接管控制」。', '');
          return;
        }
        ev.preventDefault();
        try { stageEl.setPointerCapture?.(ev.pointerId); } catch {}
        const el = activeSurfaceElement();
        const p = normalizePointer(ev.clientX, ev.clientY, el.getBoundingClientRect());
        sendJson({ type: 'button', x: p.x, y: p.y, button: ev.button, down: true, clicks: Math.min(3, Math.max(1, ev.detail || 1)) });
      });

      stageEl.addEventListener('pointermove', (ev) => {
        if (!controlEnabled || !livePausedForHuman) return;
        const el = activeSurfaceElement();
        const p = normalizePointer(ev.clientX, ev.clientY, el.getBoundingClientRect());
        pendingPointer = p;
        if (!pointerRaf && typeof win.requestAnimationFrame === 'function') {
          pointerRaf = win.requestAnimationFrame(() => {
            pointerRaf = 0;
            if (pendingPointer && controlEnabled && livePausedForHuman) {
              sendJson({ type: 'pointer', x: pendingPointer.x, y: pendingPointer.y });
              pendingPointer = null;
            }
          });
        } else if (!pointerRaf) {
          sendJson({ type: 'pointer', x: p.x, y: p.y });
          pendingPointer = null;
        }
      });

      stageEl.addEventListener('pointerup', (ev) => {
        if (!controlEnabled || !livePausedForHuman) return;
        ev.preventDefault();
        const el = activeSurfaceElement();
        const p = normalizePointer(ev.clientX, ev.clientY, el.getBoundingClientRect());
        sendJson({ type: 'button', x: p.x, y: p.y, button: ev.button, down: false, clicks: 1 });
      });

      stageEl.addEventListener('wheel', (ev) => {
        if (!controlEnabled || !livePausedForHuman) return;
        ev.preventDefault();
        const el = activeSurfaceElement();
        const p = normalizePointer(ev.clientX, ev.clientY, el.getBoundingClientRect());
        sendJson({ type: 'scroll', x: p.x, y: p.y, dx: ev.deltaX, dy: ev.deltaY });
      }, { passive: false });

      stageEl.addEventListener('keydown', (ev) => {
        if (!controlEnabled || !livePausedForHuman) return;
        if (ev.target && (ev.target.tagName === 'INPUT' || ev.target.tagName === 'TEXTAREA' || ev.target.tagName === 'SELECT')) return;
        ev.preventDefault();
        sendJson({ type: 'key', code: ev.code, key: ev.key, down: true, repeat: !!ev.repeat });
      });

      stageEl.addEventListener('keyup', (ev) => {
        if (!controlEnabled || !livePausedForHuman) return;
        if (ev.target && (ev.target.tagName === 'INPUT' || ev.target.tagName === 'TEXTAREA' || ev.target.tagName === 'SELECT')) return;
        ev.preventDefault();
        sendJson({ type: 'key', code: ev.code, key: ev.key, down: false, repeat: false });
      });

      win.addEventListener?.('blur', () => {
        if (controlEnabled) sendJson({ type: 'release' });
      });
    }

    // Auto-reconnect: a relayed path (A2A tunnel, slow link) can drop the socket
    // on queue overflow or a relay restart. Without this the page keeps the last
    // frame frozen until the user refreshes it by hand.
    const RECONNECT_DELAYS_MS = [1500, 3000, 5000, 5000, 5000];
    let reconnectTimer = 0;
    let reconnectAttempt = 0;
    let startParams = null;
    let pendingResumeControl = false;
    let everConnected = false;

    function clearReconnect() {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = 0;
      }
    }

    function start(params) {
      const p = params || {};
      stop(false);
      /* 免票隧道（CUA_TRUST_TUNNEL_DESK=on，desk 侧已用 GET /remotedesk/ 探通）不需要票：
         这种情况下戴空票起流是正常的，别在这里拦掉——2.48.4 的回退路径就是被这一行挡死的。 */
      if (!p.ticket && !p.trustTunnel) {
        emitStatus('请先登录测试台再开启实时画面。', 'error');
        return false;
      }
      bindInputListeners();
      const gen = ++sessionGen;
      fallbackRequested = false;
      frameCount = 0;
      mseFailureTimes = [];
      mseResetCount = 0;
      lastMseError = null;
      lastPacketMeta = null;
      if (mseResetTimer) {
        clearTimeout(mseResetTimer);
        mseResetTimer = null;
      }
      liveActive = true;
      livePausedForHuman = false;
      controlEnabled = false;
      if (stageEl) stageEl.hidden = false;
      startParams = p;
      reconnectAttempt = 0;
      pendingResumeControl = false;
      everConnected = false;
      openSocket(gen, p);
      return true;
    }

    function openSocket(gen, p) {
      // A JPEG fallback negotiated on the previous socket stays sticky.
      const wantFormat = activeFormat === 'jpeg' ? 'jpeg' : (p.format || 'auto');
      const chosenFormat = preferredFormat(win, wantFormat);
      const wsUrl = buildWsUrl(p.baseHttpUrl, p.wsPath || '/tester/live-desktop/ws', {
        ticket: p.ticket,
        max_width: p.maxWidth || 1920,
        fps: p.fps || 30,
        format: chosenFormat,
        display_id: p.displayId || 0,
      });
      const WS = opts.WebSocket || win.WebSocket;
      if (typeof WS !== 'function') {
        emitStatus('当前环境不支持 WebSocket。', 'error');
        liveActive = false;
        if (stageEl) stageEl.hidden = true;
        return false;
      }
      const isReconnect = reconnectAttempt > 0;
      const resumeControl = pendingResumeControl;

      emitStatus(isReconnect
        ? '正在自动重连实时桌面流（第 ' + reconnectAttempt + '/' + RECONNECT_DELAYS_MS.length + ' 次）…'
        : '正在建立实时桌面流连接…', '');
      emitState();
      ws = new WS(wsUrl);
      ws.binaryType = 'arraybuffer';

      ws.onopen = () => {
        if (gen !== sessionGen) return;
        connected = true;
        everConnected = true;
        if (resumeControl) sendJson({ type: 'takeover', enabled: true });
        emitStatus(isReconnect ? '实时桌面流已重新连接。' : '实时桌面流已连接（仅观察模式）。', 'success');
        emitState();
      };

      ws.onmessage = (ev) => {
        if (gen !== sessionGen) return;
        if (typeof ev.data === 'string') {
          try {
            const msg = JSON.parse(ev.data);
            if (msg.type === 'meta') {
              platform = msg.platform || platform;
              videoWidth = msg.width || videoWidth;
              videoHeight = msg.height || videoHeight;
              livePausedForHuman = !!msg.paused_for_human;
              controlEnabled = !!msg.control_enabled;
              if (typeof msg.input_granted === 'boolean') inputGranted = msg.input_granted;
              if (typeof msg.capture_granted === 'boolean') captureGranted = msg.capture_granted;
              emitState();
            } else if (msg.type === 'collab') {
              livePausedForHuman = !!msg.paused_for_human;
              controlEnabled = !!msg.control_enabled;
              emitStatus(controlEnabled ? '已开启人类接管（AI GUI 控制已暂停）。' : '已交回 AI 控制，恢复为仅观察模式。', 'success');
              emitState();
            } else if (msg.type === 'status') {
              if (msg.format) activeFormat = msg.format;
              if (msg.message) emitStatus(msg.message, '');
              emitState();
            } else if (msg.type === 'error') {
              emitStatus((msg.code ? msg.code + ': ' : '') + (msg.message || '实时流错误'), 'error');
            }
          } catch {}
          return;
        }
        try {
          const parsed = parseBinaryFrame(ev.data);
          if (parsed.kind === 'fmp4') handleFmp4Packet(parsed);
          else if (parsed.kind === 'jpeg') handleJpegPacket(parsed);
        } catch (err) {
          emitStatus('桌面帧解析失败: ' + (err?.message || err), 'error');
        }
      };

      ws.onerror = () => {
        if (gen !== sessionGen) return;
        emitStatus(everConnected ? '实时桌面 WebSocket 连接异常，准备自动重连…' : '实时桌面 WebSocket 连接异常，请确认已授予屏幕录制权限。', 'error');
      };

      ws.onclose = () => {
        if (gen !== sessionGen) return;
        connected = false;
        pendingResumeControl = controlEnabled;
        livePausedForHuman = false;
        controlEnabled = false;
        inputGranted = null; captureGranted = null;   /* 能力位随连接生命周期，重连后由新 meta 重报 */
        teardownMse();
        teardownCanvas();
        // Never retry a socket that never opened: that is an auth/handshake
        // failure, not a dropped stream.
        if (everConnected && reconnectAttempt < RECONNECT_DELAYS_MS.length) {
          const delay = RECONNECT_DELAYS_MS[reconnectAttempt++];
          emitState();
          emitStatus('实时桌面流已断开，' + Math.round(delay / 1000) + ' 秒后自动重连（第 ' + reconnectAttempt + '/' + RECONNECT_DELAYS_MS.length + ' 次）…', '');
          clearReconnect();
          reconnectTimer = setTimeout(() => {
            reconnectTimer = 0;
            if (gen !== sessionGen || !liveActive || !startParams) return;
            openSocket(gen, startParams);
          }, delay);
          return;
        }
        liveActive = false;
        if (stageEl) stageEl.hidden = true;
        emitState();
        emitStatus(reconnectAttempt > 0 ? '实时桌面流已断开，自动重连失败，请手动重新开启。' : '实时桌面流已断开。', '');
      };
      return true;
    }

    function stop(report = true) {
      sessionGen++;
      clearReconnect();
      startParams = null;
      pendingResumeControl = false;
      if (pointerRaf && typeof win.cancelAnimationFrame === 'function') {
        win.cancelAnimationFrame(pointerRaf);
        pointerRaf = 0;
      }
      pendingPointer = null;
      if (ws) {
        if (ws.readyState === 1) {
          sendJson({ type: 'release' });
          if (controlEnabled) sendJson({ type: 'takeover', enabled: false });
        }
        try { ws.close(); } catch {}
        ws = null;
      }
      connected = false;
      liveActive = false;
      livePausedForHuman = false;
      controlEnabled = false;
      teardownMse();
      teardownCanvas();
      if (stageEl) stageEl.hidden = true;
      emitState();
      if (report) emitStatus('实时桌面流已停止。', '');
    }

    function toggleTakeover() {
      if (!connected) return false;
      return sendJson({ type: 'takeover', enabled: !controlEnabled });
    }

    function configure(cfg) {
      if (!connected) return false;
      fallbackRequested = false;
      return sendJson({ type: 'configure', ...(cfg || {}) });
    }

    function sendText(text) {
      if (!connected || !controlEnabled || !text) return false;
      return sendJson({ type: 'text', text: String(text) });
    }

    function sendAndroidKey(keycode) {
      if (!connected || !controlEnabled) return false;
      return sendJson({ type: 'android_key', keycode });
    }

    function requestKeyframe() {
      return sendJson({ type: 'keyframe' });
    }

    return {
      setCapability(cfg) { serverConfig = cfg || null; },
      getCapability() { return serverConfig; },
      isActive() { return liveActive; },
      isConnected() { return connected; },
      isControlling() { return controlEnabled; },
      start,
      stop,
      toggleTakeover,
      configure,
      sendText,
      sendAndroidKey,
      requestKeyframe,
      // Non-DOM input sources (the webharness 3D "desk" prop maps a ray hit on the
      // screen mesh to these). Same gating as the DOM listeners: human takeover only.
      pointer(x, y) {
        if (!controlEnabled || !livePausedForHuman) return false;
        return sendJson({ type: 'pointer', x: clamp01(x), y: clamp01(y) });
      },
      button(x, y, buttonId, down, clicks) {
        if (!controlEnabled || !livePausedForHuman) return false;
        return sendJson({ type: 'button', x: clamp01(x), y: clamp01(y), button: Number(buttonId) || 0, down: !!down, clicks: clicks || 1 });
      },
      scroll(x, y, dx, dy) {
        if (!controlEnabled || !livePausedForHuman) return false;
        return sendJson({ type: 'scroll', x: clamp01(x), y: clamp01(y), dx: Number(dx) || 0, dy: Number(dy) || 0 });
      },
      key(code, keyValue, down, repeat) {
        if (!controlEnabled || !livePausedForHuman) return false;
        return sendJson({ type: 'key', code: String(code || ''), key: String(keyValue || ''), down: !!down, repeat: !!repeat });
      },
      release() { return sendJson({ type: 'release' }); },
    };
  }

  return {
    FRAME_FMP4,
    FRAME_JPEG,
    parseBinaryFrame,
    normalizePointer,
    buildWsUrl,
    supportsHevcMse,
    preferredFormat,
    createController,
  };
});
