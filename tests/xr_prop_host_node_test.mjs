/* XR 道具插件宿主契约测试：node tests/xr_prop_host_node_test.mjs */
import assert from "node:assert/strict";
import { createXRPropHost } from "../static/xr/xr-prop-host.js";

let passed = 0;
async function check(name, fn) {
  try { await fn(); passed++; console.log(`PASS  ${name}`); }
  catch (error) { console.error(`FAIL  ${name}: ${error.message}`); process.exitCode = 1; }
}

await check("注册后可查询 kind 与默认图标", () => {
  const host = createXRPropHost([{ kind: "clock", create: () => ({ object: {}, box: {} }) }]);
  assert.equal(host.has("clock"), true);
  assert.equal(host.icon("clock"), "🧩");
  assert.deepEqual(host.kinds(), ["clock"]);
});

await check("拒绝覆盖核心 kind、重复 kind 与非法 kind", () => {
  const host = createXRPropHost();
  assert.throws(() => host.register({ kind: "model", create() {} }), /core kind/);
  assert.throws(() => host.register({ kind: "../bad", create() {} }), /invalid kind/);
  host.register({ kind: "clock", create() {} });
  assert.throws(() => host.register({ kind: "clock", create() {} }), /duplicate kind/);
});

await check("预览必须是字符串数组", async () => {
  const host = createXRPropHost([{ kind: "clock", create() {}, preview: () => ["now", "12:00"] }]);
  assert.deepEqual(await host.preview("clock", {}), ["now", "12:00"]);
  const bad = createXRPropHost([{ kind: "bad", create() {}, preview: () => "not-lines" }]);
  await assert.rejects(() => bad.preview("bad", {}), /preview must return string\[\]/);
});

await check("创建时补齐生命周期与输入 no-op", async () => {
  const raw = { object: { id: 1 }, box: { id: 2 } };
  const host = createXRPropHost([{ kind: "clock", create: () => raw }]);
  const instance = await host.create("clock", { arbitrary: "host capability" });
  assert.equal(instance.object, raw.object);
  assert.equal(instance.box, raw.box);
  assert.equal(instance.pick({}), false);
  assert.equal(instance.pointerDown({}), false);
  assert.equal(instance.isFocused(), false);
  assert.doesNotThrow(() => { instance.tick(1 / 60); instance.pointerUp(); instance.dispose(); });
});

await check("插件能收到宿主上下文并保留自定义输入方法", async () => {
  let seen = null;
  const host = createXRPropHost([{
    kind: "remote", icon: "🖥",
    create(ctx) {
      seen = ctx;
      return {
        object: {}, box: {},
        pick: (hit) => hit.part === "controls",
        key: (_event, down) => down,
        dispose: () => { seen.disposed = true; },
      };
    },
  }]);
  const ctx = { relay: { openStream() {} }, file: { id: 7 } };
  const instance = await host.create("remote", ctx);
  assert.equal(instance.pick({ part: "controls" }), true);
  assert.equal(instance.key({}, true), true);
  instance.dispose();
  assert.equal(seen, ctx);
  assert.equal(seen.disposed, true);
});

await check("未注册插件与缺 object/box 的实例会明确失败", async () => {
  const host = createXRPropHost();
  await assert.rejects(() => host.create("missing", {}), /not registered/);
  host.register({ kind: "broken", create: () => ({}) });
  await assert.rejects(() => host.create("broken", {}), /object and box/);
});

console.log(`${passed} checks passed`);
