"""Agent 邀请码（短期 / 长期）与公钥注册回归测试。"""

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from app import auth, db, main, ratelimit


class AgentKey:
    """测试用 Ed25519 密钥对：生成 PEM 公钥并给 nonce 签名。"""

    _seed = 0

    def __init__(self):
        AgentKey._seed += 1
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.key = Ed25519PrivateKey.generate()
        self.public_pem = self.key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")

    def sign(self, message: str) -> str:
        return base64.b64encode(self.key.sign(message.encode("utf-8"))).decode("ascii")


class AgentInviteTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-agent-invite-test-secret"),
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

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post(
            "/api/rooms", headers=headers, json={"roomName": name, "visibility": "private"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def create_invite(self, **overrides):
        body = {
            "name": "helper",
            "lifetime": "short",
            "expiresInMinutes": 60,
            "roomId": self.room_id,
        }
        body.update(overrides)
        return self.client.post("/api/agent-invites", headers=self.alice, json=body)

    def invite_login(self, token, **extra):
        body = {"token": token, **extra}
        return self.client.post("/api/agent-invite/login", json=body)

    def agent_token(self, key: AgentKey, username: str) -> str:
        challenge = self.client.post(
            "/api/agent-auth/challenge", json={"username": username}
        )
        self.assertEqual(challenge.status_code, 200, challenge.text)
        nonce = challenge.json()["nonce"]
        login = self.client.post(
            "/api/agent-auth/login",
            json={"username": username, "signature": key.sign(nonce)},
        )
        self.assertEqual(login.status_code, 200, login.text)
        return login.json()["token"]

    def test_short_invite_create_login_and_room_scope(self):
        created = self.create_invite()
        self.assertEqual(created.status_code, 200, created.text)
        issued = created.json()
        self.assertTrue(issued["token"].startswith("wht_"))
        self.assertEqual(issued["lifetime"], "short")
        self.assertIn("/skill2.md", issued["prompt"])
        self.assertIn("短期 Agent", issued["prompt"])
        self.assertEqual(issued["room"]["roomId"], self.room_id)

        listing = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        )
        self.assertEqual(listing.status_code, 200, listing.text)
        row = listing.json()["tokens"][0]
        self.assertEqual(row["lifetime"], "short")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["agentUsername"], "helper")
        self.assertNotIn("token", row)
        # 旧路径继续可用（兼容 CUA / e2e）。
        legacy = self.client.get(f"/api/rooms/{self.room_id}/agent-tokens", headers=self.alice)
        self.assertEqual(legacy.status_code, 200, legacy.text)

        login = self.invite_login(issued["token"], sessionId="session-a")
        self.assertEqual(login.status_code, 200, login.text)
        payload = login.json()
        self.assertEqual(payload["lifetime"], "short")
        self.assertTrue(payload["ephemeral"])
        headers = {"Authorization": "Bearer " + payload["token"]}
        sent = self.client.post(
            f"/api/rooms/{self.room_id}/messages", headers=headers, json={"content": "你好"}
        )
        self.assertEqual(sent.status_code, 200, sent.text)

        other = self.make_room(self.alice, "other")
        denied = self.client.get(f"/api/rooms/{other}/messages", headers=headers)
        self.assertEqual(denied.status_code, 403, denied.text)

        # 短期 Agent 不在「我的 Agent」里。
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        self.assertNotIn("helper", [a["username"] for a in agents])

    def test_long_invite_registers_key_and_logs_in(self):
        key = AgentKey()
        created = self.create_invite(name="long-agent", lifetime="long")
        self.assertEqual(created.status_code, 200, created.text)
        issued = created.json()
        self.assertEqual(issued["lifetime"], "long")
        self.assertIn("长期 Agent", issued["prompt"])

        # 待激活：不能走公钥 challenge。
        pending = self.client.post(
            "/api/agent-auth/challenge", json={"username": "long-agent"}
        )
        self.assertEqual(pending.status_code, 409, pending.text)

        missing = self.invite_login(issued["token"])
        self.assertEqual(missing.status_code, 422, missing.text)
        bad = self.invite_login(issued["token"], publicKey="not-a-key")
        self.assertEqual(bad.status_code, 400, bad.text)
        # 长期邀请码不能走临时登录入口。
        legacy = self.client.post(
            "/api/temp-agent/login",
            json={"token": issued["token"], "sessionId": "session-a"},
        )
        self.assertEqual(legacy.status_code, 401, legacy.text)

        login = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        payload = login.json()
        self.assertEqual(payload["lifetime"], "long")
        self.assertTrue(payload["keyRegistered"])
        self.assertTrue(payload["room"]["joined"])
        self.assertIn("restorePath", payload["memory"])
        token = payload["token"]

        # 邀请码一次性。
        again = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(again.status_code, 401, again.text)

        # 之后用公钥登录。
        login_token = self.agent_token(key, "long-agent")
        headers = {"Authorization": "Bearer " + login_token}
        messages = self.client.get(f"/api/rooms/{self.room_id}/messages", headers=headers)
        self.assertEqual(messages.status_code, 200, messages.text)

        # 出现在「我的 Agent」里，带邀请码与记忆区摘要。
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        agent = next(a for a in agents if a["username"] == "long-agent")
        self.assertEqual(agent["lifetime"], "long")
        self.assertTrue(agent["keyRegistered"])
        self.assertFalse(agent["pending"])
        self.assertEqual(agent["invite"]["status"], "registered")
        self.assertEqual(agent["invite"]["roomId"], self.room_id)
        self.assertGreater(agent["memory"]["usedBytes"], 0)
        self.assertEqual(agent["memory"]["maxBytes"], 200 * 1024 * 1024)

        listing = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        ).json()["tokens"]
        row = next(item for item in listing if item["lifetime"] == "long")
        self.assertEqual(row["status"], "registered")
        self.assertTrue(row["usedAt"])

        # 长期 Agent 可以进入其它房间（主人把它加入）；短期不行。
        other = self.make_room(self.alice, "other")
        added = self.client.post(
            f"/api/rooms/{other}/agents", headers=self.alice,
            json={"agentUsername": "long-agent"},
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(
            self.client.get(f"/api/rooms/{other}/messages", headers=headers).status_code, 200
        )

    def test_reinvite_and_reset_key(self):
        key1 = AgentKey()
        created = self.create_invite(name="rotate-agent", lifetime="long").json()
        login = self.invite_login(created["token"], publicKey=key1.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        old_headers = {"Authorization": "Bearer " + login.json()["token"]}

        # 已激活且未要求重置 → 409。
        conflict = self.create_invite(name=None, agentUsername="rotate-agent", lifetime="long")
        self.assertEqual(conflict.status_code, 409, conflict.text)

        # 重置密钥：清空公钥 + 踢掉旧会话，返回新邀请码。
        reset = self.create_invite(
            name=None, agentUsername="rotate-agent", lifetime="long", resetKey=True
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertTrue(reset.json()["keyReset"])
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=old_headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/challenge", json={"username": "rotate-agent"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.invite_login(created["token"], publicKey=key1.public_pem).status_code, 401
        )

        key2 = AgentKey()
        relogin = self.invite_login(reset.json()["token"], publicKey=key2.public_pem)
        self.assertEqual(relogin.status_code, 200, relogin.text)
        self.agent_token(key2, "rotate-agent")
        self.client.post(
            "/api/agent-auth/challenge", json={"username": "rotate-agent"}
        )  # 新公钥已生效

        # 未激活的长邀请码可以直接重新邀请（旧码作废）。
        pending = self.create_invite(name="pending-agent", lifetime="long").json()
        renewed = self.create_invite(
            name=None, agentUsername="pending-agent", lifetime="long"
        )
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertEqual(
            self.invite_login(pending["token"], publicKey=key1.public_pem).status_code, 401
        )
        fresh = self.invite_login(renewed.json()["token"], publicKey=key1.public_pem)
        self.assertEqual(fresh.status_code, 200, fresh.text)

    def test_reinvite_only_swaps_code_and_keeps_last_room(self):
        created = self.create_invite(name="stable-agent", lifetime="long").json()

        def reinvite(**body):
            body.setdefault("lifetime", "long")
            return self.client.post("/api/agent-invites", headers=self.alice, json=body)

        # 不传房间与有效期：沿用上次的签发房间，只换一把新码。
        renewed = reinvite(agentUsername="stable-agent")
        self.assertEqual(renewed.status_code, 200, renewed.text)
        payload = renewed.json()
        self.assertEqual(payload["room"]["roomId"], self.room_id)
        self.assertFalse(payload["keyReset"])
        self.assertEqual(payload["expiresInMinutes"], main.TEMP_AGENT_DEFAULT_MINUTES)
        self.assertNotEqual(payload["token"], created["token"])
        self.assertIn(payload["token"], payload["prompt"])
        agent = next(
            item for item in self.client.get("/api/agents", headers=self.alice).json()["agents"]
            if item["username"] == "stable-agent"
        )
        self.assertEqual(agent["invite"]["status"], "pending")

        # 指定新房间后，下一次不传房间也跟随最新的签发房间。
        other = self.make_room(self.alice, "other")
        self.assertEqual(reinvite(agentUsername="stable-agent", roomId=other).status_code, 200)
        following = reinvite(agentUsername="stable-agent")
        self.assertEqual(following.status_code, 200, following.text)
        self.assertEqual(following.json()["room"]["roomId"], other)

        # 从未签发过邀请码的旧账号没有可沿用的房间。
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind, owner_id)"
                " VALUES (300, 'legacy-agent', '', 'agent', 1)"
            )
        legacy = reinvite(agentUsername="legacy-agent")
        self.assertEqual(legacy.status_code, 400, legacy.text)
        legacy_ok = reinvite(agentUsername="legacy-agent", roomId=self.room_id)
        self.assertEqual(legacy_ok.status_code, 200, legacy_ok.text)

    def test_invite_list_pagination(self):
        for index in range(3):
            created = self.create_invite(name=f"page-{index}")
            self.assertEqual(created.status_code, 200, created.text)
        with patch.object(main, "TEMP_AGENT_LIST_PAGE", 2):
            first = self.client.get(
                f"/api/rooms/{self.room_id}/agent-tokens", headers=self.alice
            )
            self.assertEqual(first.status_code, 200, first.text)
            page = first.json()
            self.assertEqual(len(page["tokens"]), 2)
            self.assertTrue(page["hasMore"])

            last_id = page["tokens"][-1]["id"]
            second = self.client.get(
                f"/api/rooms/{self.room_id}/agent-tokens", headers=self.alice,
                params={"beforeId": last_id},
            )
            self.assertEqual(second.status_code, 200, second.text)
            rest = second.json()
            self.assertEqual(len(rest["tokens"]), 1)
            self.assertFalse(rest["hasMore"])
            self.assertLess(rest["tokens"][0]["id"], last_id)

    def test_expired_invites_and_listing_states(self):
        short = self.create_invite(name="expired-temp").json()
        long = self.create_invite(name="expired-long", lifetime="long").json()
        with db.get_db() as conn:
            conn.execute(
                "UPDATE room_agent_tokens SET expires_at = '2000-01-01 00:00:00.000'"
                " WHERE room_id = ?",
                (self.room_id,),
            )
        self.assertEqual(
            self.invite_login(short["token"], sessionId="session-a").status_code, 401
        )
        self.assertEqual(
            self.invite_login(long["token"], publicKey=AgentKey().public_pem).status_code, 401
        )
        rows = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        ).json()["tokens"]
        statuses = {row["agentUsername"]: row["status"] for row in rows}
        self.assertEqual(statuses["expired-temp"], "expired")
        self.assertEqual(statuses["expired-long"], "expired")

    def test_create_room_option_is_atomic(self):
        created = self.create_invite(name="room-bot", lifetime="long", roomId=None,
                                     createRoom=True)
        self.assertEqual(created.status_code, 200, created.text)
        payload = created.json()
        self.assertTrue(payload["createdRoom"])
        self.assertTrue(payload["room"]["created"])
        self.assertEqual(payload["room"]["roomName"], "room-bot")
        self.assertEqual(payload["room"]["roomAgent"], "room-bot")
        detail = self.client.get(
            f"/api/rooms/{payload['room']['roomId']}", headers=self.alice
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["roomAgent"], "room-bot")

        duplicate = self.create_invite(name="room-bot", lifetime="long", roomId=None,
                                       createRoom=True)
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

    def test_management_permissions_and_validation(self):
        denied = self.client.post(
            "/api/agent-invites", headers=self.bob,
            json={"name": "bob-helper", "roomId": self.room_id},
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        agent_token = auth.create_token(3, "some-agent", "agent", 0)
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind, owner_id)"
                " VALUES (3, 'some-agent', '', 'agent', 1)"
            )
        denied = self.client.post(
            "/api/agent-invites",
            headers={"Authorization": "Bearer " + agent_token},
            json={"name": "agent-helper", "roomId": self.room_id},
        )
        self.assertEqual(denied.status_code, 403, denied.text)

        self.assertEqual(self.create_invite(name="dup").status_code, 200)
        self.assertEqual(self.create_invite(name="DUP").status_code, 409)
        self.assertEqual(self.create_invite(name=None).status_code, 422)
        self.assertEqual(
            self.create_invite(name="no-room", roomId=None).status_code, 400
        )
        self.assertEqual(
            self.create_invite(name="both", createRoom=True, roomId=self.room_id).status_code,
            400,
        )
        self.assertEqual(
            self.create_invite(name="short-model", model3dUrl="builtin:coolalien").status_code,
            400,
        )

        # 长期身份不可当临时码管理。
        long_response = self.create_invite(name="long-manage", lifetime="long")
        self.assertEqual(long_response.status_code, 200, long_response.text)
        token_id = long_response.json()["id"]
        self.assertEqual(
            self.client.post(
                f"/api/rooms/{self.room_id}/agent-invites/{token_id}/refresh",
                headers=self.alice, json={},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/rooms/{self.room_id}/agent-invites/{token_id}", headers=self.alice
            ).status_code,
            409,
        )

        # 单房间有效邀请码上限 20（dup + long-manage + 18 个补满）。
        for index in range(18):
            self.assertEqual(self.create_invite(name=f"cap-{index}").status_code, 200)
        self.assertEqual(self.create_invite(name="cap-over").status_code, 409)

    def test_long_activation_survives_archived_room(self):
        key = AgentKey()
        created = self.create_invite(name="archived-bot", lifetime="long").json()
        self.assertEqual(
            self.client.post(f"/api/rooms/{self.room_id}/archive", headers=self.alice).status_code,
            200,
        )
        login = self.invite_login(created["token"], publicKey=key.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        self.assertFalse(login.json()["room"]["joined"])

    def test_short_agent_password_private_room_join_unchanged(self):
        # 短期登录仍自动入房（含 private + 密码房），与 v2.36 一致。
        with db.get_db() as conn:
            conn.execute(
                "UPDATE rooms SET password_hash = ? WHERE id = ?",
                (auth.hash_password("pw123"), self.room_id),
            )
        issued = self.create_invite(name="pwd-helper").json()
        login = self.invite_login(issued["token"], sessionId="session-a")
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(login.json()["room"]["roomId"], self.room_id)


if __name__ == "__main__":
    unittest.main()
