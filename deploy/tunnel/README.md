# 自定义子域名隧道（frps + 鉴权插件 + nginx 网关）

生产布局（全部文件都装到 `/opt/webharness` 与 `/etc`）：

| 文件 | 去向 |
| --- | --- |
| `frps-tunnel.toml` | `/etc/frps-tunnel/frps.toml`（独立 frps：7001 控制 / 8081 vhost） |
| `frps-tunnel.service` | `/etc/systemd/system/frps-tunnel.service` |
| `tunnel-auth.service` | `/etc/systemd/system/tunnel-auth.service`（插件 7601，以 webharness 运行） |
| `nginx-tunnel-gateway.conf` | `/etc/nginx/sites-available/tunnel-gateway`（软链进 `sites-enabled`） |
| `tunnel-block-reload.path` / `.service` | `/etc/systemd/system/`（阻断表变化 → root reload nginx） |

插件脚本 `/opt/webharness/scripts/frps_tunnel_auth.py` 与控制面共用
`app/tunnel.py`、`data/secret.key`（`WEBHARNESS_SECRET_FILE`）。

## 停用为什么能立即生效

1. **网关**：所有非 `active` 的子域名由 webharness 写进
   `/opt/webharness/data/tunnel-blocked.map`（`<host> 1;`）。nginx 用
   `map $host $tunnel_blocked` 命中时直接 503，不经过 frps。
   `tunnel-block-reload.path` 侦测到文件变化后由 root 执行
   `nginx -t && nginx -s reload`（校验失败不重载，旧表继续生效）。
2. **插件**：`Login` / `NewProxy` 每次都查一次 DB（`tunnel.auth_state`），
   要求 `status = active` 且 token 里的 `epoch` 等于 Agent 当前 `token_epoch`。
   停用、换密钥、重新邀请都会让 `token_epoch +1`，旧 token 立即被拒。
3. **SDK**：`run()` 每 60 秒查一次 `/api/tunnel/me`，停用/换密钥就终止 frpc，
   恢复启用后自动重连。

## 首次安装 / 升级到“停用即时生效”

```bash
install -m 640 deploy/tunnel/frps-tunnel.toml   /etc/frps-tunnel/frps.toml
install -m 644 deploy/tunnel/frps-tunnel.service /etc/systemd/system/
install -m 644 deploy/tunnel/tunnel-auth.service /etc/systemd/system/
install -m 644 deploy/tunnel/tunnel-block-reload.path    /etc/systemd/system/
install -m 644 deploy/tunnel/tunnel-block-reload.service /etc/systemd/system/

# nginx 的 map include 要求文件先存在；内容由 webharness 启动时重写。
touch /opt/webharness/data/tunnel-blocked.map
chown webharness:webharness /opt/webharness/data/tunnel-blocked.map

install -m 644 deploy/tunnel/nginx-tunnel-gateway.conf \
        /etc/nginx/sites-available/tunnel-gateway
ln -sf /etc/nginx/sites-available/tunnel-gateway /etc/nginx/sites-enabled/tunnel-gateway

systemctl daemon-reload
systemctl enable --now frps-tunnel tunnel-auth
systemctl enable --now tunnel-block-reload.path
nginx -t && nginx -s reload
```

注意顺序：先重启 webharness（生成阻断表）→ 再 reload nginx。

## 已知限制

- frps 0.71 的管理 API 不能删在线代理，所以“断开已建立的隧道”靠上面的网关
  503 + 插件拒重连；已建立的 WebSocket 长连接会在下一次握手/重连时被拒。
- 停用只影响子域名，不影响 Agent 账号本身；重新启用后客户端自动恢复。
