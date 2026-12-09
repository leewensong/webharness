"""自定义子域名隧道：共享常量、命名规则与 frps HTTP Plugin 鉴权。

控制面（webharness）与独立的 frps 鉴权插件共用本模块，避免两侧规则漂移。
"""

import re

from . import auth

TUNNEL_CANONICAL_ZONE = "webharness.chat"
TUNNEL_ZONES = ("webharness.chat", "xr2.chat")
# SDK 的 frpc 控制通道：走 nginx 443 的 WebSocket，不额外开放端口。
TUNNEL_CONTROL_HOST = "frp.webharness.chat"
TUNNEL_CONTROL_PORT = 443
TUNNEL_CONTROL_PATH = "/~!frp"
TUNNEL_TOKEN_TTL_SECONDS = auth.TUNNEL_TOKEN_TTL_SECONDS
TUNNEL_INVITE_DEFAULT_MINUTES = 24 * 60
TUNNEL_INVITE_MAX_MINUTES = 24 * 60
TUNNEL_MAX_PER_USER = 20

# DNS label：2–32 位、小写字母/数字/连字符，首尾不能是连字符。
# 比账号名（NAME_PATTERN）更严格：下划线、点、大写都不允许。
TUNNEL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
TUNNEL_RESERVED = frozenset(
    {
        "www", "m", "gw", "api", "admin", "frp", "mail", "smtp", "ftp",
        "ns", "ns1", "ns2", "dns", "root", "localhost", "webharness", "xr2",
        "threshold", "copyto", "desk", "fxgdesk", "static", "cdn", "status",
        "staging", "test", "dev", "uploads", "auth", "login",
    }
)


def normalize_name(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower()


def name_error(name: str) -> str | None:
    if not TUNNEL_NAME_RE.fullmatch(name):
        return "子域名只能使用小写字母、数字和连字符，2–32 位，且不能以连字符开头或结尾"
    if name.startswith("xn--"):
        return "该子域名已保留"
    if name in TUNNEL_RESERVED:
        return "该子域名已保留"
    return None


def hosts(name: str) -> list[str]:
    return [f"{name}.{zone}" for zone in TUNNEL_ZONES]


def _reject(reason: str) -> dict:
    return {"reject": True, "reject_reason": reason}


def _content_values(content: dict, *keys: str):
    for key in keys:
        value = content.get(key)
        if value is not None:
            return value
    return None


def evaluate_plugin_request(body: dict) -> dict:
    """frps HTTP Plugin 的纯函数入口；返回 frps 约定的 allow / reject 结构。"""
    op = str(body.get("op") or "")
    content = body.get("content") or {}
    if not isinstance(content, dict):
        return _reject("invalid plugin request")

    if op == "Login":
        user = normalize_name(_content_values(content, "user"))
        metas = _content_values(content, "metas", "metadatas") or {}
        token = ""
        if isinstance(metas, dict):
            token = str(metas.get("token") or metas.get("authorization") or "")
        if not user or not token:
            return _reject("tunnel token missing")
        payload = auth.verify_tunnel_token(token)
        if (
            not payload
            or str(payload.get("tun")) != user
            or str(payload.get("username")) != user
        ):
            return _reject("invalid tunnel token")
        if name_error(user) is not None:
            return _reject("subdomain not allowed")
        return {"reject": False, "unchange": True}

    if op == "NewProxy":
        # v0.71 的 NewProxy 里 content.user 是对象：{user, metas, run_id}；
        # 更早版本可能是字符串。两种都接受，但能拿到 token 时必须复核。
        raw_user = _content_values(content, "user")
        metas = {}
        if isinstance(raw_user, dict):
            user = normalize_name(raw_user.get("user"))
            metas = raw_user.get("metas") or {}
        else:
            user = normalize_name(raw_user)
            metas = _content_values(content, "metas", "metadatas") or {}
        if not user or name_error(user) is not None:
            return _reject("subdomain not allowed")
        token = str(metas.get("token") or metas.get("authorization") or "") if isinstance(metas, dict) else ""
        if token:
            payload = auth.verify_tunnel_token(token)
            if (
                not payload
                or str(payload.get("tun")) != user
                or str(payload.get("username")) != user
            ):
                return _reject("invalid tunnel token")
        proxy_type = str(_content_values(content, "proxy_type", "proxyType") or "")
        if proxy_type != "http":
            return _reject("only http proxies are allowed")
        domains = _content_values(content, "custom_domains", "customDomains") or []
        if isinstance(domains, str):
            domains = [domains]
        allowed = {host.lower() for host in hosts(user)}
        if not domains or any(str(domain).lower() not in allowed for domain in domains):
            return _reject("custom domain does not belong to this tunnel")
        return {"reject": False, "unchange": True}

    return {"reject": False, "unchange": True}
