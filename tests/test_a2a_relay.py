"""A2A relay WebSocket (room-scoped frame forwarding) regression tests."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main


class A2ARelayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, name, value in (
            (db, "DATA_DIR", root),
            (db, "DB_PATH", root / "test.db"),
            (db, "UPLOADS_DIR", root / "uploads"),
            (db, "FILES_DIR", root / "files"),
            (db, "LIBRARY_DIR", root / "library"),
            (main, "UPLOADS_DIR", root / "uploads"),
            (main, "FILES_DIR", root / "files"),
            (main, "LIBRARY_DIR", root / "library"),
            (auth, "SECRET", b"isolated-a2a-relay-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            for user_id, username in ((1, "alice"), (2, "bob"), (3, "carol")):
                conn.execute(
                    "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                    (user_id, username, auth.hash_password(username + "-pass")),
                )
        self.alice = self.headers(1, "alice")
        self.bob = self.headers(2, "bob")
        self.carol = self.headers(3, "carol")
        self.room_id = self.make_room(self.alice, "a2a-room")
        self.other_room_id = self.make_room(self.alice, "a2a-other")
        self.client.post(
            f"/api/rooms/{self.other_room_id}", headers=self.alice,
            json={"a2aTunnel": True},
        )
        self.enable_a2a(self.room_id)
        self.join(self.bob, self.room_id)
        self.join(self.alice, self.other_room_id)

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post(
            "/api/rooms", headers=headers, json={"roomName": name, "visibility": "public"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def enable_a2a(self, room_id):
        response = self.client.patch(
            f"/api/rooms/{room_id}", headers=self.alice, json={"a2aTunnel": True}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["a2aTunnelEnabled"])

    def join(self, headers, room_id):
        response = self.client.post(
            "/api/rooms", headers=headers, json={"roomId": room_id}
        )
        self.assertEqual(response.status_code, 200, response.text)

    def connect(self, headers, room_id=None):
        token = headers["Authorization"].removeprefix("Bearer ")
        ws = self.enterContext(
            self.client.websocket_connect(f"/api/rooms/{room_id or self.room_id}/a2a")
        )
        ws.send_json({"type": "auth", "token": token})
        ready = ws.receive_json()
        self.assertEqual(ready["type"], "ready", ready)
        return ws

    def test_relays_frames_between_members(self):
        alice_ws = self.connect(self.alice)
        bob_ws = self.connect(self.bob)
        peer = alice_ws.receive_json()
        self.assertEqual(peer, {"type": "peer", "user": "bob", "online": True})

        alice_ws.send_json({
            "type": "to", "to": "bob", "tunnel": 1,
            "frame": {"type": "open", "conn": 1},
        })
        self.assertEqual(
            bob_ws.receive_json(),
            {"type": "frame", "from": "alice", "frame": {"type": "open", "conn": 1}},
        )

        bob_ws.send_json({
            "type": "to", "to": "alice", "tunnel": 1,
            "frame": {"type": "data", "conn": 1, "seq": 1, "b": "aGk="},
        })
        self.assertEqual(
            alice_ws.receive_json(),
            {"type": "frame", "from": "bob",
             "frame": {"type": "data", "conn": 1, "seq": 1, "b": "aGk="}},
        )

    def test_ping_pong(self):
        ws = self.connect(self.alice)
        ws.send_json({"type": "ping", "t": 42})
        self.assertEqual(ws.receive_json(), {"type": "pong", "t": 42})

    def test_peer_offline(self):
        ws = self.connect(self.alice)
        ws.send_json({"type": "to", "to": "bob", "frame": {"type": "open", "conn": 1}})
        self.assertEqual(
            ws.receive_json(),
            {"type": "error", "code": "peer_offline", "to": "bob", "tunnel": 1},
        )

    def test_room_scope_blocks_other_room_and_non_member(self):
        # carol is not a member of a2a-room
        token = self.carol["Authorization"].removeprefix("Bearer ")
        with self.client.websocket_connect(f"/api/rooms/{self.room_id}/a2a") as ws:
            ws.send_json({"type": "auth", "token": token})
            with self.assertRaises(Exception):
                ws.receive_json()

        # bob is not a member of a2a-other; the same token cannot relay there
        bob_token = self.bob["Authorization"].removeprefix("Bearer ")
        with self.client.websocket_connect(f"/api/rooms/{self.other_room_id}/a2a") as ws:
            ws.send_json({"type": "auth", "token": bob_token})
            with self.assertRaises(Exception):
                ws.receive_json()

    def test_disabled_room_rejects_connection(self):
        disabled = self.make_room(self.alice, "a2a-disabled")
        self.join(self.bob, disabled)
        with self.client.websocket_connect(f"/api/rooms/{disabled}/a2a") as ws:
            ws.send_json(
                {"type": "auth", "token": self.bob["Authorization"].removeprefix("Bearer ")}
            )
            with self.assertRaises(Exception):
                ws.receive_json()

    def test_tunnels_endpoint_lists_open_tunnel_and_ports(self):
        alice_ws = self.connect(self.alice)
        bob_ws = self.connect(self.bob)
        alice_ws.receive_json()  # bob online notice

        # listener (alice) opens a tunnel toward bob, advertising its local listen port
        alice_ws.send_json({"type": "to", "to": "bob", "tunnel": 7,
                            "frame": {"type": "open", "conn": 7, "targetPort": 8063}})
        self.assertEqual(bob_ws.receive_json()["frame"]["conn"], 7)

        # expose (bob) reports the real service port it connected to
        bob_ws.send_json({"type": "to", "to": "alice", "tunnel": 7,
                          "frame": {"type": "meta", "conn": 7, "servicePort": 8050}})
        alice_ws.receive_json()

        data = self.client.get(f"/api/rooms/{self.room_id}/a2a-tunnels", headers=self.alice).json()
        self.assertTrue(data["enabled"])
        self.assertEqual(len(data["tunnels"]), 1, data)
        row = data["tunnels"][0]
        self.assertEqual(row["from"], "alice")
        self.assertEqual(row["to"], "bob")
        self.assertEqual(row["targetPort"], 8063)
        self.assertEqual(row["servicePort"], 8050)
        self.assertIn("alice", [s["user"] for s in data["sockets"]])
        self.assertIn("bob", [s["user"] for s in data["sockets"]])

        # tunnel disappears from the snapshot after close
        alice_ws.send_json({"type": "to", "to": "bob", "tunnel": 7,
                            "frame": {"type": "close", "conn": 7}})
        bob_ws.receive_json()
        data = self.client.get(f"/api/rooms/{self.room_id}/a2a-tunnels", headers=self.alice).json()
        self.assertEqual(data["tunnels"], [])

    def test_tunnels_endpoint_hides_data_when_a2a_off(self):
        disabled = self.make_room(self.alice, "a2a-tunnels-off")
        self.join(self.bob, disabled)
        data = self.client.get(f"/api/rooms/{disabled}/a2a-tunnels", headers=self.bob).json()
        self.assertFalse(data["enabled"])
        self.assertEqual(data["tunnels"], [])

    def test_tunnels_endpoint_requires_membership(self):
        response = self.client.get(f"/api/rooms/{self.room_id}/a2a-tunnels", headers=self.carol)
        self.assertIn(response.status_code, (403, 404), response.text)

    def test_oversized_frame_is_rejected(self):
        ws = self.connect(self.alice)
        ws.send_text("x" * 300_001)
        self.assertEqual(ws.receive_json()["code"], "frame_too_large")

    def test_owner_toggle_off_closes_nothing_but_blocks_new(self):
        self.client.patch(
            f"/api/rooms/{self.room_id}", headers=self.alice, json={"a2aTunnel": False}
        )
        with self.client.websocket_connect(f"/api/rooms/{self.room_id}/a2a") as ws:
            ws.send_json(
                {"type": "auth", "token": self.alice["Authorization"].removeprefix("Bearer ")}
            )
            with self.assertRaises(Exception):
                ws.receive_json()

    def _close_code_reason(self, send_payload):
        """Open a socket, send the given auth payload, return the server close (code, reason)."""
        from starlette.websockets import WebSocketDisconnect
        with self.client.websocket_connect(f"/api/rooms/{self.room_id}/a2a") as ws:
            if isinstance(send_payload, str):
                ws.send_text(send_payload)
            else:
                ws.send_json(send_payload)
            try:
                ws.receive_json()
            except WebSocketDisconnect as exc:
                return exc.code, exc.reason
        self.fail("server did not close the socket")

    def test_auth_failure_carries_reason_expired(self):
        # A raw wht_ token has no "." -> parse_token None -> 401 -> 4401 reason "expired".
        code, reason = self._close_code_reason({"type": "auth", "token": "wht_not_a_jwt"})
        self.assertEqual(code, 4401)
        self.assertEqual(reason, "expired")

    def test_auth_bad_json_and_format_carry_reason(self):
        code, reason = self._close_code_reason("{not json")
        self.assertEqual((code, reason), (4401, "auth-bad-json"))
        code, reason = self._close_code_reason({"type": "hello", "token": "x"})
        self.assertEqual((code, reason), (4401, "auth-bad-format"))

    def test_auth_reason_mapping(self):
        from fastapi import HTTPException
        from app.relay_ws import _auth_reason
        cases = {
            "token 无效或已过期": "expired",
            "登录状态已失效，请重新登录": "expired",
            "临时 Agent Token 已失效，请联系房主刷新": "revoked",
            "该临时会话已被其他 Agent 接管或已退出房间，请重新登录": "in-use",
            "临时 Agent Token 所属房间已结束": "room-ended",
            "账号不可用": "disabled",
            "something unexpected": "auth-failed",
        }
        for detail, tag in cases.items():
            self.assertEqual(_auth_reason(HTTPException(status_code=401, detail=detail)), tag, detail)
            self.assertLessEqual(len(tag.encode("utf-8")), 123)


if __name__ == "__main__":
    unittest.main()
