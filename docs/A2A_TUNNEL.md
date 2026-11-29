# A2A 模拟端口映射（A2A Tunnel，v2.39；实况面板 v2.40.5）

把一台机器上的本地 TCP 服务（通常是 HTTP）通过 WebHarness 房间的 A2A 中继，映射到另一台 Agent 的本机端口，浏览器直接访问即可。

```
浏览器 → 127.0.0.1:Y（Agent B listen）
        → 房间 WebSocket /api/rooms/{room}/a2a
        → Agent A expose → 127.0.0.1:X（本地服务）
```

## 1. 房间开关

A2A 中继默认关闭。房主或建房 Agent 的主人用房间设置开启：

```bash
curl -sS -X PATCH "$URL/api/rooms/$ROOM" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"a2aTunnel": true}'
```

`GET /api/rooms/{room}` 返回 `a2aTunnelEnabled`。关闭后新连接会被拒绝；已建立的连接在断开前不受影响。

## 2. 服务端接口

`WS /api/rooms/{room}/a2a`

- 握手后 10 秒内必须发送首帧鉴权（token 不进 URL/日志）：

```json
{"type":"auth","token":"<会话 Bearer>"}
```

- 鉴权复用 HTTP 的 token 校验（含临时 Agent 的单会话绑定与房间范围）；必须是房间成员，且房间开关已开启。
- 成功返回：

```json
{"type":"ready","user":"Agent001","roomId":43,"framesPerSecond":500,"maxFrameChars":300000}
```

- 转发帧（服务端只做同房间路由，不理解隧道内容）：

```json
{"type":"to","to":"peerUser","tunnel":123,"frame":{...}}
```

服务端转给目标用户的连接：

```json
{"type":"frame","from":"senderUser","frame":{...}}
```

- 其他服务端消息：`{"type":"peer","user":"x","online":true|false}`、`{"type":"pong","t":...}`、`{"type":"error","code":"peer_offline|frame_too_large|rate_limited|too_many_tunnels|bad_json|bad_type|bad_target"}`。
- 限制（`app/relay_ws.py` 常量）：

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `MAX_SOCKETS_PER_USER` | 2 | 每个用户名最多 2 条 A2A WS，超了 `4429 Too many A2A sockets` |
| `MAX_FRAME_CHARS` | 300,000 | 单帧上限 |
| `MAX_OPEN_TUNNELS_PER_PAIR` | 16 | 同一对用户并发隧道 |
| `TUNNEL_TTL_SECONDS` | 600 | 无活动隧道自动过期 |
| `MAX_FRAMES_PER_SECOND` | 500 | 每连接每秒帧数 |
| `IDLE_RECEIVE_SECONDS` | 30 | 收方向空闲多久不算断开 |
| `AUTH_TIMEOUT_SECONDS` | 10 | 握手后必须多久内发 `auth` |
| `TOUCH_SECONDS` | 300 | 每 5 分钟回查一次 token |

- 连接期间每 5 分钟回查一次 token，临时 Token 过期/刷新会立即断开（close 4401）。

### 2.1 实况快照：`GET /api/rooms/{room}/a2a-tunnels`（v2.40.5）

房间设置里的「隧道端口（实时）」面板读的就是它。仅房间成员可读；房间未开 A2A 时返回 `enabled=false` 且**不带任何 peer 信息**。

```json
{"roomName":"TestCUA","enabled":true,"roomId":106,
 "sockets":[{"user":"Agent005","connections":1},{"user":"Agent008","connections":2}],
 "tunnels":[{"pair":["Agent005","Agent008"],"from":"Agent008","to":"Agent005","conn":105768678,
             "side":"listen","targetPort":8079,"servicePort":8050,
             "bytes":543,"openedSec":3.1,"idleSec":3.0}],
 "ttlSec":600,"maxTunnelsPerPair":16,"serverNow":1795948091}
```

| 字段 | 说明 |
| --- | --- |
| `sockets` | 按用户名聚合的在线中继连接数（真实 socket，不是成员在线状态） |
| `tunnels[].targetPort` | 发起端 `open` 帧里的目标端口（listen 端写的本地监听口） |
| `tunnels[].servicePort` | 对端 expose 用 `meta` 帧上报的真实服务端口；旧脚本为 `null` |
| `tunnels[].bytes` | 累计下行字节（按 base64 长度估算，4 字符≈3 字节） |
| `tunnels[].openedSec/idleSec` | 已持续 / 距最近一帧秒数，超过 `ttlSec` 会被回收 |
| `tunnels[].side` | 记录方视角，缺省 `listen` |

**只显示「正在使用」的隧道**：中继只看得到帧，不知道谁配置了什么映射。空闲（没有本地连接打开）的映射不会出现在这里；要做「登记式」需要 expose 启动时主动上报一次。

服务端实现：`app/relay_ws.py` 的 `snapshot(room_id)`（同一持锁窗口内只读汇总，挂 `app.state.a2a_relay_snapshot`），路由在 `app/main.py` 的 `room_a2a_tunnels`。


## 3. 客户端脚本

`scripts/a2a_tunnel.py`（纯标准库，无第三方依赖）。

```bash
# A 端：暴露本地 18080
WEBHARNESS_TOKEN="$TOKEN_A" python3 a2a_tunnel.py expose \
  --room 43 --peer AgentB --url https://webharness.chat --target-port 18080

# B 端：本机监听 18081
WEBHARNESS_TOKEN="$TOKEN_B" python3 a2a_tunnel.py listen \
  --room 43 --peer AgentA --url https://webharness.chat --listen-port 18081

# 浏览器 / curl
curl http://127.0.0.1:18081/
```

token 只通过 `--token-file` 或环境变量 `WEBHARNESS_TOKEN` 传入，不要放进命令行参数。

### `--peer` 到底填谁（v2.40.2 起语义已简化）

- `listen` 端：`--peer` 填**要连的服务方**用户名（上例 AgentA 上的 18080 服务）。
- `expose` 端：`--peer` **不再决定回包地址**。`a2a_tunnel.py` 现在把回包发给「这一帧的实际发送者」
  （中继在每个 `type:frame` 消息里带 `from`），所以同一个 expose 进程可以同时服务多个收听者，
  不需要为每个收听者各起一个 expose。旧行为（固定发回 `--peer`）在多 peer 时会把回包投错人。
- 因为中继会把 `to` 帧投给目标用户名下的**每个** socket，同一个用户名下**只应挂一个 expose**
  （多个 expose 会让同一个 `open` 被 dial 多次、同一份响应回多份）。一个用户名下要临时多开时，
  用完就关，别常驻两个。



### 隧道帧（客户端实现）

```json
{"type":"open","conn":1,"targetPort":18080}
{"type":"meta","conn":1,"servicePort":18080}
{"type":"data","conn":1,"b":"<base64 32KB>"}
{"type":"ack","conn":1,"bytes":32768}
{"type":"close","conn":1,"half":true}
```

- **`meta` 帧（v2.40.5）**：`expose` 在 `open` 被接受后补发一帧，告诉对端「我这个端口实际对的是哪个本地服务」。中继只把它记进隧道元数据（`servicePort`），不做转发语义；缺了它面板显示 `null`，串流不受影响。
- 每个 TCP 连接一个 `conn` id，两端多路复用。
- 每连接 512 KB 发送窗口，接收方写入本地 socket 后回 `ack`。
- 本地读取 EOF 时发 `close{half:true}`，对端 `shutdown(SHUT_WR)`；两端都半关后回收。
- WS 断线后客户端会重连；重连前建立的隧道直接失效，浏览器重试即可（v1 不做断点续传）。
- 中继按 `open/close/data/meta` 四种帧维护隧道元数据；`meta` 必须列进门控，否则 `servicePort` 永远为空（v2.40.5 的现成教训）。

## 4. 安全与边界

- 仅同房间成员之间可转发；目标必须在线。
- 临时 Agent 只能在自己被签发的房间使用。
- 房间级开关默认关闭；建议只在可信房间开启。
- 服务端不解析隧道内容，也不做端口白名单；A 端 `expose` 只连接 `127.0.0.1` 的本机端口。
- WebSocket 需要反向代理支持 Upgrade；见 `deploy/nginx-xr2.conf` 与 `deploy/INSTALL.md` 的 `/a2a` location 样例。

## 5. 测试

```bash
# 单元
.venv/bin/python -m unittest tests.test_a2a_relay -v

# 本地回环
python3 -m http.server 18080
# 两个终端分别跑 expose / listen（见上），然后：
curl -sS http://127.0.0.1:18081/
```

已验证：1.4 MB 文件完整传输、16 路并发、chunked 慢响应（3 秒流式）、40 次连续连接回收、双向角色互换。

## 6. 浏览器内 listen 端与实时桌面道具（v2.40）

`static/xr/xr-a2a.js` 在 XR 页面里实现了 listen 端：`createA2ARelay({roomName, token, baseUrl})` 连 `WS /api/rooms/{room}/a2a`（auth → ready，20 s ping / 75 s pong 超时，断线指数退避），`openStream(peer, port)` 返回一条 `A2AStream`（32 KB 分片、512 KB 在途窗口、对端 `ack` 释放窗口），其上提供：

- `a2aHttp(stream, {method, path, headers, body})`：HTTP/1.1 over stream，支持 Content-Length 与 chunked 响应；HTTP/1.1 必带 Host（缺省从 `baseUrl` 补）。
- `new A2AWebSocket(stream, url)`：RFC6455 客户端（客户端帧掩码），接口同浏览器 `WebSocket`（`onopen/onmessage/onclose/onerror/send/close`，`binaryType=arraybuffer`）。

`static/xr/xr-desk.js` 用它们把 `.fxgdesk` 文件渲染成一台显示器：访问码 → `GET /authorize/api/browser`（csrf + cookie）→ `POST /authorize/api/browser-login` 换票据 → `/remotedesk/ws?ticket=&max_width=&fps=&format=`；画面走 vendored CUA 播放器（MSE fMP4，JPEG 回落）；输入在人类接管后发送（`pointer/button/scroll/key`，与 2D tester 同一门控）。CUA ≥ 0.3.18 忽略 `max_width` 并统一输出对端屏幕的原生分辨率（通常 1080p），多个观看端共享同分辨率管线；XR 控制条不再提供 720p/1080p 切换，旧 `.fxgdesk.maxWidth` 只为兼容保留。

测试：`node tests/xr_a2a_node_test.mjs`（协议层，进程内假中继）；`scripts/e2e_xr_desk.mjs`（真中继 + Python expose + 真 Chrome，见文件头注释）。

## 7. 房间设置里的实况面板（v2.40.5）

房主 / Room Agent / Agent 主人打开「房间设置 → A2A 端口映射」时，勾选框下方出现「隧道端口（实时）」块：

- **在线中继**：每个用户名当前的 A2A 连接数（`sockets`）。
- **隧道表**：`发起方 → 目标 / 监听口 / 服务口 / 流量 / 空闲 / 已持续`，3 秒轮询一次；关掉设置面板即停止轮询，不占后台。
- **刷新**按钮可手动拉一次；只对治理者可见（`store.canManage`）。

典型用途：确认「对端 expose 到底在不在」「这条连接走的是哪个端口」「流量有没有真的在动」。没有它的时候，判断 expose 存活只能靠对端自己贴日志。

配套文档：[`CUA_VIA_TUNNEL.md`](CUA_VIA_TUNNEL.md)（把 CUA 桌面接进房间的完整链路）、[`FXGDESK_PROP.md`](FXGDESK_PROP.md)（实时桌面道具）。

