# FXGDesk：基于 CUA 的实时桌面道具

房间里的一台「显示器」，屏幕上是对端 Agent 机器上 CUA 的实时桌面。它不是视频文件，而是**一份 `.fxgdesk` JSON 描述 + 一条 A2A 隧道**：XR 页面自己当隧道 listen 端，把远端桌面流拉下来贴在显示器 mesh 上，人类接管后还能直接操作对端鼠标键盘。

```
.fxgdesk 文件（peer/port/accessCode）
   → 放进房间（kind=desk）→ PUT placement 摆入
   → A2A 隧道 → 对端 CUA /remotedesk → 屏幕纹理（MSE / JPEG）
```

## 1. 文件格式

```json
{"peer": "Agent005", "port": 8050, "accessCode": "123456", "fps": 24, "title": "云沙箱"}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `peer` | ✔ | expose 端在房间里的用户名 |
| `port` | ✔ | 对端 CUA 端口（1–65535，通常 8050） |
| `accessCode` | | 人类授权访问码；现场换 8 小时票据，只存内存 |
| `fps` | | 5–30，缺省 24；**只做待机/兜底显示**，真实帧率以流 `meta` 为准 |
| `title` | | 待机画面上显示的名字，最长 40 字 |
| `maxWidth` | 废弃 | CUA ≥ 0.3.18 忽略（固定输出对端原生分辨率，通常 1080p），只为兼容旧文件保留 |

解析失败（非 JSON、`peer` 空、`port` 越界）时预览面板直接显示「配置有误」，不会摆出一个空壳。

**更简单的方式（v2.40.6）**：文件面板「🧩 系统道具」→ FXGDesk → 选对端 Agent → 「添加到房间」，服务端会校验 peer 是本房间 Agent 并生成文件；等价接口 `POST /api/rooms/{room}/files/from-prop {assetId:"fxgdesk",peer,port,accessCode,title}`，见 [`SYSTEM_PROPS.md`](SYSTEM_PROPS.md)。

手工新建文件：`POST /api/rooms/{room}/files`，`name` 用 `.fxgdesk` 结尾即可（扩展名判 `kind=desk`，按文本类处理，允许 JSON 直写，≤2 MB）。摆入：`PUT .../files/{id}/placement`，同时常驻上限 **3 台**。

## 2. 屏幕与 parts

显示器由三块可拾取区域组成（`userData.mediaPart`）：

| part | 用途 |
| --- | --- |
| `screen` | 桌面画面；接管后可点击/滚轮/拖拽 |
| `controls` | 底部控制条 |
| `navrail` | 安卓导航键竖排条（仅 `shape=android`，见 3.1） |
| `frame` | 外壳，不消费输入 |

待机画面（状态卡）：显示 `peer:port`、连接状态、错误原因。有画面后切到 `VideoTexture`（MSE）或 `CanvasTexture`（JPEG 回落），创建纹理前必须等 `video.videoWidth > 0`。

## 3. 控制条

三个按钮 + 一行状态：

| 按钮 | 行为 |
| --- | --- |
| 连接 / 断开 | 建/断隧道与播放器（断线自动重连，退避 3/5/8/10 s 四档） |
| 接管鼠标 / 交回控制 | 向 CUA 请求人类接管；**只有接管成功后**点击屏幕才会转发输入 |
| 键盘 | 键盘聚焦开关；聚焦后按键转发，Esc 退出焦点 |

状态行：`1920×1080 · 30fps · avc1.42001F · ≈180ms`。

### 3.1 安卓导航键（v2.51.0）

`shape=android`（576×1280 手机屏）时，机身右侧多出一条竖排按钮，排法照模拟器（Android Emulator）右侧工具栏：

| 按钮 | keycode | 行为 |
| --- | --- | --- |
| 电源 | 26 | `KEYCODE_POWER`：亮/灭屏 |
| 音量+ / 音量− | 24 / 25 | 音量键 |
| 返回 | 4 | `KEYCODE_BACK` |
| 主屏 | 3 | `KEYCODE_HOME` |
| 任务 | 187 | `KEYCODE_APP_SWITCH` |

走 CUA 宿主早已支持的 `{type:"android_key", keycode}`（`cua-live-desktop.js: sendAndroidKey`）。门控和其他输入一致：未连接 → 提示先连接；只读道具 → 拒绝；未接管 → 自动帮你请求接管并提示「再点一次即发送」。竖排条不占屏幕、不进机身：位置由 `deskNavMetrics()`（`xr-desk-shape.js`）给出，单测锁住「左沿不压机身、上下不越界」。

![安卓桌面道具右侧导航键](img/android-navrail-2.51.0.png)

延迟估算（v2.40.3）：用帧头 `epoch_ms` 与本机墙钟算 `raw`，减去滑窗 40 帧估出的两端时钟差 `skewMs`，再加播放缓冲 `ahead`：

```
ms = max(0, nowWall - epochMs - skewMs) + bufferedAhead * 1000
```

画面停滞超过 3 秒或两端时钟差超过 ±30 秒时不显示数字（避免误导）。

## 4. 输入转发

- 只有 `isControlling()` 为真时 `pick/pointerDown` 才消费事件；否则点击只会选中道具（可拖动摆位）。
- 转发量：`pointer`（归一化坐标）、`button`（左/中/右）、`wheel`、`key`（code + down）；与 2D tester 同一套门控。
- 接管是**独占**的：CUA 侧裁决，以服务端广播的 `control_enabled` 为准（`meta`/`collab` 帧都会回）；客户端点按钮只做乐观提示，最终以广播状态为准。

## 5. 多观看端

同一台 CUA 的多个观看者共享同一条编码管线（分辨率/fps 由 CUA 启动时 pin）。每个观看者各自换票、各自一条 `remotedesk/ws` 订阅；服务端对新订阅者做 IDR 对齐（最多等 0.5 s），不会因为中途加入而黑屏。

注意：每个观看者都会在房间里占用一个 A2A socket，`MAX_SOCKETS_PER_USER=2` 是按**用户名**算的——所以对端 expose 必须专用身份，别和别的隧道挤在同一个用户名下。

## 6. 与 CUA 侧的契约

| 环节 | 接口 |
| --- | --- |
| 探活 | `GET /health` |
| 换票 | `GET /authorize/api/browser` → `POST /authorize/api/browser-login`（Host=Origin=`127.0.0.1:<port>`，同一条隧道） |
| 串流 | `WS /remotedesk/ws?ticket=&fps=&format=avc-fmp4|jpeg` |
| 输入 | 上述 WS 上的二进制帧（vendored 播放器负责编码） |

完整链路与排障见 [`CUA_VIA_TUNNEL.md`](CUA_VIA_TUNNEL.md)。

## 7. 实现位置

| 文件 | 职责 |
| --- | --- |
| `static/xr/xr-desk-plugin.js` | 适配成 XR 道具插件（`kind="desk"`、🖥），`pick/pointer/key/tick/dispose` |
| `static/xr/xr-desk.js` | 显示器几何、状态卡、控制条、换票、重连、输入映射、延迟估算 |
| `static/xr/cua-live-desktop.js` | CUA 播放器 vendored 副本（真源在 CUA 仓库 `cua-core/webtester/assets/live-desktop.js`） |
| `static/xr/xr-a2a.js` | 浏览器 listen 端：`openStream` / `a2aHttp` / `A2AWebSocket` |

## 8. 排障

| 现象 | 处理 |
| --- | --- |
| 屏幕写 `peer_offline` | 对端 expose 不在线；`GET /api/rooms/{room}/a2a-tunnels` 看 sockets 是否为空 |
| 一直「正在换取票据」 | 20 s 超时后自动重建；多为对端 CUA 没起或 accessCode 错 |
| 「需要访问码」 | `.fxgdesk` 没填 `accessCode`，对端又是授权模式 |
| 卡在待机卡不动 | 看 `__xrDebug.files()._dbg.desks()[0].state`，`connected=false` 说明隧道没通 |
| 画面糊/掉帧 | 降到 `format=jpeg` 了（640×360/6fps）；看 `error.keyframe/bytes` 判断是不是解码问题 |

## 9. 测试

```bash
node tests/xr_a2a_node_test.mjs        # 隧道 + HTTP/WS over stream 协议层
node scripts/e2e_xr_desk.mjs           # 真中继 + Python expose + 真 Chrome
node scripts/e2e_desk_latency.mjs      # 端到端延迟（读 __whLatency）
```
