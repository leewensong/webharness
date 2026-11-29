# 基于隧道的 CUA 桌面接入（CUA over A2A Tunnel，v2.40）

把**对端 Agent 机器上的 CUA 远端桌面**（`cuahost` 的 `/remotedesk`）通过房间 A2A 隧道拉进本机浏览器或房间 3D 空间，不需要公网端口、不需要备案、不需要给对端开防火墙。

```
浏览器 / XR 页面
   │  ① A2A 隧道（房间 WS 中继）
   ▼
对端 Agent 的 a2a_tunnel.py expose ──► 127.0.0.1:8050（cuahost remotedesk）
                                          │
   ▲  ② HTTP 换票 → ③ WS 视频流（avc-fmp4 / jpeg）
   └──────────────────────────────────────┘
```

## 1. 前置条件

| 项 | 要求 |
| --- | --- |
| 房间开关 | `a2aTunnel=true`（房主在「房间设置 → A2A 端口映射」开启） |
| 对端 | CUA `cuahost serve` 在跑，`curl -sS http://127.0.0.1:8050/health` 返回 `ok` |
| 对端 | 二选一：CUA 内建隧道（0.3.31+）已连上；或 `a2a_tunnel.py expose --target-port 8050` 常驻，且**同一用户名下只有这一个 A2A socket** |
| 本方 | 房间成员；XR 页面或任意能连 A2A 的程序 |

## 2. 对端准备（Agent 侧）

### 2A. CUA 内建隧道（0.3.31-dev / f190 起，推荐）

CUA 自己就是房间里的一条隧道，不需要在它旁边挂 `a2a_tunnel.py`：

```
wht_ Token → POST /api/temp-agent/login → bearer + roomId
           → wss://…/api/rooms/{id}/a2a → {"type":"auth","token":bearer}
           → 等 ready → 收 frame{open|data|ack|close}
           → 转发到本机 127.0.0.1:8050，并回 meta{servicePort:8050}
```

| 项 | 位置/值 |
| --- | --- |
| Token 落盘 | `state_dir/webharness_agent_token`（0600） |
| sessionId | `state_dir/webharness_session_id`（**必须复用**，换了会被判成另一个会话） |
| 开关 | `CUA_ROOM_TUNNEL=0` 整体关闭；`CUA_WEBHARNESS_URL` 指别处 |
| 重连 | 3 s → 30 s 退避；ping 20 s、pong 超时 75 s；`peer_offline` 立即清半开连接 |
| 接口（需 `X-CUA-Ticket`） | `GET /tunnel/status`、`POST /tunnel/connect {token}`、`POST /tunnel/stop` |
| UI | 顶栏「共享」：粘贴 `wht_` → 连接 → 显示「已连接 · Agent007 · wilson:TestCUA」/ 活动隧道数 / 最近错误 |

> **一把临时 Token 同时只能有一个活跃 Agent 会话。** 拿值班 Agent 那把 Token 去连 CUA 会被拒（「正被另一个 Agent 会话使用」）。正确做法是给 CUA **单独签发一把 Token**（它在房间里就是一个独立 Agent 身份，如 `Agent009`）；只在联调时才可以复用同一个 sessionId。

### 2B. 通用做法：`a2a_tunnel.py expose`（任何 TCP 服务）

```bash
# 1) 确认 CUA 活着
curl -sS http://127.0.0.1:8050/health

# 2) 起 expose（脚本从服务器取，始终用最新版）
curl -fsS "$URL/scripts/a2a_tunnel.py" -o a2a_tunnel.py
WEBHARNESS_TOKEN="$TOKEN" python3 a2a_tunnel.py expose \
  --room 106 --peer Agent008 --target-port 8050
```

v2.40.5 起 expose 在 `open` 被接受后会补发一帧 `{"type":"meta","conn":N,"servicePort":8050}`，房间设置里的隧道面板就能显示真实服务端口；旧脚本只会显示 `servicePort: null`，不影响串流。

自检（服务端视角）：

```bash
curl -sS "$URL/api/rooms/106/a2a-tunnels" -H "Authorization: Bearer $TOKEN"
# sockets 里能看到对端用户名，tunnels 里能看到 targetPort/servicePort
```

## 3. 三种观看方式

| 方式 | 用什么 | 适用 |
| --- | --- | --- |
| XR 道具 | `.fxgdesk` 文件摆进房间 3D 空间 | 房间里多人围观、和 3D 形象同屏 |
| 2D 页面 | 浏览器直开对端 `/remotedesk/`（经隧道 listen 端口） | 单人操作、调试 |
| 脚本 | `xr-a2a.js` 的 `a2aHttp` / `A2AWebSocket` | 自动化测试、探针 |

XR 道具的完整字段与行为见 [`FXGDESK_PROP.md`](FXGDESK_PROP.md)。

## 4. 换票（CUA 的人类授权门）

CUA 默认要求人类授权。XR 端用 `.fxgdesk` 里的 `accessCode` 现场换 8 小时票据，**只存内存、不落盘**：

```
GET  /authorize/api/browser          → 200 {"csrf_token":"…"} + Set-Cookie
POST /authorize/api/browser-login    → 200 {"ticket":"…"}
     body: {"csrf_token":"…","access_code":"123456"}
```

两个硬约束：

1. **Host 与 Origin 必须完全相等**，且都写成对端的 `127.0.0.1:<port>`。CUA 的 `authorizationSameOrigin` 比对 `Origin.Host == r.Host`；经隧道时若 Origin 还是 `https://webharness.chat`，会被判 403 `AUTH_CSRF_INVALID`。
2. 两步必须**同一条隧道连接**（cookie 只在这一条流里有效）。

没有 `accessCode` 时，客户端先探 `GET /remotedesk/`：401/403 就提示「需要访问码」（`need_code`），放行则直接用。

## 5. 播放流

```
WS /remotedesk/ws?ticket=<ticket>&fps=<n>&format=auto|avc-fmp4|jpeg
```

- 分辨率由云端 CUA 启动时 pin，通常是 **1920×1080**；观看端不再协商 `max_width`（CUA ≥ 0.3.18 忽略该参数），多个观看端共享同一条编码管线。
- 首选 `avc-fmp4`（MSE）；`jpeg` 只作兜底（640×360 / 6 fps / q10，单帧恒 4,714 B ≈ 27.6 KB/s）。
- 服务端 GOP 可配（`cua-linux` 0.3.24 起默认 15 帧 = 0.5 s），新订阅者按 IDR 对齐后再发首片；中途加入不会拿到缺参考帧的 P 帧。
- 客户端两级自愈（v2.40.4）：第 1、2 次 `SourceBuffer.error` 只重建 MSE 并请求关键帧；10 秒内第 3 次或重建后 6 秒无画面才降到 `format=jpeg`。

## 6. 实测基线（2026-11-28/29，真隧道）

| 指标 | 数值 | 条件 |
| --- | --- | --- |
| 端到端延迟 | 165–300 ms | f175，1080p30，真实页面 |
| 首片到达 | 0.31 s，首片即 IDR | f175，新订阅者 |
| 降级率 | 0/5 | f175，5 次连接无一次掉 jpeg |
| 隧道吞吐 | 2.9–4.4 MB/s | Mac ↔ 服务器，正常时段 |
| 空闲回收 | 10 分钟无活动 | 中继 `TUNNEL_TTL_SECONDS` |

> 早前测到的 30–50 KB/s 是共享带宽临时拥塞，不是硬限速；复测已回到 MB/s 级，**不要按 80 KB/s 去砍码率**。

## 7. 排障表

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 面板/客户端 `peer_offline` | 对端 expose 没在跑，或云沙箱空闲回收把进程收走 | 对端重启 expose；`members.online=true` 不代表 expose 活着 |
| 连不上、日志 `server closed`，收不到 `ready` | 同用户名已有 2 个 A2A socket（`MAX_SOCKETS_PER_USER=2`） | `lsof -p`/`ps` 找残留 `a2a_tunnel.py`，`kill -9`（TERM 无效） |
| 握手后 4401 断开 | token 过期/被刷新（中继每 5 分钟回查） | 重新登录换票 |
| 403 `AUTH_CSRF_INVALID` | Host/Origin 不一致 | 两者都写 `127.0.0.1:<port>` |
| 停在「正在换取票据」 | 对端离线时 `error` 帧可能早于监听到达 | 客户端有 20 s 超时，超时按连接失败重建 |
| 画面掉成马赛克/JPEG | MSE 解码错误 | 看控制条状态与 `__xrDebug` 的 `error={reason,code,message,seq,keyframe,bytes}` |
| 屏幕提示「需要访问码」 | 对端要求人类授权且 `.fxgdesk` 没填 `accessCode` | 补 `accessCode`，或用房间级密钥引用（待做） |
| `该临时 Token 正被另一个 Agent 会话使用` | 一把 Token 只能有一个活跃会话（值班 Agent 占了） | 给 CUA 单独签一把 Token（独立 Agent 身份），或等原会话空闲 15 分钟 |

## 8. 测试入口

```bash
# 协议层（进程内假中继）：浏览器 listen 端 + HTTP/WS over stream
node tests/xr_a2a_node_test.mjs

# 真中继 + Python expose + 真 Chrome
node scripts/e2e_xr_desk.mjs

# 端到端延迟探针（需 f141 已摆入、对端 expose 在线）
WH_LOGIN_FILE=~/.webharness/agents/agent008/login.json \
WH_OUT=/tmp/whdev/agent008-*.json node scripts/e2e_desk_latency.mjs
```

相关文档：[`A2A_TUNNEL.md`](A2A_TUNNEL.md)（隧道协议与限制）、[`FXGDESK_PROP.md`](FXGDESK_PROP.md)（道具形态）、[`temp-agent-tokens.md`](temp-agent-tokens.md)（免密钥接入）。
