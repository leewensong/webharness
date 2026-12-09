"""自定义子域名隧道：共享常量、命名规则与 frps HTTP Plugin 鉴权。

控制面（webharness）与独立的 frps 鉴权插件共用本模块，避免两侧规则漂移。
"""

import os
import re
from pathlib import Path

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


# ---------- 鉴权状态（frps 插件与控制面共用） ----------

def auth_state(name: str) -> dict | None:
    """子域名当前的鉴权状态；插件每次 Login/NewProxy 都查一次，停用立即生效。"""
    from . import db

    with db.get_db() as conn:
        row = conn.execute(
            """
            SELECT t.status, t.agent_user_id, u.token_epoch
            FROM tunnel_names t
            LEFT JOIN users u ON u.id = t.agent_user_id
            WHERE t.name = ? COLLATE NOCASE
            """,
            (name,),
        ).fetchone()
    if row is None:
        return None
    return {
        "status": row["status"],
        "agentUserId": row["agent_user_id"],
        "epoch": int(row["token_epoch"] or 0),
    }


def _state_rejection(payload: dict | None, user: str, lookup) -> str | None:
    if lookup is None:
        return None
    try:
        state = lookup(user)
    except Exception:
        return "tunnel state unavailable"
    if not state:
        return "subdomain not registered"
    if state.get("status") != "active":
        return "tunnel disabled"
    if payload is None:
        return None
    if state.get("agentUserId") is None or int(payload.get("uid") or 0) != int(state["agentUserId"]):
        return "tunnel token revoked"
    if int(payload.get("epoch") or 0) != int(state.get("epoch") or 0):
        return "tunnel token revoked"
    return None


# ---------- 网关阻断表 ----------
# 停用/待激活的子域名写进 nginx 的 map 文件，网关直接 503；
# 这样即使 frpc 还连着 frps，公网流量也会立刻断掉（不依赖 frps 运行时删代理）。
TUNNEL_BLOCK_FILE_ENV = "WEBHARNESS_TUNNEL_BLOCK_FILE"


def block_file_path() -> Path:
    override = os.environ.get(TUNNEL_BLOCK_FILE_ENV)
    if override:
        return Path(override)
    from . import db

    return db.DATA_DIR / "tunnel-blocked.map"


def _blocked_names(conn) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM tunnel_names WHERE status <> 'active' ORDER BY name"
    ).fetchall()
    return [row["name"] for row in rows]


def render_block_map(names: list[str]) -> str:
    lines = ["# 由 webharness 自动生成：非 active 的隧道子域名在网关直接 503。"]
    for name in names:
        for host in hosts(name):
            lines.append(f"{host} 1;")
    return "\n".join(lines) + "\n"


def write_block_map(conn=None) -> Path:
    """把当前非 active 的子域名同步到 nginx map 文件（原子替换）。"""
    if conn is None:
        from . import db

        with db.get_db() as own:
            names = _blocked_names(own)
    else:
        names = _blocked_names(conn)
    path = block_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(render_block_map(names), "utf-8")
    os.replace(tmp, path)
    return path


def _reject(reason: str) -> dict:
    return {"reject": True, "reject_reason": reason}


def _content_values(content: dict, *keys: str):
    for key in keys:
        value = content.get(key)
        if value is not None:
            return value
    return None


def evaluate_plugin_request(body: dict, lookup=None) -> dict:
    """frps HTTP Plugin 的纯函数入口；返回 frps 约定的 allow / reject 结构。

    lookup(name) 返回 auth_state() 的结果；传 None 时只做签名校验（单测用）。
    """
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
        revoked = _state_rejection(payload, user, lookup)
        if revoked:
            return _reject(revoked)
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
        payload = None
        if token:
            payload = auth.verify_tunnel_token(token)
            if (
                not payload
                or str(payload.get("tun")) != user
                or str(payload.get("username")) != user
            ):
                return _reject("invalid tunnel token")
        revoked = _state_rejection(payload, user, lookup)
        if revoked:
            return _reject(revoked)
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
