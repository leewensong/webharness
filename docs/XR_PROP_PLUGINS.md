# XR 道具插件契约

XR 文件摆放层只负责通用位姿、射线、拖拽、滚轮、键盘焦点和销毁；具体渲染与网络逻辑放在插件包。新增插件无需修改 `xr-files.js` 或 `xr-main.js` 的事件路由。

房间侧的能力（哪些 kind 能摆、分组上限、摆放 API、`world` 字段）见 [`ROOM_PROPS.md`](ROOM_PROPS.md)；内置的实时桌面插件见 [`FXGDESK_PROP.md`](FXGDESK_PROP.md)。

## 注入

内置 FXGDesk 通过 `fxgDeskPropPlugin` 注册。第三方插件由 `createXR` 的组合入口注入：

```js
await createXR({
  // ...现有上下文
  xrPropPlugins: [myPropPlugin],
});
```

## 描述符

```js
const myPropPlugin = {
  kind: "myprop",             // 与服务端文件 kind 一致；不能覆盖核心 kind
  icon: "🧩",
  async preview({ file, fetchText, fetchBlob, t, tf }) {
    return ["显示在文件预览面板的文本行"]; // 可选；不得在此建立长连接
  },
  async create(ctx) {
    return {
      object: threeObject,     // 必填，THREE.Object3D
      box: localBox,           // 必填，未居中的本地 THREE.Box3
      pick(hit) { return false; },
      pointerDown(hit) { return false; },
      pointerMove(hit, state) {},
      pointerUp(hit, state) {},
      hover(hit) { return false; },
      wheel(hit, deltaY) { return false; },
      key(event, down) { return false; },
      isFocused() { return false; },
      escape() { return false; },
      tick(dt) {},
      dispose() {},
      debug() { return {}; },  // 可选，只用于 __xrDebug
    };
  },
};
```

`create(ctx)` 收到 `file / fetchText / fetchBlob / token / relay / t / tf / hud / camera / isPresenting / onStatus`。`relay` 是宿主能力，插件自行决定是否使用 A2A；只有调用 `relay.openStream(peer, port)` 才会建立中继连接。

## 输入语义

- `hit = { fileId, part, uv }`：`part` 来自命中 mesh 的 `userData.mediaPart`，`uv` 来自 Three 射线交点。
- `pick` 返回 `true` 表示消费点击，不进入摆放调整。
- `pointerDown` 返回非 `false`、非 `null` 的状态对象即开始插件拖拽；该状态原样传给 `pointerMove/pointerUp`。
- `hover/wheel/key` 返回 `true` 表示事件已消费。
- 只有 `isFocused()` 为真的实例接收键盘事件；`escape()` 应先清理插件焦点，再允许全局 Esc 退出 3D。
- 所有输入方法均可省略，宿主会补成安全的 no-op。

## 生命周期约束

- `preview` 只生成摘要，不创建世界资源。
- `create` 只在文件摆入房间后调用；文件内容更新会销毁旧实例并重建。
- 异步创建期间若文件被收起，宿主会立即调用新实例的 `dispose`，旧回调不得复活对象。
- `dispose` 必须停止网络、定时器、媒体与 DOM 监听，并释放插件持有的 GPU 资源。
- 未注册、重复注册、覆盖核心 kind、缺少 `object/box` 都会明确失败，不会静默渲染空对象。

契约测试：`node tests/xr_prop_host_node_test.mjs`。
