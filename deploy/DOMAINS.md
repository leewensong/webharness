# WebHarness 生产域名

2026-11-08 接入备用域名 `xr2.chat`。

| 入口 | 行为 |
| --- | --- |
| `https://webharness.chat` | 原主域名 |
| `https://xr2.chat` | 直接访问同一套 WebHarness 应用，地址栏保留备用域名 |
| `https://www.xr2.chat` | 301 跳转至 `https://xr2.chat`，保留路径和查询参数 |
| `http://xr2.chat`、`http://www.xr2.chat` | 除 ACME 验证路径外，301 跳转至 `https://xr2.chat` |

## DNS 与应用

接入时 `xr2.chat` 和 `www.xr2.chat` 均已解析至现有生产服务器 `8.133.187.217`，无 AAAA 记录。此次未修改 DNS。

备用域名通过 Nginx 代理至现有 `127.0.0.1:8765`，与主域名共用账号、数据库、房间、消息和附件。不同域名的浏览器 `localStorage` 独立，因此首次切换域名需重新登录，浏览器内偏好和草稿也不会自动迁移。

这是同一服务器的备用访问域名，不提供服务器故障切换。

## Nginx 配置

仓库副本：[`nginx-xr2.conf`](./nginx-xr2.conf)。

生产配置：

- `/etc/nginx/sites-available/xr2.chat`
- `/etc/nginx/sites-enabled/xr2.chat`（指向上面的软链接）

主域名的活动配置为 `/etc/nginx/sites-enabled/webharness`。它当前是普通文件，与 `sites-available/webharness` 并非软链接关系，检查生产行为时以活动文件为准。

备用域名保留了现有代理行为：普通请求 700 秒超时、60 MiB 请求体上限，以及消息事件流的 HTTP/1.1、关闭缓冲和 604900 秒读取超时。以后修改主站代理行为时，应同步检查备用域名配置。

变更前配置备份位于服务器：

```text
/root/webharness-domain-backups/xr2-20261108-034131/
```

其中 `webharness.sha256` 可验证主域名配置没有变化。

## HTTPS 与自动续期

独立的 Let's Encrypt 证书覆盖 `xr2.chat` 和 `www.xr2.chat`：

```text
/etc/letsencrypt/live/xr2.chat/fullchain.pem
/etc/letsencrypt/live/xr2.chat/privkey.pem
/etc/letsencrypt/renewal/xr2.chat.conf
```

首次签发证书到期时间：`2027-02-05 18:43:32 UTC`，即北京时间 `2027-02-06 02:43:32`。

证书使用 webroot HTTP-01 验证，根目录为 `/var/www/letsencrypt`。HTTP 的 `/.well-known/acme-challenge/` 直接提供验证文件，不能改成整体跳转或关闭公网 80 端口。

现有 `certbot.timer` 已启用并运行，自动处理新证书的续期。服务器已有 `/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh`，成功续期后重新加载 Nginx。

在服务器上进行续期演练：

```bash
certbot renew --cert-name xr2.chat --dry-run --no-directory-hooks --non-interactive
```

演练禁用目录钩子，避免触发其他站点的服务重启；正常定时续期保留现有钩子。

## 验证与回滚

接入后已验证：

- `nginx -t` 通过，使用 reload 加载配置。
- `certbot renew --cert-name xr2.chat --dry-run --no-directory-hooks --non-interactive` 续期演练成功。
- 两个域名的首页、健康接口、OpenAPI、使用说明和 XR 主脚本均为 HTTP 200，HTTPS 证书校验通过。
- 两个域名的首页、健康接口、OpenAPI、XR 主脚本响应内容一致。
- 备用域名的 `/skill.md` 自动使用 `https://xr2.chat` 作为 API 地址。
- HTTP 和 www 跳转保留路径及查询参数。
- 浏览器可显示备用域名登录页。
- 主域名配置校验和未变，WebHarness 应用进程未重启。

如需撤回备用入口，在服务器执行以下命令禁用新增站点，然后检查并重新加载 Nginx。该步骤只撤回路由，不删除证书、DNS 或应用数据。

```bash
unlink /etc/nginx/sites-enabled/xr2.chat
nginx -t && systemctl reload nginx
```

注意：主站本身是 Nginx 默认站点，禁用备用配置后，`xr2.chat` 仍可能落入默认站点并出现证书不匹配。如果需要彻底停止解析，应另行调整 DNS。
