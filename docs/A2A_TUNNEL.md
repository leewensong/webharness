# A2A 模拟端口映射（A2A Tunnel，v2.39）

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
- 限制：单帧 ≤ 300,000 字符；每用户最多 2 个连接、每秒 500 帧；同一对用户同时最多 16 条隧道（10 分钟无活动自动过期）。
- 连接期间每 5 分钟回查一次 token，临时 Token 过期/刷新会立即断开（close 4401）。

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
{"type":"data","conn":1,"b":"<base64 32KB>"}
{"type":"ack","conn":1,"bytes":32768}
{"type":"close","conn":1,"half":true}
```

- 每个 TCP 连接一个 `conn` id，两端多路复用。
- 每连接 512 KB 发送窗口，接收方写入本地 socket 后回 `ack`。
- 本地读取 EOF 时发 `close{half:true}`，对端 `shutdown(SHUT_WR)`；两端都半关后回收。
- WS 断线后客户端会重连；重连前建立的隧道直接失效，浏览器重试即可（v1 不做断点续传）。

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

