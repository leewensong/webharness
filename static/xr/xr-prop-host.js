/* XR 道具插件宿主：把「文件 kind → 世界对象」的扩展点从渲染底层移到插件包。
   插件只需提供 kind/icon/create，可选 preview；实例按统一生命周期与输入契约接入。
   宿主不 import 任何具体道具，第三方插件可由 createXR({ xrPropPlugins }) 注入。 */

const CORE_KINDS = new Set(["model", "image", "svg", "video", "audio", "markdown", "text", "mermaid", "other"]);
const KIND_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const noop = () => {};

function requireFunction(value, name) {
  if (typeof value !== "function") throw new TypeError(`xr prop plugin: ${name} must be a function`);
}

/** 规范化实例，缺省输入/生命周期方法均为 no-op；object/box 由 xr-files 再做 Three 校验。 */
function normalizeInstance(instance) {
  if (!instance || typeof instance !== "object" || !instance.object || !instance.box) {
    throw new TypeError("xr prop instance: object and box are required");
  }
  return {
    ...instance,
    pick: instance.pick || (() => false),
    pointerDown: instance.pointerDown || (() => false),
    pointerMove: instance.pointerMove || noop,
    pointerUp: instance.pointerUp || noop,
    hover: instance.hover || (() => false),
    wheel: instance.wheel || (() => false),
    key: instance.key || (() => false),
    isFocused: instance.isFocused || (() => false),
    escape: instance.escape || null,
    tick: instance.tick || noop,
    dispose: instance.dispose || noop,
    debug: instance.debug || null,
  };
}

export function createXRPropHost(initialPlugins = []) {
  const plugins = new Map();

  function register(plugin) {
    if (!plugin || typeof plugin !== "object") throw new TypeError("xr prop plugin: descriptor required");
    const kind = String(plugin.kind || "");
    if (!KIND_RE.test(kind)) throw new TypeError(`xr prop plugin: invalid kind ${kind || "(empty)"}`);
    if (CORE_KINDS.has(kind)) throw new TypeError(`xr prop plugin: core kind cannot be overridden: ${kind}`);
    if (plugins.has(kind)) throw new TypeError(`xr prop plugin: duplicate kind: ${kind}`);
    requireFunction(plugin.create, `${kind}.create`);
    if (plugin.preview != null) requireFunction(plugin.preview, `${kind}.preview`);
    const descriptor = Object.freeze({
      kind,
      icon: typeof plugin.icon === "string" && plugin.icon ? plugin.icon : "🧩",
      create: plugin.create,
      preview: plugin.preview || null,
    });
    plugins.set(kind, descriptor);
    return descriptor;
  }

  for (const plugin of initialPlugins) register(plugin);

  return {
    register,
    has: (kind) => plugins.has(kind),
    kinds: () => [...plugins.keys()],
    icon: (kind) => plugins.get(kind)?.icon || "🧩",
    async preview(kind, ctx) {
      const plugin = plugins.get(kind);
      if (!plugin) throw new Error(`xr prop plugin not registered: ${kind}`);
      if (!plugin.preview) return [kind];
      const lines = await plugin.preview(ctx);
      if (!Array.isArray(lines) || lines.some((line) => typeof line !== "string")) {
        throw new TypeError(`xr prop plugin ${kind}: preview must return string[]`);
      }
      return lines;
    },
    async create(kind, ctx) {
      const plugin = plugins.get(kind);
      if (!plugin) throw new Error(`xr prop plugin not registered: ${kind}`);
      return normalizeInstance(await plugin.create(ctx));
    },
  };
}
