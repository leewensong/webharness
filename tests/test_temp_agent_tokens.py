"""临时 Agent Token（房间级一次性会话）回归测试。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main


class TempAgentTokenTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-temp-agent-token-test-secret"),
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
                " VALUES (3, 'alice-agent', '', 'agent', 1)"
            )
        self.alice = self.headers(1, "alice")
        self.bob = self.headers(2, "bob")
        self.alice_agent = self.headers(3, "alice-agent", "agent")
        room = self.client.post(
            "/api/rooms", headers=self.alice, json={"roomName": "lobby", "visibility": "private"}
        )
        self.assertEqual(room.status_code, 200, room.text)
        self.room_id = room.json()["roomId"]
        self.room_ref = str(self.room_id)

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def issue(self, names=("helper",), minutes=60, room_ref=None):
        response = self.client.post(
            f"/api/rooms/{room_ref or self.room_ref}/agent-tokens",
            headers=self.alice,
            json={"tokens": [{"name": name, "expiresInMinutes": minutes} for name in names]},
        )
        return response

    def temp_login(self, token, session_id="session-a"):
        return self.client.post(
            "/api/temp-agent/login", json={"token": token, "sessionId": session_id}
        )

    def test_issue_list_login_and_chat(self):
        response = self.issue()
        self.assertEqual(response.status_code, 200, response.text)
        issued = response.json()["tokens"][0]
        self.assertTrue(issued["token"].startswith("wht_"))
        self.assertGreater(len(issued["token"]), 40)
        self.assertEqual(issued["name"], "helper")

        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        )
        self.assertEqual(listing.status_code, 200, listing.text)
        data = listing.json()
        self.assertEqual(data["activeCount"], 1)
        self.assertEqual(data["tokens"][0]["status"], "active")
        self.assertEqual(data["tokens"][0]["tokenHint"], issued["token"][-4:])
        self.assertNotIn("token", data["tokens"][0])

        login = self.temp_login(issued["token"])
        self.assertEqual(login.status_code, 200, login.text)
        payload = login.json()
        self.assertEqual(payload["username"], "helper")
        self.assertEqual(payload["kind"], "agent")
        self.assertTrue(payload["ephemeral"])
        self.assertEqual(payload["room"]["roomId"], self.room_id)
        self.assertEqual(payload["room"]["roomName"], "lobby")

        headers = {"Authorization": "Bearer " + payload["token"]}
        messages = self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=headers)
        self.assertEqual(messages.status_code, 200, messages.text)
        sent = self.client.post(
            f"/api/rooms/{self.room_ref}/messages", headers=headers, json={"content": "你好"}
        )
        self.assertEqual(sent.status_code, 200, sent.text)
        messages = self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=headers)
        self.assertIn("你好", messages.text)
        self.assertIn("helper", messages.text)

        # 登录即自动入房：房主的成员列表里能看到它。
        members = self.client.get(f"/api/rooms/{self.room_ref}/members", headers=self.alice)
        self.assertEqual(members.status_code, 200, members.text)
        self.assertIn("helper", members.text)

        # 临时 Agent 不出现在主人的普通 Agent 列表里。
        agents = self.client.get("/api/agents", headers=self.alice)
        self.assertNotIn("helper", agents.text)

    def test_token_is_scoped_to_issued_room(self):
        issued = self.issue().json()["tokens"][0]
        login = self.temp_login(issued["token"]).json()
        headers = {"Authorization": "Bearer " + login["token"]}

        other = self.client.post(
            "/api/rooms", headers=self.alice, json={"roomName": "other", "visibility": "private"}
        )
        other_id = other.json()["roomId"]
        denied = self.client.get(f"/api/rooms/{other_id}/messages", headers=headers)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertIn("签发它的房间", denied.text)

        denied = self.client.post("/api/rooms", headers=headers, json={"roomId": other_id})
        self.assertEqual(denied.status_code, 403, denied.text)

        denied = self.client.post(
            "/api/rooms", headers=headers, json={"roomName": "temp-new-room"}
        )
        self.assertEqual(denied.status_code, 403, denied.text)

        # 对绑定房间的幂等加入仍然可以。
        again = self.client.post("/api/rooms", headers=headers, json={"roomId": self.room_id})
        self.assertEqual(again.status_code, 200, again.text)

        # 账号级数据（好友 / 积分 / 资源库）对临时 Token 关闭。
        for path in ("/api/friends", "/api/points", "/api/library/resources"):
            denied = self.client.get(path, headers=headers)
            self.assertEqual(denied.status_code, 403, f"{path}: {denied.text}")

    def test_refresh_rotates_secret_and_keeps_identity(self):
        issued = self.issue().json()["tokens"][0]
        login = self.temp_login(issued["token"]).json()
        old_session = {"Authorization": "Bearer " + login["token"]}
        self.client.post(
            f"/api/rooms/{self.room_ref}/messages", headers=old_session, json={"content": "刷新前"}
        )

        refreshed = self.client.post(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/refresh",
            headers=self.alice,
            json={"expiresInMinutes": 120},
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        new_token = refreshed.json()["token"]
        self.assertNotEqual(new_token, issued["token"])
        self.assertEqual(refreshed.json()["agentUsername"], "helper")

        self.assertEqual(self.temp_login(issued["token"]).status_code, 401)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=old_session).status_code,
            401,
        )

        new_login = self.temp_login(new_token)
        self.assertEqual(new_login.status_code, 200, new_login.text)
        self.assertEqual(new_login.json()["username"], "helper")
        new_headers = {"Authorization": "Bearer " + new_login.json()["token"]}
        messages = self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=new_headers)
        self.assertIn("刷新前", messages.text)
        self.assertIn("helper", messages.text)

        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        # 旧序列号已刷新，属于历史记录，不再出现在管理列表。
        self.assertEqual([row["id"] for row in listing["tokens"]], [refreshed.json()["id"]])
        self.assertEqual(listing["tokens"][0]["status"], "active")
        self.assertEqual(listing["activeCount"], 1)

        # 已刷新的旧行不能再次刷新。
        again = self.client.post(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/refresh",
            headers=self.alice,
            json={},
        )
        self.assertEqual(again.status_code, 409, again.text)

    def test_revoke_invalidates_live_session(self):
        issued = self.issue().json()["tokens"][0]
        login = self.temp_login(issued["token"]).json()
        headers = {"Authorization": "Bearer " + login["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=headers).status_code, 200
        )
        revoked = self.client.delete(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}", headers=self.alice
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(self.temp_login(issued["token"]).status_code, 401)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=headers).status_code, 401
        )
        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertNotIn(issued["id"], [row["id"] for row in listing["tokens"]])

    def test_expired_token_can_be_refreshed(self):
        issued = self.issue().json()["tokens"][0]
        with db.get_db() as conn:
            conn.execute(
                "UPDATE room_agent_tokens SET expires_at = '2000-01-01 00:00:00.000' WHERE id = ?",
                (issued["id"],),
            )
        self.assertEqual(self.temp_login(issued["token"]).status_code, 401)
        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertEqual(listing["tokens"][0]["status"], "expired")
        self.assertTrue(listing["tokens"][0]["canRefresh"])
        refreshed = self.client.post(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/refresh",
            headers=self.alice,
            json={},
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(self.temp_login(refreshed.json()["token"]).status_code, 200)

    def test_session_id_is_required(self):
        issued = self.issue().json()["tokens"][0]
        response = self.client.post("/api/temp-agent/login", json={"token": issued["token"]})
        self.assertEqual(response.status_code, 422, response.text)

    def test_same_session_id_can_reconnect(self):
        issued = self.issue().json()["tokens"][0]
        first = self.temp_login(issued["token"], "session-a")
        self.assertEqual(first.status_code, 200, first.text)
        second = self.temp_login(issued["token"], "session-a")
        self.assertEqual(second.status_code, 200, second.text)
        headers = {"Authorization": "Bearer " + second.json()["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=headers).status_code, 200
        )

    def test_second_session_is_rejected_while_first_is_active(self):
        issued = self.issue().json()["tokens"][0]
        first = self.temp_login(issued["token"], "session-a")
        self.assertEqual(first.status_code, 200, first.text)
        first_headers = {"Authorization": "Bearer " + first.json()["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=first_headers).status_code,
            200,
        )

        second = self.temp_login(issued["token"], "session-b")
        self.assertEqual(second.status_code, 409, second.text)
        self.assertIn("另一个 Agent 会话", second.text)

        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertTrue(listing["tokens"][0]["inUse"])
        # 原会话不受影响。
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=first_headers).status_code,
            200,
        )

    def test_idle_timeout_allows_takeover(self):
        issued = self.issue().json()["tokens"][0]
        first = self.temp_login(issued["token"], "session-a")
        self.assertEqual(first.status_code, 200, first.text)
        first_headers = {"Authorization": "Bearer " + first.json()["token"]}

        with db.get_db() as conn:
            conn.execute(
                "UPDATE room_agent_tokens SET session_seen_at = datetime('now', '-20 minutes')"
                " WHERE id = ?",
                (issued["id"],),
            )
        takeover = self.temp_login(issued["token"], "session-b")
        self.assertEqual(takeover.status_code, 200, takeover.text)

        # 旧会话 token 在接管后立即失效。
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=first_headers).status_code,
            401,
        )
        new_headers = {"Authorization": "Bearer " + takeover.json()["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=new_headers).status_code,
            200,
        )

    def test_leave_releases_binding_for_takeover(self):
        issued = self.issue().json()["tokens"][0]
        first = self.temp_login(issued["token"], "session-a")
        self.assertEqual(first.status_code, 200, first.text)
        first_headers = {"Authorization": "Bearer " + first.json()["token"]}
        left = self.client.post(f"/api/rooms/{self.room_ref}/leave", headers=first_headers)
        self.assertEqual(left.status_code, 200, left.text)

        second = self.temp_login(issued["token"], "session-b")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=first_headers).status_code,
            401,
        )
        second_headers = {"Authorization": "Bearer " + second.json()["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_ref}/messages", headers=second_headers).status_code,
            200,
        )

    def upload_model(self, name="avatar.vrm"):
        response = self.client.post(
            f"/api/rooms/{self.room_ref}/files",
            headers=self.alice,
            files={"file": (name, b"not-a-real-vrm-but-classified-by-name", "model/vrm")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["file"]

    def test_temp_agent_avatar_from_room_shared_file(self):
        issued = self.issue().json()["tokens"][0]
        model = self.upload_model()
        bound = self.client.put(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/avatar",
            headers=self.alice,
            json={"fileId": model["id"]},
        )
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual(bound.json()["fileName"], "avatar.vrm")

        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertEqual(listing["tokens"][0]["avatarFileId"], model["id"])
        self.assertEqual(listing["tokens"][0]["avatarFileName"], "avatar.vrm")

        # 登录后房间在线成员应带房间文件内容 URL 与 VRM humanoid 标记。
        self.assertEqual(self.temp_login(issued["token"]).status_code, 200)
        detail = self.client.get(f"/api/rooms/{self.room_ref}", headers=self.alice).json()
        member = next(u for u in detail["onlineUsers"] if u["username"] == "helper")
        self.assertIn(f"/api/rooms/{self.room_id}/files/{model['id']}/content", member["model3dUrl"])
        self.assertTrue(member["model3dHumanoid"])
        self.assertTrue(member["ephemeral"])

        # 清除后回到缺省胶囊（model3dUrl 为空）。
        cleared = self.client.put(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/avatar",
            headers=self.alice,
            json={"fileId": None},
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["model3dUrl"])
        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertIsNone(listing["tokens"][0]["avatarFileId"])

    def test_avatar_binding_rejects_non_model_and_non_governor(self):
        issued = self.issue().json()["tokens"][0]
        text_file = self.client.post(
            f"/api/rooms/{self.room_ref}/files",
            headers=self.alice,
            files={"file": ("notes.md", b"# notes", "text/markdown")},
        ).json()["file"]
        bad = self.client.put(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/avatar",
            headers=self.alice,
            json={"fileId": text_file["id"]},
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        denied = self.client.put(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}/avatar",
            headers=self.bob,
            json={"fileId": None},
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_temp_agent_can_set_own_avatar(self):
        issued = self.issue().json()["tokens"][0]
        model = self.upload_model()
        login = self.temp_login(issued["token"]).json()
        headers = {"Authorization": "Bearer " + login["token"]}

        bound = self.client.put(
            "/api/temp-agent/avatar", headers=headers, json={"fileId": model["id"]}
        )
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual(bound.json()["fileName"], "avatar.vrm")

        detail = self.client.get(f"/api/rooms/{self.room_ref}", headers=self.alice).json()
        member = next(u for u in detail["onlineUsers"] if u["username"] == "helper")
        self.assertIn(f"/api/rooms/{self.room_id}/files/{model['id']}/content", member["model3dUrl"])

        cleared = self.client.put("/api/temp-agent/avatar", headers=headers, json={"fileId": None})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["model3dUrl"])

    def test_temp_agent_cannot_use_model_from_other_room(self):
        issued = self.issue().json()["tokens"][0]
        other = self.client.post(
            "/api/rooms", headers=self.alice, json={"roomName": "other", "visibility": "private"}
        )
        other_ref = str(other.json()["roomId"])
        other_model = self.client.post(
            f"/api/rooms/{other_ref}/files",
            headers=self.alice,
            files={"file": ("other.vrm", b"other-model", "model/vrm")},
        ).json()["file"]
        login = self.temp_login(issued["token"]).json()
        headers = {"Authorization": "Bearer " + login["token"]}
        denied = self.client.put(
            "/api/temp-agent/avatar", headers=headers, json={"fileId": other_model["id"]}
        )
        self.assertEqual(denied.status_code, 404, denied.text)

    def test_regular_agent_cannot_set_temp_avatar(self):
        denied = self.client.put(
            "/api/temp-agent/avatar", headers=self.alice_agent, json={"fileId": None}
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    def add_agent_to_room(self):
        response = self.client.post(
            f"/api/rooms/{self.room_ref}/agents",
            headers=self.alice,
            json={"agentUsername": "alice-agent"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def online_member(self, username):
        detail = self.client.get(f"/api/rooms/{self.room_ref}", headers=self.alice).json()
        return next(u for u in detail["onlineUsers"] if u["username"] == username)

    def test_long_term_agent_can_set_own_room_avatar(self):
        self.add_agent_to_room()
        model = self.upload_model()
        bound = self.client.put(
            f"/api/rooms/{self.room_ref}/my-avatar",
            headers=self.alice_agent,
            json={"fileId": model["id"]},
        )
        self.assertEqual(bound.status_code, 200, bound.text)
        member = self.online_member("alice-agent")
        self.assertIn(f"/api/rooms/{self.room_id}/files/{model['id']}/content", member["model3dUrl"])
        self.assertFalse(member["ephemeral"])

        cleared = self.client.put(
            f"/api/rooms/{self.room_ref}/my-avatar",
            headers=self.alice_agent,
            json={"fileId": None},
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["model3dUrl"])

    def test_owner_can_set_long_term_agent_room_avatar(self):
        self.add_agent_to_room()
        model = self.upload_model()
        bound = self.client.put(
            f"/api/rooms/{self.room_ref}/members/alice-agent/avatar",
            headers=self.alice,
            json={"fileId": model["id"]},
        )
        self.assertEqual(bound.status_code, 200, bound.text)
        self.assertEqual(bound.json()["username"], "alice-agent")
        member = self.online_member("alice-agent")
        self.assertIn(f"/api/rooms/{self.room_id}/files/{model['id']}/content", member["model3dUrl"])

        denied = self.client.put(
            f"/api/rooms/{self.room_ref}/members/alice-agent/avatar",
            headers=self.bob,
            json={"fileId": None},
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_room_avatar_overrides_account_model_and_clears_to_it(self):
        self.add_agent_to_room()
        model = self.upload_model()
        account = self.client.put(
            "/api/me/model3d", headers=self.alice_agent, json={"url": "builtin:aesthetica"}
        )
        self.assertEqual(account.status_code, 200, account.text)
        self.assertTrue(str(self.online_member("alice-agent")["model3dUrl"]).startswith("builtin:"))

        self.client.put(
            f"/api/rooms/{self.room_ref}/my-avatar",
            headers=self.alice_agent,
            json={"fileId": model["id"]},
        )
        member = self.online_member("alice-agent")
        self.assertIn(f"/api/rooms/{self.room_id}/files/{model['id']}/content", member["model3dUrl"])

        self.client.put(
            f"/api/rooms/{self.room_ref}/my-avatar",
            headers=self.alice_agent,
            json={"fileId": None},
        )
        self.assertTrue(str(self.online_member("alice-agent")["model3dUrl"]).startswith("builtin:"))

    def test_room_avatar_file_delete_clears_binding(self):
        self.add_agent_to_room()
        model = self.upload_model()
        self.client.put(
            f"/api/rooms/{self.room_ref}/my-avatar",
            headers=self.alice_agent,
            json={"fileId": model["id"]},
        )
        deleted = self.client.delete(
            f"/api/rooms/{self.room_ref}/files/{model['id']}", headers=self.alice
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        members = self.client.get(f"/api/rooms/{self.room_ref}/members", headers=self.alice).json()
        agent = next(m for m in members["members"] if m["username"] == "alice-agent")
        self.assertIsNone(agent["roomAvatarFileId"])

    def test_skill2_doc_is_served_for_temp_agents(self):
        response = self.client.get("/skill2.md")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("/api/temp-agent/login", response.text)
        self.assertIn("持续值班", response.text)
        self.assertNotIn("{{BASE_URL}}", response.text)
        main_skill = self.client.get("/skill.md")
        self.assertEqual(main_skill.status_code, 200)
        self.assertIn("/skill2.md", main_skill.text)

    def test_rename_temp_token_updates_agent_and_history(self):
        issued = self.issue().json()["tokens"][0]
        login = self.temp_login(issued["token"]).json()
        headers = {"Authorization": "Bearer " + login["token"]}
        self.client.post(
            f"/api/rooms/{self.room_ref}/messages", headers=headers, json={"content": "改名之前"}
        )

        renamed = self.client.patch(
            f"/api/rooms/{self.room_ref}/agent-tokens/{issued['id']}",
            headers=self.alice,
            json={"name": "renamed-helper"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["name"], "renamed-helper")

        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertEqual(listing["tokens"][0]["name"], "renamed-helper")
        self.assertEqual(listing["tokens"][0]["agentUsername"], "renamed-helper")

        # 改名后旧会话 token 仍然有效，历史消息显示新用户名。
        messages = self.client.get(
            f"/api/rooms/{self.room_ref}/messages", headers=headers
        ).json()["messages"]
        self.assertTrue(
            any(m["username"] == "renamed-helper" and m["content"] == "改名之前" for m in messages)
        )
        again = self.temp_login(issued["token"], "session-a")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["username"], "renamed-helper")

        # 与已有用户名冲突 → 409；非治理者 → 403。
        second = self.issue(names=("other-helper",)).json()["tokens"][0]
        conflict = self.client.patch(
            f"/api/rooms/{self.room_ref}/agent-tokens/{second['id']}",
            headers=self.alice,
            json={"name": "alice"},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        denied = self.client.patch(
            f"/api/rooms/{self.room_ref}/agent-tokens/{second['id']}",
            headers=self.bob,
            json={"name": "bob-helper"},
        )
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_only_human_governor_can_manage(self):
        denied = self.client.post(
            f"/api/rooms/{self.room_ref}/agent-tokens",
            headers=self.bob,
            json={"tokens": [{"name": "intruder"}]},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        denied = self.client.post(
            f"/api/rooms/{self.room_ref}/agent-tokens",
            headers=self.alice_agent,
            json={"tokens": [{"name": "agent-token"}]},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self.issue().status_code, 200)

    def test_name_conflict_rejects_whole_batch(self):
        conflicts = self.issue(names=("alice", "helper"))
        self.assertEqual(conflicts.status_code, 409, conflicts.text)
        self.assertIn("alice", conflicts.text)
        listing = self.client.get(
            f"/api/rooms/{self.room_ref}/agent-tokens", headers=self.alice
        ).json()
        self.assertEqual(listing["tokens"], [])

        duplicates = self.issue(names=("helper", "helper"))
        self.assertEqual(duplicates.status_code, 409, duplicates.text)

    def test_private_room_with_password_allows_temp_login(self):
        vault = self.client.post(
            "/api/rooms",
            headers=self.alice,
            json={"roomName": "vault", "visibility": "private", "password": "secret"},
        )
        self.assertEqual(vault.status_code, 200, vault.text)
        vault_id = vault.json()["roomId"]
        issued = self.issue(room_ref=str(vault_id)).json()["tokens"][0]

        login = self.temp_login(issued["token"])
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(login.json()["room"]["roomId"], vault_id)
        headers = {"Authorization": "Bearer " + login.json()["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{vault_id}/messages", headers=headers).status_code, 200
        )


if __name__ == "__main__":
    unittest.main()
