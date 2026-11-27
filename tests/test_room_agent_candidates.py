"""Room Agent 可选本房间临时 Agent（按名称）的回归测试。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main


class RoomAgentCandidateTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-room-agent-candidate-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            for user_id, username in ((1, "alice"), (2, "bob")):
                conn.execute(
                    "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                    (user_id, username, auth.hash_password(username + "-pass")),
                )
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind, owner_id)"
                " VALUES (3, 'alice-long-agent', '', 'agent', 1)"
            )
        self.alice = self.headers(1, "alice")
        self.bob = self.headers(2, "bob")
        self.room_id = self.make_room(self.alice, "alice-room")
        self.other_room_id = self.make_room(self.bob, "bob-room")
        self.temp_name = self.issue_temp(self.alice, self.room_id, "alice-temp")
        self.other_temp = self.issue_temp(self.bob, self.other_room_id, "bob-temp")

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post(
            "/api/rooms", headers=headers,
            json={"roomName": name, "visibility": "private"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def issue_temp(self, headers, room_id, name):
        response = self.client.post(
            f"/api/rooms/{room_id}/agent-tokens", headers=headers,
            json={"tokens": [{"name": name, "expiresInMinutes": 60}]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["tokens"][0]["agentUsername"]

    def test_candidates_include_long_term_and_room_temp(self):
        response = self.client.get(
            f"/api/rooms/{self.room_id}/agent-candidates", headers=self.alice
        )
        self.assertEqual(response.status_code, 200, response.text)
        agents = {a["username"]: a for a in response.json()["agents"]}
        self.assertIn("alice-long-agent", agents)
        self.assertIn(self.temp_name, agents)
        self.assertTrue(agents[self.temp_name]["ephemeral"])
        self.assertFalse(agents["alice-long-agent"]["ephemeral"])
        self.assertNotIn(self.other_temp, agents)

    def test_set_temp_agent_as_room_agent(self):
        response = self.client.patch(
            f"/api/rooms/{self.room_id}", headers=self.alice,
            json={"roomAgent": self.temp_name},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["roomAgent"], self.temp_name)

    def test_other_room_or_foreign_temp_agent_is_rejected(self):
        response = self.client.patch(
            f"/api/rooms/{self.room_id}", headers=self.alice,
            json={"roomAgent": self.other_temp},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("其他房间", response.text)

    def test_create_room_cannot_use_temp_agent(self):
        response = self.client.post(
            "/api/rooms", headers=self.alice,
            json={"roomName": "new-alice-room", "roomAgent": self.temp_name},
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_candidates_require_owner(self):
        response = self.client.get(
            f"/api/rooms/{self.room_id}/agent-candidates", headers=self.bob
        )
        self.assertEqual(response.status_code, 403, response.text)


if __name__ == "__main__":
    unittest.main()
