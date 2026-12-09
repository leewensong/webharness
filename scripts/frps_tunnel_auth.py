#!/usr/bin/env python3
"""frps HTTP Plugin：校验自定义子域名隧道的短期 token 与代理归属。

独立 frps 实例通过 127.0.0.1 调用本服务（见 deploy/tunnel/frps-tunnel.toml），
只允许：
  - Login：metadatas.token 是 webharness 签发的 tunnel token，且 tun == user；
  - NewProxy：type=http，customDomains 只能是自己名字下的 webharness.chat / xr2.chat。
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(os.environ.get("WEBHARNESS_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(ROOT))

from app.tunnel import auth_state, evaluate_plugin_request  # noqa: E402

MAX_BODY_BYTES = 256 * 1024


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        # frps 会把 ?version=…&op=… 拼在配置的 path 后面。
        if urlsplit(self.path).path.rstrip("/") != "/handler":
            self._send(404, {"reject": True, "reject_reason": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_BODY_BYTES:
                raise ValueError("bad content length")
            body = json.loads(self.rfile.read(length))
            if os.environ.get("TUNNEL_AUTH_DEBUG") == "1":
                print(json.dumps(body, ensure_ascii=False), file=sys.stderr, flush=True)
            result = evaluate_plugin_request(body, lookup=auth_state)
        except Exception:
            result = {"reject": True, "reject_reason": "bad plugin request"}
        self._send(200, result)

    def _send(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        pass


def main() -> None:
    host = os.environ.get("TUNNEL_AUTH_BIND", "127.0.0.1")
    port = int(os.environ.get("TUNNEL_AUTH_PORT", "7601"))
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
