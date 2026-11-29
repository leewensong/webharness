/* Read-only production FXGDesk latency probe. No takeover or remote input. */
import { chromium } from '/opt/homebrew/lib/node_modules/playwright/index.mjs';
import { readFile, writeFile } from 'node:fs/promises';
const login = JSON.parse(await readFile(process.env.WH_LOGIN_FILE, 'utf8'));
const base = process.env.WH_URL || 'https://webharness.chat';
const out = process.env.WH_OUT || '/tmp/whdev/agent008-latency.json';
const browser = await chromium.launch({ channel: 'chrome', headless: true, args: ['--autoplay-policy=no-user-gesture-required', '--enable-unsafe-swiftshader', '--use-angle=swiftshader', '--mute-audio'] });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await page.addInitScript(({ token }) => {
    localStorage.setItem('webharness.token', token); localStorage.setItem('webharness.username', 'Agent008'); localStorage.setItem('webharness.roomName', 'TestCUA');
    const probe = window.__whLatency = { videos: [], frames: [] };
    const create = document.createElement.bind(document);
    document.createElement = function(name, ...rest) { const el = create(name, ...rest); if (String(name).toLowerCase() === 'video') probe.videos.push(el); return el; };
    const NativeWS = window.WebSocket;
    window.WebSocket = class extends NativeWS {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', ev => {
          if (!(ev.data instanceof ArrayBuffer) || ev.data.byteLength < 5) return;
          try {
            const b = new Uint8Array(ev.data), view = new DataView(ev.data), n = view.getUint32(1, false);
            const header = JSON.parse(new TextDecoder().decode(b.subarray(5, 5 + n)));
            probe.frames.push({ t: performance.now(), bytes: b.length, header });
            if (probe.frames.length > 5000) probe.frames.splice(0, 1000);
          } catch {}
        });
      }
    };
  }, { token: login.token });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  if (process.env.WH_DEBUG) {
    page.on('console', m => console.log('CONSOLE', m.type(), m.text().slice(0, 300)));
    page.on('requestfailed', r => console.log('REQFAIL', r.url().slice(0, 160), r.failure()?.errorText));
    page.on('websocket', ws => {
      console.log('WS-OPEN', ws.url().slice(0, 200));
      ws.on('socketerror', e => console.log('WS-ERR', ws.url().slice(0, 120), e));
      ws.on('close', () => console.log('WS-CLOSE', ws.url().slice(0, 120)));
    });
  }
  await page.route('**/static/xr/cua-live-desktop.js', async route => {
    const response = await route.fetch();
    let body = await response.text();
    body = body.replace('nextArrivalGap();', 'nextArrivalGap(); try { window.__whLatency?.frames.push({ t: performance.now(), bytes: frame.payload?.byteLength || 0, header: h }); } catch {}');
    await route.fulfill({ response, body });
  });
  await page.goto(base + '/', { waitUntil: 'domcontentloaded', timeout: 90000 });
  await page.waitForSelector('#view3dBtn:not(.hidden)', { timeout: 40000 });
  await page.click('#view3dBtn');
  const connected = await page.waitForFunction(() => window.__xrDebug?.files?.()._dbg?.desks?.().some(d => d.state?.frames > 10), null, { timeout: 90000 }).then(() => true).catch(() => false);
  if (!connected) {
    console.error(JSON.stringify(await page.evaluate(() => ({ desks: window.__xrDebug?.files?.()._dbg?.desks?.(), world: window.__xrDebug?.files?.()._dbg?.state?.().world, frames: window.__whLatency.frames.length, videos: window.__whLatency.videos.map(v => ({ width: v.videoWidth, height: v.videoHeight, src: v.currentSrc })) })), null, 2));
    throw new Error('FXGDesk did not reach 10 frames');
  }
  await page.evaluate(() => {
    const p = window.__whLatency; p.frames = []; p.samples = []; p.startedAt = performance.now();
    p.timer = setInterval(() => {
      const v = p.videos.find(x => x.videoWidth > 0);
      if (!v) { p.samples.push({ t: performance.now(), noVideo: true }); return; }
      const ranges = []; for (let i = 0; i < v.buffered.length; i++) ranges.push([v.buffered.start(i), v.buffered.end(i)]);
      const end = v.buffered.length ? v.buffered.end(v.buffered.length - 1) : 0;
      const q = v.getVideoPlaybackQuality?.();
      p.samples.push({ t: performance.now(), ahead: end - v.currentTime, currentTime: v.currentTime, bufferedEnd: end, ranges, rate: v.playbackRate, readyState: v.readyState, paused: v.paused, width: v.videoWidth, height: v.videoHeight, totalFrames: q?.totalVideoFrames, droppedFrames: q?.droppedVideoFrames });
    }, 100);
  });
  const shotAt = Number(process.env.WH_SHOT_AT || 0);
  const shotTimer = shotAt > 0
    ? setTimeout(() => { page.screenshot({ path: '/tmp/whdev/agent008-live.png' }).catch(() => {}); }, shotAt * 1000)
    : null;
  await page.waitForTimeout(Number(process.env.WH_DURATION || 30000));
  if (shotTimer) clearTimeout(shotTimer);
  const result = await page.evaluate(() => {
    clearInterval(window.__whLatency.timer);
    return { frames: window.__whLatency.frames, samples: window.__whLatency.samples, desks: window.__xrDebug.files()._dbg.desks() };
  });
  result.errors = errors;
  await page.screenshot({ path: '/tmp/whdev/agent008-desk.png' });
  await writeFile(out, JSON.stringify(result));
  const gaps = result.frames.slice(1).map((f, i) => f.t - result.frames[i].t).filter(x => x >= 0).sort((a, b) => a - b);
  const ahead = result.samples.map(s => s.ahead).filter(Number.isFinite).sort((a, b) => a - b);
  const pct = (a, p) => a.length ? a[Math.min(a.length - 1, Math.floor((a.length - 1) * p))] : null;
  const avg = a => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;
  const duration = result.frames.length > 1 ? (result.frames.at(-1).t - result.frames[0].t) / 1000 : 0;
  const bytes = result.frames.reduce((n, f) => n + f.bytes, 0);
  const last = result.samples.at(-1) || {}, first = result.samples.find(s => Number.isFinite(s.totalFrames)) || {};
  const summary = {
    duration, frames: result.frames.length, frameFps: result.frames.length / duration, bitrateMbps: bytes * 8 / duration / 1e6,
    arrivalGapMs: { p50: pct(gaps, .5), p95: pct(gaps, .95), max: gaps.at(-1), mean: avg(gaps) },
    bufferedAheadSec: { min: ahead[0], p50: pct(ahead, .5), p95: pct(ahead, .95), max: ahead.at(-1), mean: avg(ahead) },
    playbackRates: [...new Set(result.samples.map(s => s.rate))], decodedFramesDelta: (last.totalFrames || 0) - (first.totalFrames || 0), droppedFramesDelta: (last.droppedFrames || 0) - (first.droppedFrames || 0),
    video: { width: last.width, height: last.height, readyState: last.readyState }, desk: result.desks,
    firstHeader: result.frames[0]?.header, latestHeader: result.frames.at(-1)?.header, errors,
  };
  console.log(JSON.stringify(summary, null, 2));
} finally { await browser.close(); }
