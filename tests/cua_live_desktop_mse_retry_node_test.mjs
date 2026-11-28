// v2.40.4 MSE 两级自愈行为测试（针对 WebHarness 内置副本）
'use strict';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const api = require(path.join(__dirname, '..', 'static', 'xr', 'cua-live-desktop.js'));

function fakeFrame(header, payloadLen = 8) {
  const headerJson = Buffer.from(JSON.stringify(header), 'utf8');
  const out = Buffer.alloc(5 + headerJson.length + payloadLen);
  out[0] = api.FRAME_FMP4;
  out.writeUInt32BE(headerJson.length, 1);
  headerJson.copy(out, 5);
  return out;
}

class FakeSourceBuffer {
  constructor() {
    this.updating = false;
    this.mode = '';
    this.duration = 0;
    this.listeners = {};
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  emit(type) { for (const fn of this.listeners[type] || []) fn(); }
  appendBuffer() { this.updating = true; this.duration += 0.2; setTimeout(() => { this.updating = false; this.emit('updateend'); }, 0); }
  remove() { this.updating = false; }
  abort() { this.updating = false; }
}

function makeHarness() {
  const sockets = [];
  const status = [];
  const states = [];
  let mediaSource = null;
  let msCount = 0;

  class FakeMediaSource {
    constructor() {
      this.readyState = 'open';
      this.listeners = {};
      this.sourceBuffer = new FakeSourceBuffer();
      mediaSource = this;
      msCount++;
      setTimeout(() => this.emit('sourceopen'), 0);
    }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    emit(type) { for (const fn of this.listeners[type] || []) fn(); }
    addSourceBuffer() { return this.sourceBuffer; }
    endOfStream() { this.readyState = 'ended'; }
    static isTypeSupported() { return true; }
  }

  class FakeWebSocket {
    constructor(url) { this.url = url; this.readyState = 0; this.sent = []; sockets.push(this); }
    send(d) { this.sent.push(JSON.parse(d)); }
    close() { this.readyState = 3; }
    serverOpen() { this.readyState = 1; this.onopen && this.onopen({}); }
    serverBinary(buf) { this.onmessage && this.onmessage({ data: buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength) }); }
  }

  const videoEl = {
    hidden: true, muted: false, readyState: 4, paused: false, playbackRate: 1,
    addEventListener() {}, play() { return Promise.resolve(); }, removeAttribute() {}, error: null,
    currentTime: 0,
    buffered: { length: 1, start: () => 0, end: () => (mediaSource ? mediaSource.sourceBuffer.duration : 0) },
  };
  const win = {
    MediaSource: FakeMediaSource,
    performance: { now: () => Date.now() },
    URL: { createObjectURL: () => 'blob:x', revokeObjectURL() {} },
    WebSocket: FakeWebSocket,
    addEventListener() {},
  };
  const controller = api.createController({
    window: win, videoEl, canvasEl: { hidden: true, getContext: () => null }, stageEl: { hidden: true, addEventListener() {} },
    onStatus: (t, k) => status.push([t, k]),
    onState: (s) => states.push(s),
  });
  const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms));
  return { controller, sockets, status, states, tick, mediaSource: () => mediaSource, count: () => msCount };
}

const START = { ticket: 't', baseHttpUrl: 'http://h', maxWidth: 1280, fps: 24, format: 'auto' };
const KEY = { reset: true, keyframe: true, codec: 'avc1.42001F', width: 1920, height: 1080 };
const DELTA = { codec: 'avc1.42001F', width: 1920, height: 1080 };

(async () => {
  const h = makeHarness();
  h.controller.start(START);
  h.sockets[0].serverOpen();
  await h.tick(20);
  h.sockets[0].serverBinary(fakeFrame(KEY, 4096));
  await h.tick(20);
  assert.equal(h.count(), 1, '首次 key 建一条 MediaSource');

  // 1) 第一次 sourceBuffer 解码错误：不许立刻降 jpeg，要重建并请求关键帧
  h.mediaSource().sourceBuffer.emit('error');
  await h.tick(20);
  const firstSent = h.sockets[0].sent.map((m) => m.type);
  assert.ok(!h.sockets[0].sent.some((m) => m.type === 'configure' && m.format === 'jpeg'), '第一次失败不得降级 jpeg，实际发送：' + JSON.stringify(h.sockets[0].sent));
  assert.ok(firstSent.includes('keyframe'), '重建时必须请求 keyframe，实际：' + firstSent.join(','));
  assert.match(h.status.at(-1)[0], /重建解码器/, '状态行要告知重建，实际：' + h.status.at(-1)[0]);

  // 2) 新管线发来 reset 分片 → 建第二条 MediaSource，恢复 avc
  h.sockets[0].serverBinary(fakeFrame(KEY, 4096));
  await h.tick(20);
  assert.equal(h.count(), 2, '重建后应创建新的 MediaSource');
  const st = h.states.at(-1);
  assert.equal(st.format, 'avc-fmp4');
  assert.equal(st.error && st.error.reason, 'MSE SourceBuffer 解码错误', 'debug error 要带失败原因：' + JSON.stringify(st.error));
  assert.equal(st.error.bytes, 4096, 'debug 要带出错分片字节数');

  // 3) 10 秒内累计第 3 次 → 才降 jpeg
  h.mediaSource().sourceBuffer.emit('error');
  await h.tick(20);
  assert.ok(!h.sockets[0].sent.some((m) => m.type === 'configure'), '第 2 次仍不降级');
  h.sockets[0].serverBinary(fakeFrame(KEY, 4096));
  await h.tick(20);
  h.mediaSource().sourceBuffer.emit('error');
  await h.tick(20);
  const jpeg = h.sockets[0].sent.filter((m) => m.type === 'configure' && m.format === 'jpeg');
  assert.equal(jpeg.length, 1, '10 秒内第 3 次才降级，实际：' + JSON.stringify(h.sockets[0].sent));
  assert.match(h.status.at(-1)[0], /JPEG/, '降级要有明确状态');

  console.log('PASS  mse-retry: 1 次重建 / 3 次降级 / error 元数据=' + JSON.stringify(st.error));
})().catch((e) => { console.error('FAIL', e.message); process.exit(1); });
