/* FXGDesk 原生分辨率 UI 契约：node tests/xr_desk_controls_node_test.mjs */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const root = new URL('../', import.meta.url);
const desk = await readFile(new URL('static/xr/xr-desk.js', root), 'utf8');
const plugin = await readFile(new URL('static/xr/xr-desk-plugin.js', root), 'utf8');
const i18n = await readFile(new URL('static/xr/xr-i18n.js', root), 'utf8');
const buttons = desk.match(/function btnList\(\)[\s\S]*?function drawControls/)?.[0] || '';
assert.ok(buttons, 'btnList exists');
assert.equal((buttons.match(/id: "/g) || []).length, 3, 'only power/control/keyboard buttons');
assert.ok(!buttons.includes('id: "size"'), 'no resolution button');
assert.ok(!/720p|1080p/.test(buttons), 'no resolution toggle labels');
assert.ok(!desk.includes('id === "size"'), 'no resolution reconnect action');
assert.ok(desk.includes('maxWidth?(废弃兼容)'), 'legacy config is explicitly deprecated');
assert.ok(plugin.includes('t("deskNativeQuality")'), 'preview reports CUA native resolution');
assert.ok(!plugin.includes('c.maxWidth === 1280'), 'preview does not infer output from deprecated maxWidth');
assert.ok(i18n.includes('原生分辨率（CUA 决定）') && i18n.includes('Native resolution (set by CUA)'));

/* 换票：CUA 的 /authorize/api/browser-login 要求 Origin 与 Host 相等，
   经隧道访问时两者都要改写成 127.0.0.1:<port>，否则 403 AUTH_CSRF_INVALID。 */
assert.ok(desk.includes('const authority = `127.0.0.1:${cfg.port}`'), 'tunneled authority defined');
assert.ok(desk.includes('Host: authority'), 'Host uses tunneled authority');
assert.ok(desk.includes('Origin: `http://${authority}`'), 'Origin matches Host for CSRF check');
assert.ok(!/Origin: origin/.test(desk), 'Origin is not the page origin');
assert.ok(desk.includes('login ${r2.status} ${body.slice(0, 160)}'), 'login failure keeps CUA error body');
assert.ok(desk.includes('deskTicketTimeout'), 'ticket exchange has a timeout');

console.log('PASS  FXGDesk: 3 controls, native CUA resolution, legacy maxWidth compatibility only');
console.log('PASS  FXGDesk: authorize Host/Origin aligned, login body surfaced, ticket timeout');

/* v2.40.3：抖动目标缓冲从 1.2×maxGap 改成 1.2×滑窗 p90，夹在 [150, 400] ms；
   延迟显示扣除两端时钟偏差（滑窗最小「到达 - epoch_ms」）。 */
import { readFile as readFile2 } from 'node:fs/promises';
const live = await readFile2(new URL('static/xr/cua-live-desktop.js', root), 'utf8');
assert.ok(!live.includes('arrivalGapEst * 1.2'), 'no max-gap multiplier left');
assert.ok(live.includes('const JITTER_WINDOW = 20'), 'p90 window defined');
assert.ok(live.includes('const JITTER_TARGET_MIN = 0.15') && live.includes('const JITTER_TARGET_MAX = 0.4'), 'target clamped 150-400 ms');
assert.ok(/const t = Math\.min\(JITTER_TARGET_MAX, Math\.max\(JITTER_TARGET_MIN, p90 \* 1\.2\)\)/.test(live), 'target = 1.2*p90 clamped');
assert.ok(live.includes('percentile(sorted, 0.9)'), 'p90 uses sliding percentile');
assert.ok(desk.includes('SKEW_WINDOW'), 'skew window defined');
assert.ok(desk.includes('skewMs = Math.min(...skewSamples)'), 'skew estimated as min one-way');
assert.ok(desk.includes('Math.max(0, raw - skewMs)'), 'displayed latency subtracts skew');
console.log('PASS  FXGDesk: jitter target = 1.2*p90(p150-400), latency skew-compensated');
