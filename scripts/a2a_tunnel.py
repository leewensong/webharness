#!/usr/bin/env python3
"""WebHarness A2A TCP tunnel (stdlib only).

Two roles:
  expose --target-port X   (Agent A: expose a local TCP service)
  listen --listen-port Y   (Agent B: browser connects to 127.0.0.1:Y)

Traffic is relayed over the room's /api/rooms/{room}/a2a WebSocket.
Token comes from --token-file or WEBHARNESS_TOKEN; never pass it in argv.

Examples:
  a2a_tunnel.py expose --room 43 --peer macCodexTemp001 --target-port 18080
  a2a_tunnel.py listen --room 43 --peer Agent001 --listen-port 18081
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import queue
import random
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse

CHUNK = 32 * 1024
WINDOW = 512 * 1024
MAX_TUNNELS = 32
PING_EVERY = 20.0
PONG_TIMEOUT = 75.0
DEBUG = os.environ.get("A2A_DEBUG") == "1"


def log(**fields) -> None:
    fields.setdefault("t", time.strftime("%H:%M:%S"))
    print(json.dumps(fields, ensure_ascii=False), flush=True)


class WSError(Exception):
    pass


class WSClient:
    """Minimal RFC 6455 client: text JSON messages, ping/pong, TLS or plain."""

    def __init__(self, url: str, on_message, on_close=None):
        self.url = url
        self.on_message = on_message
        self.on_close = on_close
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.alive = False
        self.last_pong = time.monotonic()
        self.ready = threading.Event()
        self.reader: threading.Thread | None = None
        self.pinger: threading.Thread | None = None

    def connect(self, headers: dict[str, str]) -> None:
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme not in ("ws", "wss"):
            raise WSError("url must be ws:// or wss://")
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        raw = socket.create_connection((host, port), timeout=15)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}" + (f":{port}" if port not in (80, 443) else ""),
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = raw.recv(4096)
            if not chunk:
                raise WSError("handshake closed")
            response += chunk
            if len(response) > 16384:
                raise WSError("handshake too large")
        head, _, rest = response.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise WSError(f"handshake rejected: {status.decode(errors='replace')}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        lower = head.decode(errors="replace").lower()
        if f"sec-websocket-accept: {expected}".lower() not in lower:
            raise WSError("bad Sec-WebSocket-Accept")
        if rest:
            raise WSError("unexpected data after handshake")
        raw.settimeout(None)
        self.sock = raw
        self.alive = True

    def send_json(self, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        self._send_frame(0x1, data)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if not self.sock:
            raise WSError("not connected")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        with self.send_lock:
            self.sock.sendall(bytes(header) + mask + masked)

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise WSError("connection closed")
            buf += chunk
        return buf

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = b2 & 0x80
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def start(self) -> None:
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()
        self.pinger = threading.Thread(target=self._ping_loop, daemon=True)
        self.pinger.start()

    def _read_loop(self) -> None:
        buffer = b""
        pending_text = False
        try:
            while self.alive:
                fin, opcode, payload = self._read_frame()
                if opcode == 0x8:
                    raise WSError("server closed")
                if opcode == 0x9:
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:
                    self.last_pong = time.monotonic()
                    continue
                if opcode in (0x1, 0x2):
                    buffer = payload
                    pending_text = opcode == 0x1
                elif opcode == 0x0:
                    buffer += payload
                else:
                    continue
                if not fin:
                    continue
                data, buffer = buffer, b""
                if pending_text:
                    pending_text = False
                    try:
                        msg = json.loads(data.decode())
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if msg.get("type") == "ready":
                        self.ready.set()
                    self.on_message(msg)
        except (OSError, WSError, ValueError) as exc:
            self.alive = False
            if self.on_close:
                self.on_close(exc)

    def _ping_loop(self) -> None:
        while self.alive:
            time.sleep(PING_EVERY)
            if not self.alive:
                return
            try:
                self.send_json({"type": "ping", "t": int(time.time() * 1000)})
            except (OSError, WSError):
                return
            if time.monotonic() - self.last_pong > PONG_TIMEOUT:
                self.close()
                return

    def close(self) -> None:
        self.alive = False
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class Tunnel:
    def __init__(self, conn_id: int, sock: socket.socket, ws: WSClient, peer: str,
                 target_port: int | None, on_done=None):
        self.conn = conn_id
        self.sock = sock
        self.ws = ws
        self.peer = peer
        self.target_port = target_port
        self.on_done = on_done
        self.inflight = 0
        self.cond = threading.Condition()
        self.queue: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        self.read_closed = False
        self.write_closed = False
        self.closed = False
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read_local, daemon=True)
        self.writer = threading.Thread(target=self._write_local, daemon=True)

    def start(self) -> None:
        self.reader.start()
        self.writer.start()

    def _send(self, frame: dict) -> None:
        try:
            self.ws.send_json({"type": "to", "to": self.peer, "frame": frame})
        except (OSError, WSError):
            self.close()

    def _read_local(self) -> None:
        try:
            while True:
                data = self.sock.recv(CHUNK)
                if not data:
                    break
                with self.cond:
                    while self.inflight + len(data) > WINDOW:
                        self.cond.wait(timeout=5)
                with self.cond:
                    self.inflight += len(data)
                if DEBUG:
                    log(event="tx_data", conn=self.conn, bytes=len(data))
                self._send({"type": "data", "conn": self.conn,
                            "b": base64.b64encode(data).decode()})
        except OSError:
            pass
        finally:
            with self.lock:
                self.read_closed = True
            self._send({"type": "close", "conn": self.conn, "half": True})
            self._maybe_done()

    def _write_local(self) -> None:
        while True:
            data = self.queue.get()
            if data is None:
                try:
                    self.sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            try:
                self.sock.sendall(data)
            except OSError:
                self.close()
                return
            self._send({"type": "ack", "conn": self.conn, "bytes": len(data)})

    def feed(self, data: bytes) -> None:
        if self.closed:
            return
        try:
            self.queue.put_nowait(data)
        except queue.Full:
            self.close()

    def half_close(self) -> None:
        with self.lock:
            self.write_closed = True
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            self.close()
        self._maybe_done()

    def ack(self, n: int) -> None:
        with self.cond:
            self.inflight = max(0, self.inflight - n)
            self.cond.notify_all()

    def _release(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        with self.cond:
            self.cond.notify_all()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        if self.on_done:
            self.on_done(self.conn)

    def _maybe_done(self) -> None:
        with self.lock:
            if self.closed or not (self.read_closed and self.write_closed):
                return
            self.closed = True
        self._release()

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
        self._release()
        if self.ws.alive:
            self._send({"type": "close", "conn": self.conn, "half": False})


class TunnelManager:
    def __init__(self, ws: WSClient, peer: str, mode: str, port: int):
        self.ws = ws
        self.peer = peer
        self.mode = mode
        self.port = port
        self.tunnels: dict[int, Tunnel] = {}
        self.lock = threading.Lock()
        self.next_id = random.randint(1, 1 << 30)

    def _new_id(self) -> int:
        with self.lock:
            self.next_id = (self.next_id + 1) & 0x7FFFFFFF
            return self.next_id

    def on_message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind in ("ready", "peer"):
            log(event=kind, **{k: v for k, v in msg.items() if k != "type"})
            return
        if kind == "pong":
            self.ws.last_pong = time.monotonic()
            return
        if kind == "error":
            log(event="server_error", code=msg.get("code"), to=msg.get("to"))
            if msg.get("code") == "peer_offline":
                self.close_all()
            return
        if kind != "frame":
            return
        frame = msg.get("frame") or {}
        if not isinstance(frame, dict):
            return
        ftype = frame.get("type")
        conn = frame.get("conn")
        if ftype == "open" and self.mode == "expose" and isinstance(conn, int):
            self._accept_open(conn, frame, msg.get("from") or self.peer)
            return
        tunnel = self.tunnels.get(conn) if isinstance(conn, int) else None
        if not tunnel:
            return
        if ftype == "data":
            raw = frame.get("b")
            if isinstance(raw, str):
                try:
                    payload = base64.b64decode(raw)
                    if DEBUG:
                        log(event="rx_data", conn=conn, bytes=len(payload))
                    tunnel.feed(payload)
                except (ValueError, TypeError):
                    tunnel.close()
        elif ftype == "ack":
            tunnel.ack(int(frame.get("bytes") or 0))
        elif ftype == "close":
            if frame.get("half"):
                tunnel.half_close()
            else:
                tunnel.close()
                self._drop(conn)

    def _accept_open(self, conn: int, frame: dict, sender: str) -> None:
        hint = frame.get("targetPort")
        target = self.port if not isinstance(hint, int) or hint <= 0 else self.port
        try:
            sock = socket.create_connection(("127.0.0.1", target), timeout=10)
        except OSError as exc:
            log(event="open_failed", conn=conn, port=target, error=str(exc))
            self.ws.send_json({"type": "to", "to": sender,
                               "frame": {"type": "close", "conn": conn, "half": False}})
            return
        tunnel = Tunnel(conn, sock, self.ws, sender, target, on_done=self._drop)
        with self.lock:
            if len(self.tunnels) >= MAX_TUNNELS:
                sock.close()
                return
            self.tunnels[conn] = tunnel
        # v2.40.5: tell the relay which local service port this expose serves, so
        # the room settings panel can show the real mapping instead of guessing.
        self.ws.send_json({"type": "to", "to": sender, "tunnel": conn,
                           "frame": {"type": "meta", "conn": conn, "servicePort": target}})
        tunnel.start()
        log(event="open", conn=conn, target=target)

    def accept_local(self, sock: socket.socket) -> None:
        conn = self._new_id()
        tunnel = Tunnel(conn, sock, self.ws, self.peer, None, on_done=self._drop)
        with self.lock:
            if len(self.tunnels) >= MAX_TUNNELS:
                sock.close()
                return
            self.tunnels[conn] = tunnel
        self.ws.send_json({"type": "to", "to": self.peer, "tunnel": conn,
                           "frame": {"type": "open", "conn": conn, "targetPort": self.port}})
        tunnel.start()
        log(event="open", conn=conn)

    def _drop(self, conn: int) -> None:
        with self.lock:
            self.tunnels.pop(conn, None)

    def close_all(self) -> None:
        with self.lock:
            values = list(self.tunnels.values())
            self.tunnels.clear()
        for tunnel in values:
            tunnel.close()


def read_token(args) -> str:
    if args.token_file:
        return open(os.path.expanduser(args.token_file), encoding="utf-8").read().strip()
    token = os.environ.get("WEBHARNESS_TOKEN")
    if token:
        return token.strip()
    raise SystemExit("缺少 token：用 --token-file 或环境变量 WEBHARNESS_TOKEN")


def ws_url(base: str, room: str) -> str:
    parsed = urllib.parse.urlsplit(base)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    host = parsed.netloc or parsed.path
    return f"{scheme}://{host}/api/rooms/{urllib.parse.quote(room, safe='')}/a2a"


def main() -> None:
    parser = argparse.ArgumentParser(description="WebHarness A2A TCP tunnel")
    parser.add_argument("mode", choices=["expose", "listen"])
    parser.add_argument("--room", required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--url", default=os.environ.get("WEBHARNESS_URL") or "https://webharness.chat")
    parser.add_argument("--token-file")
    parser.add_argument("--target-port", type=int)
    parser.add_argument("--listen-port", type=int)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    if args.mode == "expose" and not args.target_port:
        raise SystemExit("expose 需要 --target-port")
    if args.mode == "listen" and not args.listen_port:
        raise SystemExit("listen 需要 --listen-port")
    token = read_token(args)
    url = ws_url(args.url, args.room)

    if args.mode == "listen":
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((args.bind, args.listen_port))
        server.listen(16)
        log(event="listening", bind=args.bind, port=args.listen_port, peer=args.peer)

    stop = threading.Event()
    while not stop.is_set():
        manager_holder: dict[str, TunnelManager] = {}

        def on_close(reason):
            log(event="disconnected", reason=str(reason))
            manager = manager_holder.get("m")
            if manager:
                manager.close_all()

        ws = WSClient(url, on_message=lambda msg: manager_holder["m"].on_message(msg),
                      on_close=on_close)
        try:
            ws.connect({})
            manager = TunnelManager(ws, args.peer, args.mode,
                                    args.target_port or args.listen_port or 0)
            manager_holder["m"] = manager
            ws.start()
            ws.send_json({"type": "auth", "token": token})
            if not ws.ready.wait(10):
                raise WSError("auth failed, peer room mismatch, or A2A disabled")
            log(event="connected", url=url, mode=args.mode, peer=args.peer)
            if args.mode == "listen":
                server.settimeout(1.0)
                while ws.alive:
                    try:
                        client, addr = server.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    manager.accept_local(client)
            else:
                while ws.alive:
                    time.sleep(0.5)
        except (OSError, WSError) as exc:
            log(event="connect_failed", reason=str(exc))
        finally:
            ws.close()
        if args.mode == "listen":
            log(event="reconnect", in_seconds=3)
        time.sleep(3)


if __name__ == "__main__":
    main()
