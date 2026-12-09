import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PBKDF2_ITERATIONS = 210_000
TOKEN_TTL_SECONDS = 7 * 24 * 3600
TUNNEL_TOKEN_TTL_SECONDS = 3600
CHALLENGE_TTL_MINUTES = 5
# 允许部署时指向别处（frps 鉴权插件也复用同一份 token 密钥）。
SECRET_PATH = Path(
    os.environ.get(
        "WEBHARNESS_SECRET_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "secret.key"),
    )
)


def _load_secret() -> bytes:
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SECRET_PATH.exists():
        try:
            os.chmod(SECRET_PATH, 0o600)
        except OSError:
            pass
        return SECRET_PATH.read_bytes()
    secret = secrets.token_bytes(32)
    fd = os.open(str(SECRET_PATH), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret)
    finally:
        os.close(fd)
    return secret


SECRET = _load_secret()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, digest = stored.split("$", 3)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        int(iterations),
    ).hex()
    return hmac.compare_digest(candidate, digest)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def create_token(
    user_id: int,
    username: str,
    kind: str = "human",
    token_epoch: int = 0,
    *,
    ttl_seconds: int | None = None,
    extra: dict | None = None,
) -> str:
    payload = {
        "uid": user_id,
        "username": username,
        "kind": kind,
        "epoch": int(token_epoch),
        "exp": int(time.time()) + (TOKEN_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)),
    }
    if extra:
        payload.update(extra)
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = _b64encode(hmac.new(SECRET, body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{signature}"


def _verified_payload(token: str) -> dict | None:
    try:
        body, signature = token.split(".", 1)
    except ValueError:
        return None
    expected = _b64encode(hmac.new(SECRET, body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64decode(body))
    except (json.JSONDecodeError, ValueError):
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    return payload


def parse_token(token: str) -> dict | None:
    payload = _verified_payload(token)
    if payload is None:
        return None
    if "uid" not in payload or "username" not in payload:
        return None
    result = {
        "id": int(payload["uid"]),
        "username": str(payload["username"]),
        "kind": payload.get("kind", "human"),
        "epoch": int(payload.get("epoch", 0)),
        "exp": int(payload.get("exp", 0)),
    }
    # 临时 Agent Token 会话：绑定到签发它的 room_agent_tokens 行与房间。
    if payload.get("tempTokenId") is not None:
        result["tempTokenId"] = int(payload["tempTokenId"])
    if payload.get("tempRoomId") is not None:
        result["tempRoomId"] = int(payload["tempRoomId"])
    if payload.get("tempSessionId") is not None:
        result["tempSessionId"] = str(payload["tempSessionId"])
    return result


def create_tunnel_token(
    user_id: int,
    username: str,
    token_epoch: int = 0,
    *,
    ttl_seconds: int | None = None,
) -> str:
    """frps 鉴权插件校验的短时隧道 token：绑定子域名与 Agent 身份。"""
    return create_token(
        user_id,
        username,
        "agent",
        token_epoch,
        ttl_seconds=TUNNEL_TOKEN_TTL_SECONDS if ttl_seconds is None else ttl_seconds,
        extra={"typ": "tunnel", "tun": username},
    )


def verify_tunnel_token(token: str) -> dict | None:
    payload = _verified_payload(token)
    if payload is None or payload.get("typ") != "tunnel":
        return None
    if "uid" not in payload or "tun" not in payload:
        return None
    return payload


def normalize_agent_public_key(text: str) -> str:
    """解析 PEM 或 OpenSSH Ed25519 公钥，规范化为 PEM 存储。"""
    raw = text.strip().replace("\r\n", "\n")
    try:
        if raw.startswith("ssh-"):
            key = serialization.load_ssh_public_key(raw.encode("utf-8"))
        else:
            key = serialization.load_pem_public_key(raw.encode("utf-8"))
    except ValueError as exc:
        raise ValueError(
            "公钥格式无效。请粘贴 PEM（-----BEGIN PUBLIC KEY-----）或 ssh-ed25519 开头的公钥"
        ) from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("公钥必须是 Ed25519（openssl genpkey -algorithm ed25519）")
    return key.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def verify_agent_signature(public_pem: str, message: str, signature_b64: str) -> bool:
    try:
        key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
        if not isinstance(key, Ed25519PublicKey):
            return False
        signature = base64.b64decode(signature_b64)
        key.verify(signature, message.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError):
        return False
