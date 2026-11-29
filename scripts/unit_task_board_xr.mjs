/* 任务看板 XR 卡片拖拽回归（真实浏览器 + 真 three，不写数据库/不连服务）。
   验证：拖动卡片跨列 → moveTask(toStatus)；同列/没动 → 不写库；点一下 → 把选择权交回宿主；
   只读用户不能拖；落到「受阻」必须先填原因。
   运行：PLAYWRIGHT_MODULE="$(npm root -g)/playwright/index.mjs" node --test scripts/unit_task_board_xr.mjs */
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, extname, join, resolve } from 'node:path';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
let browser, server, origin;

const MIME = { '.js': 'text/javascript', '.mjs': 'text/javascript', '.json': 'application/json', '.html': 'text/html' };
server = createServer(async (req, res) => {
  const path = new URL(req.url, 'http://x').pathname;
  if (path === '/') {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    res.end(harness);
    return;
  }
  if (path === '/tb-harness.mjs') {
    res.writeHead(200, { 'Content-Type': 'text/javascript' });
    res.end(tbHarness);
    return;
  }
  try {
    const file = await readFile(join(root, path));
    res.writeHead(200, { 'Content-Type': MIME[extname(path)] || 'application/octet-stream' });
    res.end(file);
  } catch {
    res.writeHead(404); res.end('not found');
  }
});

const harness = `<!doctype html><meta charset="utf-8">
<script type="importmap">{"imports":{"three":"/static/vendor/three/three.module.js"}}</script>
<script type="module">
import { boot, uvOf, pageUv } from '/tb-harness.mjs';
window.__tb = { boot, uvOf, pageUv };
</script>`;

const tbHarness = `
import * as THREE from 'three';
import { createXRTaskBoard } from '/app/prop_packages/task_board/render.js';
const state = { calls: [], board: null, canEdit: true, status: [] };
window.__state = state;
function boardData() {
  if (window.__seedDone) {
    /* 16 项同列：验证列内分页（v2.48.1） */
    return {
      title: '分页测试', columns: [],
      tasks: Array.from({ length: 16 }, (_, i) => ({ id: 't' + String(i + 1).padStart(2, '0'), title: '第 ' + (i + 1) + ' 项', status: 'done' })),
    };
  }
  return {
    title: '拖拽测试', columns: [],
    tasks: [
      { id: 't_a', title: '卡片 A', status: 'todo', priority: 'high' },
      { id: 't_b', title: '卡片 B', status: 'todo', priority: 'normal' },
      { id: 't_c', title: '卡片 C', status: 'assigned', priority: 'normal' },
    ],
  };
}
window.fetch = async (url, init) => {
  const body = init && init.body ? JSON.parse(init.body) : null;
  state.calls.push({ url: String(url), body, auth: init && init.headers ? init.headers.Authorization : null });
  if (body && body.method === 'moveTask') {
    const task = state.board.tasks.find(t => t.id === body.args.taskId);
    if (task) { task.status = body.args.toStatus; if (body.args.blockedReason) task.blockedReason = body.args.blockedReason; }
  }
  return new Response(JSON.stringify({ file: { updatedAt: '2026-11-30 12:00:0' + state.calls.length, updatedBy: 'test' } }), { status: 200 });
};
/* 翻页条热点：列中心、五张卡之后那一条（画布坐标系同 uvOf） */
export function pageUv(columnIndex, half) {
  const gap = 12, margin = 24, colW = (2048 - margin * 2 - gap * 5) / 6, top = 120;
  const colX = margin + columnIndex * (colW + gap);
  const y = 1152 - 132 + 17;   /* 翻页条固定在列底 */
  const x = colX + 12 + (half === 'next' ? colW * 0.75 : colW * 0.25);
  return { x: x / 2048, y: 1 - y / 1152 };
}
export async function boot(opts) {
  state.board = boardData();
  const hud = document.createElement('div');
  document.body.appendChild(hud);
  window.__inst = await createXRTaskBoard({
    THREE,
    file: { id: 1, name: 'board.taskboard', contentUrl: '/api/rooms/r/files/1/content', updatedAt: '2026-11-30 11:00:00' },
    fetchText: async () => JSON.stringify(state.board),
    token: opts && opts.tokenFunction ? () => 'secret-token' : 'test', hud,
    canEdit: () => state.canEdit,
    onStatus: (text, kind) => state.status.push([text, kind]),
  });
  return true;
}
/* 画布 2048×1152，六列等宽：列中心 x、卡片中心 y */
export function uvOf(columnIndex, cardIndex) {
  const gap = 12, margin = 24, colW = (2048 - margin * 2 - gap * 5) / 6, top = 120;
  const x = margin + columnIndex * (colW + gap) + colW / 2;
  const y = top + 70 + cardIndex * 128 + 58;
  return { x: x / 2048, y: 1 - y / 1152 };
}
`;

before(async () => {
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  origin = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); await new Promise((done) => server.close(done)); });

async function open(canEdit = true, tokenFunction = false) {
  const page = await browser.newPage();
  await page.goto(origin, { waitUntil: 'load' });
  await page.waitForFunction(() => window.__tb);
  await page.evaluate(async ({ editable, tokenFunction }) => {
    window.__uv = window.__tb.uvOf;
    window.__pageUv = window.__tb.pageUv;
    window.__state.canEdit = editable;
    await window.__tb.boot({ tokenFunction });
  }, { editable: canEdit, tokenFunction });
  return page;
}
const drag = (page, from, to) => page.evaluate(({ from, to }) => {
  const inst = window.__inst;
  const state = window.__state;
  const down = inst.pointerDown({ uv: from });
  if (!down) return { started: false };
  inst.pointerMove({ uv: to }, down);
  inst.pointerUp(null, down);
  return { started: true, moved: down.moved, target: down.target, requestSelect: !!down.requestSelect };
}, { from, to });

test('拖到别的列 → moveTask(toStatus)', async () => {
  const page = await open();
  const r = await drag(page, await page.evaluate(() => window.__uv(0, 0)), await page.evaluate(() => window.__uv(1, 0)));
  assert.equal(r.started, true);
  assert.equal(r.target, 'assigned');
  const calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].body.args.taskId, 't_a');
  assert.equal(calls[0].body.args.toStatus, 'assigned');
  await page.close();
});

test('拖回原列 → 不写库', async () => {
  const page = await open();
  const from = await page.evaluate(() => window.__uv(0, 0));
  const same = { x: from.x + 0.02, y: from.y + 0.02 };
  const r = await drag(page, from, same);
  assert.equal(r.started, true);
  assert.equal(r.target, 'todo');
  assert.equal((await page.evaluate(() => window.__state.calls.length)), 0);
  await page.close();
});

test('按一下不拖 → requestSelect（宿主据此选中整块看板）', async () => {
  const page = await open();
  const uv = await page.evaluate(() => window.__uv(0, 0));
  const r = await drag(page, uv, uv);
  assert.equal(r.requestSelect, true);
  assert.equal((await page.evaluate(() => window.__state.calls.length)), 0);
  await page.close();
});

test('只读用户按卡片不接管', async () => {
  const page = await open(false);
  const uv = await page.evaluate(() => window.__uv(0, 0));
  const r = await drag(page, uv, uv);
  assert.equal(r.started, false);
  await page.close();
});

test('拖到「受阻」先要原因：填了才写 moveTask(blockedReason)', async () => {
  const page = await open();
  const from = await page.evaluate(() => window.__uv(0, 0));
  const to = await page.evaluate(() => window.__uv(3, 0));
  const r = await drag(page, from, to);
  assert.equal(r.target, 'blocked');
  assert.equal((await page.evaluate(() => window.__state.calls.length)), 0, '没原因时不该先写库');
  const form = page.locator('form', { has: page.locator('input') }).last();
  await form.locator('input').fill('等 18893 清源');
  await form.locator('button[type=submit]').click();
  await page.waitForTimeout(300);
  const calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.args.toStatus, 'blocked');
  assert.equal(calls[0].body.args.blockedReason, '等 18893 清源');
  await page.close();
});

test('宿主 token 是函数时 Authorization 仍是字符串（防 401）', async () => {
  const page = await open(true, true);
  const r = await drag(page, await page.evaluate(() => window.__uv(0, 0)), await page.evaluate(() => window.__uv(1, 0)));
  assert.equal(r.started, true);
  const calls = await page.evaluate(() => window.__state.calls);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].auth, 'Bearer secret-token');
  await page.close();
});

test('列内 16 项：翻页条可点，翻过页的卡片仍能拖走（v2.48.1）', async () => {
  const page = await browser.newPage();
  await page.goto(origin, { waitUntil: 'load' });
  await page.waitForFunction(() => window.__tb);
  await page.evaluate(async () => {
    window.__uv = window.__tb.uvOf;
    window.__pageUv = window.__tb.pageUv;
    window.__seedDone = true;
    await window.__tb.boot({});
  });
  const doneCol = 5;
  const tap = (half) => page.evaluate(({ half }) => window.__inst.pick({ uv: window.__pageUv(5, half) }), { half });
  /* 第一页：第 1 项可拖 */
  const firstPage = await page.evaluate(() => window.__uv(5, 0));
  let r = await drag(page, firstPage, await page.evaluate(() => window.__uv(4, 0)));
  assert.equal(r.started, true);
  let calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls[0].body.args.taskId, 't01');

  /* ▼ 一次 → 这一页第 1 张应是第 6 项 */
  assert.equal(await tap('next'), true);
  const secondPage = await page.evaluate(() => window.__uv(5, 0));
  r = await drag(page, secondPage, await page.evaluate(() => window.__uv(4, 0)));
  calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls.length, 2);
  /* 首张 t01 已被拖走，剩余 15 项 → 第二页首张是第 7 项 */
  assert.equal(calls[1].body.args.taskId, 't07', '翻页后首张应为第 7 项');

  /* ▼ 到底后再点不动作（仍是第 11–16 项那一页，首张第 11 项） */
  await tap('next'); await tap('next');
  const lastPage = await page.evaluate(() => window.__uv(5, 0));
  r = await drag(page, lastPage, await page.evaluate(() => window.__uv(4, 0)));
  calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls[calls.length - 1].body.args.taskId, 't13', '最后一页首张是第 13 项（前两张已拖走）');

  /* ▲ 回到上一页 */
  await tap('prev');
  const backPage = await page.evaluate(() => window.__uv(5, 0));
  r = await drag(page, backPage, await page.evaluate(() => window.__uv(4, 0)));
  calls = await page.evaluate(() => window.__state.calls.filter((c) => c.body && c.body.method === 'moveTask'));
  assert.equal(calls[calls.length - 1].body.args.taskId, 't08');
  await page.close();
});

test('按在列空白处不接管（留给宿主拖整块看板）', async () => {
  const page = await open();
  const blank = await page.evaluate(() => window.__uv(4, 9)); /* 待审核列下方的空白 */
  const r = await drag(page, blank, blank);
  assert.equal(r.started, false);
  await page.close();
});
