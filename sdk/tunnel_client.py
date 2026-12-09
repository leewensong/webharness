"""WebHarness 自定义子域名隧道 SDK。

面向 CUA / FXGDesk 等客户端：

    client = TunnelClient()
    client.enroll(invite_token)          # 首次：生成 Ed25519 密钥并注册公钥
    client.login()                       # 之后：challenge-response 登录
    info = client.tunnel_token()         # 取短期 frp token + 控制通道信息
    client.run(local_port=8080)          # 托管 frpc，把本机 127.0.0.1:8080 映射到 <name>.webharness.chat

只依赖标准库 + cryptography；frpc 二进制由调用方提供（默认在 PATH 里找 `frpc`）。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

DEFAULT_SERVER = "https://webharness.chat"
DEFAULT_DIR = Path.home() / ".webharness" / "tunnel"
# frpc 的 token 只用于 Login；提前 5 分钟换一次，避免重连时 token 过期。
TOKEN_REFRESH_MARGIN_SECONDS = 300
# 运行期间定期问一次控制面，停用/换密钥后能在 1 分钟内自己断开并等待恢复。
STATUS_CHECK_SECONDS = 60


class TunnelError(RuntimeError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class TunnelClient:
    def __init__(
        self,
        server: str = DEFAULT_SERVER,
        identity_dir: str | os.PathLike[str] | None = None,
        timeout: float = 30.0,
    ):
        self.server = (server or DEFAULT_SERVER).rstrip("/")
        self.identity_dir = Path(identity_dir or DEFAULT_DIR).expanduser()
        self.timeout = timeout
        self._token: str | None = None

    # ---------- HTTP ----------

    def _request(self, method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(self.server + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                detail = json.loads(raw).get("detail")
            except (ValueError, AttributeError):
                detail = raw.decode("utf-8", "replace")[:300]
            raise TunnelError(f"{exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise TunnelError(f"无法连接 {self.server}: {exc.reason}") from exc
        return json.loads(raw) if raw else {}

    # ---------- 本地身份 ----------

    @property
    def _identity_path(self) -> Path:
        return self.identity_dir / "identity.json"

    def _load_identity(self) -> dict:
        try:
            data = json.loads(self._identity_path.read_text("utf-8"))
        except FileNotFoundError as exc:
            raise TunnelError(f"未找到身份文件 {self._identity_path}，请先 enroll") from exc
        except ValueError as exc:
            raise TunnelError(f"身份文件损坏：{self._identity_path}") from exc
        if not data.get("name") or not data.get("key"):
            raise TunnelError(f"身份文件缺少 name/key：{self._identity_path}")
        return data

    def _save_identity(self, name: str, key_path: Path) -> None:
        self.identity_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.identity_dir, 0o700)
        except OSError:
            pass
        data = {"server": self.server, "name": name, "key": str(key_path)}
        tmp = self._identity_path.with_name("identity.json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._identity_path)

    def _save_key(self, name: str, key: Ed25519PrivateKey) -> Path:
        self.identity_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.identity_dir, 0o700)
        except OSError:
            pass
        key_path = self.identity_dir / f"{name}.key"
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        tmp = key_path.with_name(key_path.name + ".tmp")
        tmp.write_bytes(pem)
        os.chmod(tmp, 0o600)
        os.replace(tmp, key_path)
        return key_path

    def _load_key(self) -> Ed25519PrivateKey:
        identity = self._load_identity()
        path = self.identity_dir / identity["key"]
        try:
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (FileNotFoundError, ValueError) as exc:
            raise TunnelError(f"私钥读取失败：{path}") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise TunnelError(f"私钥不是 Ed25519：{path}")
        return key

    # ---------- 控制面 ----------

    def enroll(self, invite_token: str) -> dict:
        key = Ed25519PrivateKey.generate()
        public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        payload = self._request(
            "POST", "/api/tunnel/enroll",
            {"token": invite_token.strip(), "publicKey": public_pem},
        )
        name = str(payload["username"])
        key_path = self._save_key(name, key)
        self._save_identity(name, key_path)
        self._token = payload.get("token")
        return payload

    def login(self) -> dict:
        identity = self._load_identity()
        name = str(identity["name"])
        key = self._load_key()
        challenge = self._request("POST", "/api/agent-auth/challenge", {"username": name})
        nonce = challenge["nonce"]
        signature = _b64(key.sign(nonce.encode("utf-8")))
        payload = self._request(
            "POST", "/api/agent-auth/login",
            {"username": name, "signature": signature},
        )
        self._token = payload["token"]
        return payload

    def tunnel_token(self) -> dict:
        if not self._token:
            self.login()
        return self._request("POST", "/api/tunnel/token", token=self._token)

    def status(self) -> dict:
        if not self._token:
            self.login()
        return self._request("GET", "/api/tunnel/me", token=self._token)

    def _ensure_active(self) -> None:
        """停用或换了密钥就别再挂着：终止 frpc，交给外层退避重试。"""
        try:
            state = self._request("GET", "/api/tunnel/me", token=self._token)
        except TunnelError as exc:
            if str(exc).startswith(("401", "403")):
                raise TunnelError("隧道已被停用或密钥已更换，等待恢复") from exc
            return  # 网络抖动：下一轮再查
        if state.get("status") != "active":
            raise TunnelError("隧道已被停用，等待恢复")

    # ---------- frpc ----------

    def write_frpc_config(self, info: dict, local_port: int, path: str | os.PathLike[str]) -> Path:
        control = info.get("control") or {}
        host = control.get("host") or "frp.webharness.chat"
        port = int(control.get("port") or 443)
        name = info["name"]
        hosts = info.get("hosts") or [f"{name}.webharness.chat"]
        domains = ", ".join(json.dumps(host) for host in hosts)
        config = (
            f'serverAddr = "{host}"\n'
            f"serverPort = {port}\n"
            f'user = "{name}"\n'
            f'metadatas.token = "{info["token"]}"\n'
            # frp v0.71 的 WebSocket 握手路径固定为 /~!frp；wss 会自动启用 TLS。
            'transport.protocol = "wss"\n'
            "transport.tls.enable = true\n"
            "\n"
            "[[proxies]]\n"
            f'name = "{name}-http"\n'
            'type = "http"\n'
            'localIP = "127.0.0.1"\n'
            f"localPort = {int(local_port)}\n"
            f"customDomains = [{domains}]\n"
        )
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(config, "utf-8")
        os.chmod(target, 0o600)
        return target

    def run(self, local_port: int, frpc: str = "frpc") -> None:
        binary = shutil.which(frpc) if os.sep not in frpc else frpc
        if not binary:
            raise TunnelError(f"找不到 frpc 可执行文件：{frpc}（请安装 frp 或传入 --frpc）")
        backoff = 3
        while True:
            try:
                self.login()
                info = self.tunnel_token()
                with tempfile.TemporaryDirectory(prefix="webharness-tunnel-") as tmp:
                    config = self.write_frpc_config(info, local_port, Path(tmp) / "frpc.toml")
                    print(
                        f"[tunnel] {', '.join(info['hosts'])} -> 127.0.0.1:{local_port}",
                        file=sys.stderr,
                        flush=True,
                    )
                    process = subprocess.Popen([binary, "-c", str(config)])
                    lifetime = max(60, int(info.get("expiresIn") or 3600) - TOKEN_REFRESH_MARGIN_SECONDS)
                    deadline = time.monotonic() + lifetime
                    next_check = time.monotonic() + STATUS_CHECK_SECONDS
                    try:
                        while time.monotonic() < deadline:
                            code = process.poll()
                            if code is not None:
                                raise TunnelError(f"frpc 退出（{code}），{backoff} 秒后重试")
                            if time.monotonic() >= next_check:
                                next_check = time.monotonic() + STATUS_CHECK_SECONDS
                                self._ensure_active()
                            time.sleep(1)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                process.kill()
                backoff = 3
            except KeyboardInterrupt:
                print("[tunnel] 已停止", file=sys.stderr)
                return
            except TunnelError as exc:
                print(f"[tunnel] {exc}", file=sys.stderr, flush=True)
                time.sleep(backoff)
                backoff = min(60, backoff * 2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WebHarness 自定义子域名隧道客户端")
    parser.add_argument("--server", default=os.environ.get("WEBHARNESS_SERVER", DEFAULT_SERVER))
    parser.add_argument("--dir", default=os.environ.get("WEBHARNESS_TUNNEL_DIR", str(DEFAULT_DIR)))
    sub = parser.add_subparsers(dest="command", required=True)

    enroll = sub.add_parser("enroll", help="用邀请码注册 Ed25519 公钥")
    enroll.add_argument("--token", required=True)

    sub.add_parser("login", help="用本地私钥登录")
    sub.add_parser("status", help="查看隧道状态")
    sub.add_parser("token", help="打印当前短期 frp token")

    run = sub.add_parser("run", help="托管 frpc，把本地端口映射到公网子域名")
    run.add_argument("--local-port", type=int, required=True)
    run.add_argument("--frpc", default="frpc")

    args = parser.parse_args(argv)
    client = TunnelClient(args.server, args.dir)
    try:
        if args.command == "enroll":
            result = client.enroll(args.token)
            result.pop("token", None)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "login":
            print(json.dumps(client.login(), ensure_ascii=False, indent=2))
        elif args.command == "status":
            print(json.dumps(client.status(), ensure_ascii=False, indent=2))
        elif args.command == "token":
            print(json.dumps(client.tunnel_token(), ensure_ascii=False, indent=2))
        elif args.command == "run":
            client.run(args.local_port, args.frpc)
    except TunnelError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
