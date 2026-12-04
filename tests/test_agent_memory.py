"""Agent 记忆区（读写 / 配额 / 恢复上下文）回归测试。"""

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, db, main, ratelimit


class AgentKey:
    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.key = Ed25519PrivateKey.generate()
        self.public_pem = self.key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")

    def sign(self, message: str) -> str:
        return base64.b64encode(self.key.sign(message.encode("utf-8"))).decode("ascii")


class AgentMemoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, name, value in (
            (db, "DATA_DIR", self.root),
            (db, "DB_PATH", self.root / "test.db"),
            (db, "UPLOADS_DIR", self.root / "uploads"),
            (db, "FILES_DIR", self.root / "files"),
            (db, "LIBRARY_DIR", self.root / "library"),
            (db, "MEMORY_DIR", self.root / "agent_memory"),
            (main, "UPLOADS_DIR", self.root / "uploads"),
            (main, "FILES_DIR", self.root / "files"),
            (main, "LIBRARY_DIR", self.root / "library"),
            (main, "MEMORY_DIR", self.root / "agent_memory"),
            (auth, "SECRET", b"isolated-agent-memory-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        ratelimit.reset()
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            for user_id, username in ((1, "alice"), (2, "bob")):
                conn.execute(
                    "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                    (user_id, username, auth.hash_password(username + "-pass")),
                )
        self.alice = self.headers(1, "alice")
        self.bob = self.headers(2, "bob")
        self.room_id = self.make_room(self.alice, "lobby")
        self.agent_key = AgentKey()
        self.agent_name = "mem-agent"
        created = self.client.post(
            "/api/agent-invites",
            headers=self.alice,
            json={"name": self.agent_name, "lifetime": "long", "roomId": self.room_id},
        )
        self.assertEqual(created.status_code, 200, created.text)
        login = self.client.post(
            "/api/agent-invite/login",
            json={"token": created.json()["token"], "publicKey": self.agent_key.public_pem},
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.agent = {"Authorization": "Bearer " + login.json()["token"]}
        with db.get_db() as conn:
            self.agent_id = conn.execute(
                "SELECT id FROM users WHERE username = ?", (self.agent_name,)
            ).fetchone()["id"]

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post(
            "/api/rooms", headers=headers, json={"roomName": name, "visibility": "private"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def send(self, headers, content, room_id=None):
        response = self.client.post(
            f"/api/rooms/{room_id or self.room_id}/messages",
            headers=headers, json={"content": content},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def put_json(self, path, content, base_revision=None, headers=None, owner=None):
        body = {"content": content}
        if base_revision is not None:
            body["baseRevision"] = base_revision
        url = (
            f"/api/agents/{owner}/memory/files/{path}" if owner
            else f"/api/agent-memory/files/{path}"
        )
        return self.client.put(url, headers=headers or self.agent, json=body)

    def get_file(self, path, headers=None, owner=None):
        url = (
            f"/api/agents/{owner}/memory/files/{path}" if owner
            else f"/api/agent-memory/files/{path}"
        )
        return self.client.get(url, headers=headers or self.agent)

    def test_seed_and_summary(self):
        summary = self.client.get("/api/agent-memory", headers=self.agent)
        self.assertEqual(summary.status_code, 200, summary.text)
        payload = summary.json()
        self.assertEqual(payload["username"], self.agent_name)
        self.assertEqual(payload["maxBytes"], 200 * 1024 * 1024)
        self.assertEqual(payload["fileCount"], 1)
        self.assertEqual(payload["files"][0]["path"], "MEMORY.md")
        self.assertEqual(payload["files"][0]["kind"], "text")
        self.assertGreater(payload["usedBytes"], 0)

        content = self.get_file("MEMORY.md")
        self.assertEqual(content.status_code, 200, content.text)
        self.assertIn(self.agent_name, content.text)
        self.assertIn("主人规则", content.text)
        self.assertIn("attachment", content.headers.get("content-disposition", ""))
        self.assertEqual(content.headers.get("x-content-type-options"), "nosniff")

        # 人类账号没有记忆区。
        denied = self.client.get("/api/agent-memory", headers=self.alice)
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_write_append_read_and_delete(self):
        first = self.put_json("notes/todo.md", "第一行\n")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["file"]["revision"], 1)

        appended = self.client.post(
            "/api/agent-memory/files/notes/todo.md/append",
            headers=self.agent, json={"content": "第二行\n"},
        )
        self.assertEqual(appended.status_code, 200, appended.text)
        self.assertEqual(appended.json()["file"]["revision"], 2)
        self.assertEqual(self.get_file("notes/todo.md").text, "第一行\n第二行\n")

        # 乐观锁：旧 revision 不能再覆盖 / 删除。
        stale = self.put_json("notes/todo.md", "冲突", base_revision=1)
        self.assertEqual(stale.status_code, 409, stale.text)
        stale_delete = self.client.delete(
            "/api/agent-memory/files/notes/todo.md?baseRevision=1", headers=self.agent
        )
        self.assertEqual(stale_delete.status_code, 409, stale_delete.text)

        deleted = self.client.delete(
            "/api/agent-memory/files/notes/todo.md?baseRevision=2", headers=self.agent
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.get_file("notes/todo.md").status_code, 404)

    def test_owner_access_and_isolation(self):
        rule = self.put_json(
            "owner-rules.md", "主人要求：值班时保持沉默", headers=self.alice,
            owner=self.agent_name,
        )
        self.assertEqual(rule.status_code, 200, rule.text)
        self.assertEqual(self.get_file("owner-rules.md").text, "主人要求：值班时保持沉默")

        owner_summary = self.client.get(
            f"/api/agents/{self.agent_name}/memory", headers=self.alice
        )
        self.assertEqual(owner_summary.status_code, 200, owner_summary.text)
        self.assertIn(
            "owner-rules.md",
            [item["path"] for item in owner_summary.json()["files"]],
        )

        # 别人既看不到也写不了。
        self.assertEqual(
            self.client.get(f"/api/agents/{self.agent_name}/memory", headers=self.bob).status_code,
            404,
        )
        self.assertEqual(
            self.put_json("x.md", "nope", headers=self.bob, owner=self.agent_name).status_code,
            404,
        )
        self.assertEqual(
            self.put_json("x.md", "nope", headers=self.bob).status_code, 403
        )

    def test_path_validation(self):
        for bad in ("", "../escape", "/absolute", "a//b", "a/./b", "a\\b", "a/" + "x" * 300):
            with self.assertRaises(HTTPException) as ctx:
                main._memory_path(bad)
            self.assertEqual(ctx.exception.status_code, 400, bad)
        too_deep = "/".join(f"d{index}" for index in range(9))
        with self.assertRaises(HTTPException) as ctx:
            main._memory_path(too_deep)
        self.assertEqual(ctx.exception.status_code, 400)

        encoded = self.client.put(
            "/api/agent-memory/files/a%2F..%2Fb", headers=self.agent,
            json={"content": "x"},
        )
        self.assertEqual(encoded.status_code, 400, encoded.text)

    def test_quota_and_limits(self):
        used = self.client.get("/api/agent-memory", headers=self.agent).json()["usedBytes"]
        with patch.object(main.config, "agent_memory_max_bytes", return_value=used + 10):
            small = self.put_json("small.txt", "12345")
            self.assertEqual(small.status_code, 200, small.text)
            over = self.put_json("over.txt", "x" * 11)
            self.assertEqual(over.status_code, 413, over.text)

        with patch.object(main, "AGENT_MEMORY_MAX_FILE_BYTES", 16):
            big = self.put_json("big.txt", "x" * 17)
            self.assertEqual(big.status_code, 413, big.text)

        with patch.object(main, "AGENT_MEMORY_MAX_FILES", 3):
            self.assertEqual(self.put_json("f0.md", "x").status_code, 200)
            self.assertEqual(self.put_json("f1.md", "x").status_code, 409)

    def test_restore_bundle(self):
        self.put_json("notes/a.md", "记忆内容")
        self.put_json("notes/huge.md", "x" * (33 * 1024))
        binary = self.client.put(
            "/api/agent-memory/files/blob.bin", headers=self.agent,
            files={"file": ("blob.bin", b"\x00\x01\x02", "application/octet-stream")},
        )
        self.assertEqual(binary.status_code, 200, binary.text)
        self.assertEqual(binary.json()["file"]["kind"], "binary")

        self.send(self.alice, "你好，值班中")
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO room_members (room_id, user_id, last_seen_at, first_visible_msg_id,"
                " last_read_msg_id) VALUES (?, ?, datetime('now'), 0, 0)",
                (self.room_id, 2),
            )
        self.send(self.alice, "@@bob 这句只有 bob 看得到")
        self.send(self.alice, "第二条普通消息")

        response = self.client.get("/api/agent-memory/restore?limit=50", headers=self.agent)
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["agent"]["username"], self.agent_name)
        self.assertEqual(payload["agent"]["ownerName"], "alice")

        files = {item["path"]: item for item in payload["memory"]["files"]}
        self.assertIn("MEMORY.md", files)
        self.assertEqual(files["notes/a.md"]["content"], "记忆内容")
        self.assertNotIn("notes/huge.md", files)
        self.assertEqual(
            [item["path"] for item in payload["memory"]["truncated"]], ["notes/huge.md"]
        )
        self.assertEqual([item["path"] for item in payload["memory"]["omitted"]], ["blob.bin"])

        self.assertEqual(payload["room"]["roomName"], "lobby")
        contents = [item["content"] for item in payload["room"]["messages"]]
        self.assertIn("你好，值班中", contents)
        self.assertIn("第二条普通消息", contents)
        self.assertNotIn("@@bob 这句只有 bob 看得到", contents)
        self.assertEqual(len(payload["recentRooms"]), 1)
        self.assertIn("messagesPath", payload["hints"])

    def test_short_agent_restore_is_room_scoped(self):
        created = self.client.post(
            "/api/agent-invites",
            headers=self.alice,
            json={"name": "short-mem", "lifetime": "short", "roomId": self.room_id},
        )
        self.assertEqual(created.status_code, 200, created.text)
        login = self.client.post(
            "/api/agent-invite/login",
            json={"token": created.json()["token"], "sessionId": "session-short-1"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        self.send(self.alice, "欢迎短期 Agent")

        restore = self.client.get("/api/agent-memory/restore", headers=headers)
        self.assertEqual(restore.status_code, 200, restore.text)
        self.assertEqual(
            [item["roomId"] for item in restore.json()["recentRooms"]], [self.room_id]
        )
        self.assertEqual(restore.json()["room"]["roomName"], "lobby")

        other = self.make_room(self.alice, "other-room")
        denied = self.client.get(
            f"/api/agent-memory/restore?roomId={other}", headers=headers
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_restore_rejects_foreign_room(self):
        other = self.make_room(self.alice, "other-room")
        response = self.client.get(
            f"/api/agent-memory/restore?roomId={other}", headers=self.agent
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_binary_download_and_text_append_guard(self):
        blob = b"\x00\xffbinary"
        put = self.client.put(
            "/api/agent-memory/files/blob.bin", headers=self.agent,
            files={"file": ("blob.bin", blob, "application/octet-stream")},
        )
        self.assertEqual(put.status_code, 200, put.text)
        download = self.get_file("blob.bin")
        self.assertEqual(download.status_code, 200, download.text)
        self.assertEqual(download.content, blob)
        self.assertIn("attachment", download.headers.get("content-disposition", ""))

        append = self.client.post(
            "/api/agent-memory/files/blob.bin/append",
            headers=self.agent, json={"content": "x"},
        )
        self.assertEqual(append.status_code, 400, append.text)


    def test_updated_by_and_owner_usage(self):
        summary = self.client.get("/api/agent-memory", headers=self.agent).json()
        seed = next(item for item in summary["files"] if item["path"] == "MEMORY.md")
        self.assertEqual(seed["updatedBy"], "system")
        self.assertEqual(summary["ownerUsedBytes"], summary["usedBytes"])
        self.assertEqual(
            summary["ownerMaxBytes"], main.config.agent_memory_owner_max_bytes()
        )

        self.assertEqual(self.put_json("notes/a.md", "agent").status_code, 200)
        owner_write = self.put_json(
            "owner-note.md", "主人写", headers=self.alice, owner=self.agent_name
        )
        self.assertEqual(owner_write.status_code, 200, owner_write.text)
        overwrite = self.put_json(
            "notes/a.md", "主人改", headers=self.alice, owner=self.agent_name
        )
        self.assertEqual(overwrite.status_code, 200, overwrite.text)

        files = {
            item["path"]: item
            for item in self.client.get("/api/agent-memory", headers=self.agent).json()["files"]
        }
        self.assertEqual(files["notes/a.md"]["updatedBy"], "owner")
        self.assertEqual(files["owner-note.md"]["updatedBy"], "owner")
        self.assertEqual(files["MEMORY.md"]["updatedBy"], "system")

    def test_owner_aggregate_quota(self):
        summary = self.client.get("/api/agent-memory", headers=self.agent).json()
        owner_used = summary["ownerUsedBytes"]
        with patch.object(
            main.config, "agent_memory_owner_max_bytes", return_value=owner_used + 10
        ):
            fits = self.put_json("quota/a.txt", "1234567890")
            self.assertEqual(fits.status_code, 200, fits.text)
            over = self.put_json("quota/b.txt", "x")
            self.assertEqual(over.status_code, 413, over.text)

        current = self.client.get("/api/agent-memory", headers=self.agent).json()
        with patch.object(
            main.config, "agent_memory_owner_max_bytes",
            return_value=current["ownerUsedBytes"],
        ):
            # 主人编辑也计入名下 Agent 合计。
            denied = self.put_json(
                "owner-over.md", "x", headers=self.alice, owner=self.agent_name
            )
            self.assertEqual(denied.status_code, 413, denied.text)


if __name__ == "__main__":
    unittest.main()
