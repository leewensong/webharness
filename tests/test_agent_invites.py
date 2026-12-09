"""Agent 邀请码（房间 / 账号级）与公钥注册、兼容旧注册方式的回归测试。"""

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
            "scope": "room",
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

    def test_room_agent_invite_login_and_room_scope(self):
        created = self.create_invite()
        self.assertEqual(created.status_code, 200, created.text)
        issued = created.json()
        self.assertTrue(issued["token"].startswith("wht_"))
        self.assertEqual(issued["scope"], "room")
        # 兼容字段：房间 Agent 对应旧的 short。
        self.assertEqual(issued["lifetime"], "short")
        self.assertIn("/skill2.md", issued["prompt"])
        self.assertIn("只能访问房间「lobby」", issued["prompt"])
        self.assertIn("登记公钥", issued["prompt"])
        self.assertIn("alice", issued["prompt"])
        self.assertEqual(issued["room"]["roomId"], self.room_id)

        listing = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        )
        self.assertEqual(listing.status_code, 200, listing.text)
        row = listing.json()["tokens"][0]
        self.assertEqual(row["scope"], "room")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["agentUsername"], "helper")
        self.assertNotIn("token", row)
        self.assertTrue(row["canReinvite"])
        # 旧路径继续可用（兼容 CUA / e2e）。
        legacy = self.client.get(f"/api/rooms/{self.room_id}/agent-tokens", headers=self.alice)
        self.assertEqual(legacy.status_code, 200, legacy.text)

        # sessionId 可省略：服务器生成并在响应里返回。
        login = self.invite_login(issued["token"])
        self.assertEqual(login.status_code, 200, login.text)
        payload = login.json()
        self.assertEqual(payload["scope"], "room")
        self.assertEqual(payload["auth"], "invite")
        self.assertTrue(payload["ephemeral"])
        self.assertTrue(payload["sessionId"])
        self.assertIn("restorePath", payload["memory"])
        headers = {"Authorization": "Bearer " + payload["token"]}
        sent = self.client.post(
            f"/api/rooms/{self.room_id}/messages", headers=headers, json={"content": "你好"}
        )
        self.assertEqual(sent.status_code, 200, sent.text)

        other = self.make_room(self.alice, "other")
        denied = self.client.get(f"/api/rooms/{other}/messages", headers=headers)
        self.assertEqual(denied.status_code, 403, denied.text)

        # 房间 Agent 不在「我的 Agent」里，只在房间设置里出现。
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        self.assertNotIn("helper", [a["username"] for a in agents])

    def test_room_agent_registers_key_and_stays_room_scoped(self):
        key = AgentKey()
        issued = self.create_invite(name="room-key-bot").json()
        session = self.invite_login(issued["token"], sessionId="session-a").json()

        # 房间 Agent 也可以在邀请码失效前登记公钥，换取不依赖邀请码的凭据。
        registered = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(registered.status_code, 200, registered.text)
        payload = registered.json()
        self.assertEqual(payload["auth"], "key")
        self.assertEqual(payload["scope"], "room")
        self.assertTrue(payload["keyRegistered"])
        self.assertFalse(payload["keyReplaced"])
        self.assertTrue(payload["room"]["joined"])

        # 登记公钥后改用密钥登录；权限范围不变：仍然只有签发房间。
        token = self.agent_token(key, "room-key-bot")
        headers = {"Authorization": "Bearer " + token}
        self.assertEqual(
            self.client.post(
                f"/api/rooms/{self.room_id}/messages", headers=headers, json={"content": "hi"}
            ).status_code,
            200,
        )
        other = self.make_room(self.alice, "other")
        self.assertEqual(
            self.client.get(f"/api/rooms/{other}/messages", headers=headers).status_code, 403
        )
        # 账号级功能对房间 Agent 关闭，与凭据形态无关。
        self.assertEqual(self.client.get("/api/friends", headers=headers).status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/rooms", headers=headers,
                json={"roomName": "bot-room", "visibility": "private"},
            ).status_code,
            403,
        )
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        self.assertNotIn("room-key-bot", [a["username"] for a in agents])
        row = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        ).json()["tokens"][0]
        self.assertTrue(row["keyRegistered"])
        self.assertEqual(row["status"], "registered")
        self.assertTrue(row["usedAt"])

        # 邀请码在到期前仍可用于会话登录（同一 sessionId 可重复登录，单会话绑定照旧）。
        again = self.invite_login(issued["token"], sessionId="session-a")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["keyRegistered"])
        self.assertEqual(again.json()["auth"], "invite")
        self.assertEqual(
            self.invite_login(issued["token"], sessionId="session-b").status_code, 409
        )

    def test_room_agent_reinvite_resets_key_and_old_session(self):
        key = AgentKey()
        issued = self.create_invite(name="room-rotate").json()
        session = self.invite_login(issued["token"], sessionId="session-a").json()
        self.invite_login(issued["token"], publicKey=key.public_pem)
        old_headers = {"Authorization": "Bearer " + session["token"]}
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=old_headers).status_code,
            200,
        )

        # 房间 Agent 的邀请码只能签发在绑定房间。
        other = self.make_room(self.alice, "other")
        wrong_room = self.create_invite(name=None, agentUsername="room-rotate", roomId=other)
        self.assertEqual(wrong_room.status_code, 400, wrong_room.text)

        # 重新邀请：新码 + Prompt；旧邀请码、旧公钥、旧会话全部失效。
        renewed = self.create_invite(name=None, agentUsername="room-rotate", lang="en")
        self.assertEqual(renewed.status_code, 200, renewed.text)
        payload = renewed.json()
        self.assertTrue(payload["keyReset"])
        self.assertEqual(payload["scope"], "room")
        self.assertEqual(payload["room"]["roomId"], self.room_id)
        self.assertIn(payload["token"], payload["prompt"])
        self.assertIn("/skill2.md", payload["prompt"])
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=old_headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/challenge", json={"username": "room-rotate"}
            ).status_code,
            409,
        )
        self.assertEqual(self.invite_login(issued["token"]).status_code, 401)

        key2 = AgentKey()
        fresh = self.invite_login(payload["token"], publicKey=key2.public_pem)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.agent_token(key2, "room-rotate")

        # 旧客户端的 refresh 入口语义相同（新码 + 重置密钥），并返回 Prompt。
        listing = self.client.get(
            f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
        ).json()["tokens"]
        token_id = next(item["id"] for item in listing if item["agentUsername"] == "room-rotate")
        refreshed = self.client.post(
            f"/api/rooms/{self.room_id}/agent-invites/{token_id}/refresh",
            headers=self.alice, json={},
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertTrue(refreshed.json()["keyReset"])
        self.assertIn("/skill2.md", refreshed.json()["prompt"])
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/challenge", json={"username": "room-rotate"}
            ).status_code,
            409,
        )

    def test_account_invite_registers_key_and_logs_in(self):
        key = AgentKey()
        created = self.create_invite(name="long-agent", scope="account")
        self.assertEqual(created.status_code, 200, created.text)
        issued = created.json()
        self.assertEqual(issued["scope"], "account")
        # 兼容字段：账号级 Agent 对应旧的 long。
        self.assertEqual(issued["lifetime"], "long")
        self.assertIn("任何房间", issued["prompt"])

        # 未登记公钥：不能走公钥 challenge。
        pending = self.client.post(
            "/api/agent-auth/challenge", json={"username": "long-agent"}
        )
        self.assertEqual(pending.status_code, 409, pending.text)

        bad = self.invite_login(issued["token"], publicKey="not-a-key")
        self.assertEqual(bad.status_code, 400, bad.text)
        # 账号级 Agent 也可以只用邀请码登录（拿到随邀请码失效的会话）。
        session = self.invite_login(issued["token"], sessionId="session-a")
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(session.json()["auth"], "invite")
        self.assertFalse(session.json()["keyRegistered"])
        # 旧入口同样接受账号级 Agent 的邀请码（旧脚本 / 旧 Prompt 不必改）。
        legacy = self.client.post(
            "/api/temp-agent/login",
            json={"token": issued["token"], "sessionId": "session-a"},
        )
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(legacy.json()["auth"], "invite")

        login = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        payload = login.json()
        self.assertEqual(payload["scope"], "account")
        self.assertTrue(payload["keyRegistered"])
        self.assertTrue(payload["room"]["joined"])
        self.assertIn("restorePath", payload["memory"])
        token = payload["token"]

        # 邀请码在到期前仍有效：再用同一把码登记同一把公钥不会替换密钥。
        again = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertFalse(again.json()["keyReplaced"])
        self.assertEqual(
            self.client.get(
                f"/api/rooms/{self.room_id}/messages",
                headers={"Authorization": "Bearer " + token},
            ).status_code,
            200,
        )

        # 旧客户端仍可用 lifetime 字段创建账号级 Agent。
        compat = self.create_invite(name="compat-agent", scope=None, lifetime="long")
        self.assertEqual(compat.status_code, 200, compat.text)
        self.assertEqual(compat.json()["scope"], "account")

        login_token = self.agent_token(key, "long-agent")
        headers = {"Authorization": "Bearer " + login_token}
        messages = self.client.get(f"/api/rooms/{self.room_id}/messages", headers=headers)
        self.assertEqual(messages.status_code, 200, messages.text)

        # 出现在「我的 Agent」里，带邀请码与记忆区摘要。
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        agent = next(a for a in agents if a["username"] == "long-agent")
        self.assertEqual(agent["scope"], "account")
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
        row = next(item for item in listing if item["agentUsername"] == "long-agent")
        self.assertEqual(row["scope"], "account")
        self.assertEqual(row["status"], "registered")
        self.assertTrue(row["usedAt"])

        # 账号级 Agent 可以进入其它房间（主人把它加入）；房间 Agent 不行。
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
        created = self.create_invite(name="rotate-agent", scope="account").json()
        login = self.invite_login(created["token"], publicKey=key1.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        old_headers = {"Authorization": "Bearer " + login.json()["token"]}

        # 重新邀请总是重置密钥：旧邀请码、旧公钥与旧会话立即失效，返回新邀请码。
        reset = self.create_invite(name=None, agentUsername="rotate-agent")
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

        # 尚未登记公钥的 Agent 也可以直接重新邀请（旧码作废）。
        pending = self.create_invite(name="pending-agent", scope="account").json()
        renewed = self.create_invite(name=None, agentUsername="pending-agent")
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertFalse(renewed.json()["keyReset"])
        self.assertEqual(
            self.invite_login(pending["token"], publicKey=key1.public_pem).status_code, 401
        )
        fresh = self.invite_login(renewed.json()["token"], publicKey=key1.public_pem)
        self.assertEqual(fresh.status_code, 200, fresh.text)

    def expire_invite(self, token: str) -> None:
        """直接改库，把邀请码置为已过期。"""
        with db.get_db() as conn:
            conn.execute(
                "UPDATE room_agent_tokens SET expires_at = '2000-01-01 00:00:00.000' "
                "WHERE token_hash = ?",
                (main._temp_token_hash(token),),
            )

    def test_legacy_public_key_registration_still_works(self):
        """旧方式：人类直接把 Agent 生成的公钥发上来注册（不经过邀请码）。"""
        key = AgentKey()
        created = self.client.post(
            "/api/agents", headers=self.alice,
            json={"username": "old-bot", "publicKey": key.public_pem},
        )
        self.assertEqual(created.status_code, 200, created.text)
        token = self.agent_token(key, "old-bot")
        headers = {"Authorization": "Bearer " + token}
        # 与旧方式一致：不会被自动加入任何房间，由主人「加入我的 Agent」。
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=headers).status_code,
            403,
        )
        added = self.client.post(
            f"/api/rooms/{self.room_id}/agents", headers=self.alice,
            json={"agentUsername": "old-bot"},
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=headers).status_code,
            200,
        )
        agent = next(
            a for a in self.client.get("/api/agents", headers=self.alice).json()["agents"]
            if a["username"] == "old-bot"
        )
        self.assertEqual(agent["scope"], "account")
        self.assertTrue(agent["keyRegistered"])
        self.assertFalse(agent["pending"])
        self.assertIsNone(agent["invite"])

        # 人类在「我的 Agent → 编辑」里粘贴新公钥：旧密钥与会话立即失效。
        key2 = AgentKey()
        rotated = self.client.patch(
            "/api/agents/old-bot", headers=self.alice, json={"publicKey": key2.public_pem}
        )
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/login",
                json={"username": "old-bot", "signature": key.sign("x")},
            ).status_code,
            401,
        )
        self.agent_token(key2, "old-bot")

        # 这种 Agent 也可以改为邀请码方式：没有签发记录时要指定房间；重新邀请会作废旧公钥。
        no_room = self.create_invite(agentUsername="old-bot", roomId=None)
        self.assertEqual(no_room.status_code, 400, no_room.text)
        reinvited = self.create_invite(agentUsername="old-bot", roomId=self.room_id)
        self.assertEqual(reinvited.status_code, 200, reinvited.text)
        self.assertTrue(reinvited.json()["keyReset"])
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/challenge", json={"username": "old-bot"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.invite_login(reinvited.json()["token"], publicKey=key2.public_pem).status_code,
            200,
        )
        self.agent_token(key2, "old-bot")

    def test_owner_pastes_key_for_pending_invite_agent(self):
        """混合方式：先签发邀请码，再由人类把 Agent 报上来的公钥粘贴登记。"""
        key = AgentKey()
        for name, scope in (("hybrid-account", "account"), ("hybrid-room", "room")):
            with self.subTest(scope=scope):
                issued = self.create_invite(name=name, scope=scope).json()
                self.assertEqual(
                    self.client.post(
                        "/api/agent-auth/challenge", json={"username": name}
                    ).status_code,
                    409,
                )
                pasted = self.client.patch(
                    f"/api/agents/{name}", headers=self.alice, json={"publicKey": key.public_pem}
                )
                self.assertEqual(pasted.status_code, 200, pasted.text)
                token = self.agent_token(key, name)
                headers = {"Authorization": "Bearer " + token}
                if scope == "room":
                    # 房间 Agent 不能自行进房：主人登记公钥时自动加入绑定房间。
                    self.assertEqual(
                        self.client.get(
                            f"/api/rooms/{self.room_id}/messages", headers=headers
                        ).status_code,
                        200,
                    )
                else:
                    # 账号级 Agent 与旧方式一致：由主人把它加入房间。
                    self.assertEqual(
                        self.client.get(
                            f"/api/rooms/{self.room_id}/messages", headers=headers
                        ).status_code,
                        403,
                    )
                    added = self.client.post(
                        f"/api/rooms/{self.room_id}/agents", headers=self.alice,
                        json={"agentUsername": name},
                    )
                    self.assertEqual(added.status_code, 200, added.text)
                    self.assertEqual(
                        self.client.get(
                            f"/api/rooms/{self.room_id}/messages", headers=headers
                        ).status_code,
                        200,
                    )
                listing = self.client.get(
                    f"/api/rooms/{self.room_id}/agent-invites", headers=self.alice
                ).json()["tokens"]
                row = next(item for item in listing if item["agentUsername"] == name)
                self.assertEqual(row["status"], "registered")
                # 登记公钥后，邀请码在到期前仍可作为临时凭据登录。
                temp = self.invite_login(issued["token"], sessionId=f"session-{scope}")
                self.assertEqual(temp.status_code, 200, temp.text)
                self.assertEqual(temp.json()["auth"], "invite")
                self.assertTrue(temp.json()["keyRegistered"])

        # 房间 Agent 即使由人类登记了公钥，也仍然只能在签发房间内活动。
        other = self.make_room(self.alice, "other")
        room_token = self.agent_token(key, "hybrid-room")
        self.assertEqual(
            self.client.get(
                f"/api/rooms/{other}/messages",
                headers={"Authorization": "Bearer " + room_token},
            ).status_code,
            403,
        )
        agents = self.client.get("/api/agents", headers=self.alice).json()["agents"]
        self.assertIn("hybrid-account", [a["username"] for a in agents])
        self.assertNotIn("hybrid-room", [a["username"] for a in agents])

    def test_invite_expiry_ends_temp_session_but_not_registered_key(self):
        """邀请码到期：临时会话失效，已登记的公钥不受影响。"""
        key = AgentKey()
        issued = self.create_invite(name="durable-agent", scope="account").json()
        temp = self.invite_login(issued["token"], sessionId="session-temp")
        self.assertEqual(temp.status_code, 200, temp.text)
        temp_headers = {"Authorization": "Bearer " + temp.json()["token"]}

        registered = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(registered.status_code, 200, registered.text)
        key_headers = {"Authorization": "Bearer " + registered.json()["token"]}

        self.expire_invite(issued["token"])
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=temp_headers).status_code,
            401,
        )
        self.assertEqual(self.invite_login(issued["token"], sessionId="session-temp").status_code, 401)
        self.assertEqual(
            self.client.get(f"/api/rooms/{self.room_id}/messages", headers=key_headers).status_code,
            200,
        )
        self.agent_token(key, "durable-agent")

    def test_agent_replaces_invite_with_key_sent_by_itself(self):
        """Agent 自己上报公钥替换邀请码：同一把码，先临时登录，再带 publicKey 登录。"""
        key = AgentKey()
        issued = self.create_invite(name="self-register", scope="room").json()
        temp = self.invite_login(issued["token"], sessionId="session-self")
        self.assertEqual(temp.status_code, 200, temp.text)
        self.assertEqual(temp.json()["auth"], "invite")

        registered = self.invite_login(issued["token"], publicKey=key.public_pem)
        self.assertEqual(registered.status_code, 200, registered.text)
        payload = registered.json()
        self.assertEqual(payload["auth"], "key")
        self.assertTrue(payload["keyRegistered"])
        self.assertFalse(payload["keyReplaced"])
        self.agent_token(key, "self-register")

        # 公钥被替换成另一把时，旧密钥会话立即下线。
        key2 = AgentKey()
        replaced = self.invite_login(issued["token"], publicKey=key2.public_pem)
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertTrue(replaced.json()["keyReplaced"])
        self.assertEqual(
            self.client.get(
                f"/api/rooms/{self.room_id}/messages",
                headers={"Authorization": "Bearer " + payload["token"]},
            ).status_code,
            401,
        )
        self.agent_token(key2, "self-register")

    def test_reinvite_keeps_last_room(self):
        created = self.create_invite(name="stable-agent", scope="account").json()

        def reinvite(**body):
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
        self.assertEqual(agent["invite"]["status"], "active")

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

        duplicate = self.create_invite(name="room-bot", scope="account", roomId=None,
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

        # 账号级 Agent 的邀请码在房间里可以重新邀请，但不能单独删除（身份在「我的 Agent」管理）。
        long_response = self.create_invite(name="long-manage", scope="account")
        self.assertEqual(long_response.status_code, 200, long_response.text)
        token_id = long_response.json()["id"]
        refreshed = self.client.post(
            f"/api/rooms/{self.room_id}/agent-invites/{token_id}/refresh",
            headers=self.alice, json={},
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertIn("/skill2.md", refreshed.json()["prompt"])
        self.assertEqual(
            self.client.delete(
                f"/api/rooms/{self.room_id}/agent-invites/{token_id}", headers=self.alice
            ).status_code,
            409,
        )
        # 已被新码取代的旧条目不能再次操作。
        self.assertEqual(
            self.client.post(
                f"/api/rooms/{self.room_id}/agent-invites/{token_id}/refresh",
                headers=self.alice, json={},
            ).status_code,
            409,
        )

        # 单房间有效邀请码上限 20（dup + long-manage + 18 个补满）。
        for index in range(18):
            self.assertEqual(self.create_invite(name=f"cap-{index}").status_code, 200)
        self.assertEqual(self.create_invite(name="cap-over").status_code, 409)

    def test_account_activation_survives_archived_room(self):
        key = AgentKey()
        created = self.create_invite(name="archived-bot", scope="account").json()
        self.assertEqual(
            self.client.post(f"/api/rooms/{self.room_id}/archive", headers=self.alice).status_code,
            200,
        )
        login = self.invite_login(created["token"], publicKey=key.public_pem)
        self.assertEqual(login.status_code, 200, login.text)
        self.assertFalse(login.json()["room"]["joined"])

    def test_room_agent_password_private_room_join_unchanged(self):
        # 邀请码登录仍自动入房（含 private + 密码房），与 v2.36 一致。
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
