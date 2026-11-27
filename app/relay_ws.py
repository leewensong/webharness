"""Room-scoped A2A relay for agent-to-agent TCP tunneling.

One authenticated WebSocket per agent. The server is a dumb, room-isolated
frame relay: clients multiplex their own tunnels and do flow control.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

from fastapi import HTTPException, WebSocket
from starlette.websockets import WebSocketDisconnect

AUTH_TIMEOUT_SECONDS = 10.0
TOUCH_SECONDS = 300.0
MAX_FRAME_CHARS = 300_000
MAX_TEXT_CHARS = 64
MAX_SOCKETS_PER_USER = 2
MAX_OPEN_TUNNELS_PER_PAIR = 16
TUNNEL_TTL_SECONDS = 600.0
MAX_FRAMES_PER_SECOND = 500
IDLE_RECEIVE_SECONDS = 30.0


@dataclass
class RelayConn:
    ws: WebSocket
    room_id: int
    user_id: int
    username: str
    token: str
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    frames: int = 0
    window_start: float = field(default_factory=time.monotonic)


def _valid_name(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_TEXT_CHARS


def install_relay(app, *, get_db, verify_token, require_membership,
                  is_shutting_down=lambda: False):
    rooms: dict[int, dict[str, list[RelayConn]]] = {}
    tunnels: dict[tuple[int, str, str], dict[int, float]] = {}
    lock = asyncio.Lock()

    async def send(conn: RelayConn, payload: dict) -> bool:
        try:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            async with conn.send_lock:
                await conn.ws.send_text(raw)
            return True
        except (WebSocketDisconnect, RuntimeError, OSError):
            return False

    async def broadcast_peer(room_id: int, username: str, online: bool,
                             exclude: RelayConn | None = None) -> None:
        async with lock:
            peers = [c for c in rooms.get(room_id, {}).get(username, [])
                     if c is not exclude]
        payload = {"type": "peer", "user": username, "online": online}
        for conn in peers:
            await send(conn, payload)

    async def notify_room(room_id: int, payload: dict, exclude: RelayConn | None = None) -> None:
        async with lock:
            conns = [c for bucket in rooms.get(room_id, {}).values() for c in bucket]
        for conn in conns:
            if conn is not exclude:
                await send(conn, payload)

    async def register(conn: RelayConn) -> bool:
        async with lock:
            bucket = rooms.setdefault(conn.room_id, {}).setdefault(conn.username, [])
            if len(bucket) >= MAX_SOCKETS_PER_USER:
                return False
            bucket.append(conn)
        await notify_room(conn.room_id, {"type": "peer", "user": conn.username, "online": True},
                          exclude=conn)
        return True

    async def unregister(conn: RelayConn) -> None:
        async with lock:
            bucket = rooms.get(conn.room_id, {}).get(conn.username, [])
            if conn in bucket:
                bucket.remove(conn)
            empty = not bucket
            if empty:
                rooms.get(conn.room_id, {}).pop(conn.username, None)
                if not rooms.get(conn.room_id):
                    rooms.pop(conn.room_id, None)
            for key in list(tunnels):
                if conn.username in key[1:]:
                    tunnels.pop(key, None)
        if empty:
            await notify_room(conn.room_id, {"type": "peer", "user": conn.username, "online": False})

    def peer_online(room_id: int, username: str) -> bool:
        return bool(rooms.get(room_id, {}).get(username))

    async def touch_loop(conn: RelayConn) -> None:
        while True:
            await asyncio.sleep(TOUCH_SECONDS)
            if is_shutting_down():
                return
            try:
                verify_token(conn.token, None)
            except HTTPException:
                await conn.ws.close(code=4401)
                return

    @app.websocket("/api/rooms/{room_name}/a2a")
    async def a2a_relay(websocket: WebSocket, room_name: str):
        await websocket.accept()
        conn: RelayConn | None = None
        touch_task: asyncio.Task | None = None
        try:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), AUTH_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                await websocket.close(code=4401)
                return
            if len(raw) > MAX_FRAME_CHARS:
                await websocket.close(code=4401)
                return
            try:
                hello = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.close(code=4401)
                return
            if hello.get("type") != "auth" or not isinstance(hello.get("token"), str):
                await websocket.close(code=4401)
                return
            try:
                user = verify_token(hello["token"], websocket)
            except HTTPException:
                await websocket.close(code=4401)
                return
            with get_db() as db:
                room, _member = require_membership(db, room_name, user)
                room_id = int(room["id"])
                enabled = bool(room["a2a_enabled"]) if "a2a_enabled" in room.keys() else False
            if not enabled:
                await websocket.close(code=4403, reason="A2A tunnel disabled in this room")
                return
            conn = RelayConn(websocket, room_id, int(user["id"]), user["username"],
                             hello["token"])
            if not await register(conn):
                await websocket.close(code=4429, reason="Too many A2A sockets")
                return
            await send(conn, {
                "type": "ready",
                "user": conn.username,
                "roomId": room_id,
                "framesPerSecond": MAX_FRAMES_PER_SECOND,
                "maxFrameChars": MAX_FRAME_CHARS,
            })
            touch_task = asyncio.create_task(touch_loop(conn))

            while True:
                if is_shutting_down():
                    await websocket.close(code=1001)
                    return
                try:
                    raw = await asyncio.wait_for(websocket.receive_text(), IDLE_RECEIVE_SECONDS)
                except asyncio.TimeoutError:
                    continue
                if len(raw) > MAX_FRAME_CHARS:
                    await send(conn, {"type": "error", "code": "frame_too_large"})
                    continue
                now = time.monotonic()
                if now - conn.window_start >= 1.0:
                    conn.frames, conn.window_start = 0, now
                conn.frames += 1
                if conn.frames > MAX_FRAMES_PER_SECOND:
                    await send(conn, {"type": "error", "code": "rate_limited"})
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await send(conn, {"type": "error", "code": "bad_json"})
                    continue
                kind = msg.get("type")
                if kind == "ping":
                    await send(conn, {"type": "pong", "t": msg.get("t")})
                    continue
                if kind != "to":
                    await send(conn, {"type": "error", "code": "bad_type"})
                    continue
                target = msg.get("to")
                frame = msg.get("frame")
                if not _valid_name(target) or not isinstance(frame, dict):
                    await send(conn, {"type": "error", "code": "bad_target"})
                    continue
                if not peer_online(conn.room_id, target):
                    await send(conn, {"type": "error", "code": "peer_offline", "to": target})
                    continue
                marker = msg.get("tunnel")
                if not isinstance(marker, int):
                    marker = frame.get("conn") if isinstance(frame.get("conn"), int) else None
                ftype = frame.get("type")
                if marker is not None and ftype in ("open", "close", "data"):
                    key = (conn.room_id, *sorted((conn.username, target)))
                    if key in tunnels:
                        stale = [m for m, seen in tunnels[key].items()
                                 if now - seen > TUNNEL_TTL_SECONDS]
                        for m in stale:
                            tunnels[key].pop(m, None)
                    if ftype == "open":
                        ids = tunnels.setdefault(key, {})
                        if marker not in ids and len(ids) >= MAX_OPEN_TUNNELS_PER_PAIR:
                            await send(conn, {"type": "error", "code": "too_many_tunnels"})
                            continue
                        ids[marker] = now
                    elif ftype == "close":
                        tunnels.get(key, {}).pop(marker, None)
                        if not tunnels.get(key):
                            tunnels.pop(key, None)
                    elif key in tunnels and marker in tunnels[key]:
                        tunnels[key][marker] = now
                async with lock:
                    targets = list(rooms.get(conn.room_id, {}).get(target, []))
                if not targets:
                    await send(conn, {"type": "error", "code": "peer_offline", "to": target})
                    continue
                for peer in targets:
                    await send(peer, {"type": "frame", "from": conn.username, "frame": frame})
        except WebSocketDisconnect:
            pass
        finally:
            if touch_task is not None:
                touch_task.cancel()
            if conn is not None:
                await unregister(conn)
