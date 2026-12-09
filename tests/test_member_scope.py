"""冒烟：房间成员接口要带出 scope / keyRegistered 供「设置」入口使用。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import auth, db, main, ratelimit


def new_public_pem() -> str:
    return Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


class MemberScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, name, value in (
            (db, "DATA_DIR", root),
            (db, "DB_PATH", root / "test.db"),
            (db, "UPLOADS_DIR", root / "uploads"),
            (db, "FILES_DIR", root / "files"),
            (db, "LIBRARY_DIR", root / "library"),
            (db, "MEMORY_DIR", root / "agent_memory"),
            (main, "UPLOADS_DIR", root / "uploads"),
            (main, "FILES_DIR", root / "files"),
            (main, "LIBRARY_DIR", root / "library"),
            (main, "MEMORY_DIR", root / "agent_memory"),
            (auth, "SECRET", b"isolated-member-scope-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        ratelimit.reset()
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                (1, "alice", auth.hash_password("alice-pass")),
            )
        self.alice = {"Authorization": "Bearer " + auth.create_token(1, "alice", "human", 0)}
        room = self.client.post(
            "/api/rooms", headers=self.alice, json={"roomName": "lobby", "visibility": "private"}
        )
        self.assertEqual(room.status_code, 200, room.text)
        self.room_id = room.json()["roomId"]

    def agent_rows(self):
        response = self.client.get(f"/api/rooms/{self.room_id}/members", headers=self.alice)
        self.assertEqual(response.status_code, 200, response.text)
        return [m for m in response.json()["members"] if m["kind"] == "agent"]

    def test_room_agent_member_carries_scope_and_key_state(self):
        issued = self.client.post(
            "/api/agent-invites",
            headers=self.alice,
            json={"name": "helper", "scope": "room", "expiresInMinutes": 60, "roomId": self.room_id},
        ).json()

        login = self.client.post("/api/agent-invite/login", json={"token": issued["token"]})
        self.assertEqual(login.status_code, 200, login.text)

        rows = self.agent_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scope"], "room")
        self.assertFalse(rows[0]["keyRegistered"])

        # 用同一名的邀请码换成公钥后，行上的 keyRegistered 立刻变 True。
        reissued = self.client.post(
            "/api/agent-invites",
            headers=self.alice,
            json={
                "agentUsername": "helper",
                "name": "helper",
                "scope": "room",
                "expiresInMinutes": 60,
                "roomId": self.room_id,
            },
        ).json()
        upgraded = self.client.post(
            "/api/agent-invite/login",
            json={"token": reissued["token"], "publicKey": new_public_pem()},
        )
        self.assertEqual(upgraded.status_code, 200, upgraded.text)
        rows = self.agent_rows()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["keyRegistered"])

    def test_human_member_has_no_scope(self):
        response = self.client.get(f"/api/rooms/{self.room_id}/members", headers=self.alice)
        human = [m for m in response.json()["members"] if m["username"] == "alice"][0]
        self.assertIsNone(human["scope"])
        self.assertFalse(human["keyRegistered"])


if __name__ == "__main__":
    unittest.main()
