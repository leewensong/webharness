"""自定义子域名隧道（P1）控制面与 frps 插件鉴权回归测试。"""

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from app import auth, db, main, ratelimit, tunnel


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


class TunnelTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-tunnel-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        ratelimit.reset()
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (1, 'alice', ?)",
                (auth.hash_password("alice-pass"),),
            )
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (2, 'bob', ?)",
                (auth.hash_password("bob-pass"),),
            )
            conn.execute(
                "INSERT INTO users (id, username, kind, owner_id, password_hash)"
                " VALUES (3, 'bot', 'agent', 1, '')"
            )
        self.headers = {"Authorization": "Bearer " + auth.create_token(1, "alice", "human", 0)}

    def create_name(self, name="mytunnel", **extra):
        return self.client.post(
            "/api/tunnel/names",
            headers=self.headers,
            json={"name": name, **extra},
        )

    def enroll(self, token, key):
        return self.client.post(
            "/api/tunnel/enroll", json={"token": token, "publicKey": key.public_pem}
        )

    def block_map(self) -> str:
        return (Path(db.DATA_DIR) / "tunnel-blocked.map").read_text("utf-8")

    def agent_login(self, key, name):
        challenge = self.client.post("/api/agent-auth/challenge", json={"username": name})
        self.assertEqual(challenge.status_code, 200, challenge.text)
        login = self.client.post(
            "/api/agent-auth/login",
            json={"username": name, "signature": key.sign(challenge.json()["nonce"])},
        )
        self.assertEqual(login.status_code, 200, login.text)
        return {"Authorization": "Bearer " + login.json()["token"]}

    def test_name_check_normalization_and_collisions(self):
        free = self.client.get(
            "/api/tunnel/names/check",
            headers=self.headers,
            params={"name": "MyTunnel"},
        )
        self.assertEqual(free.status_code, 200, free.text)
        self.assertEqual(free.json(), {"name": "mytunnel", "available": True, "reason": None})

        for name in ("bob", "bot", "www", "frp", "Bad_Name", "-bad", "ab_"):
            response = self.client.get(
                "/api/tunnel/names/check", headers=self.headers, params={"name": name}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()["available"], name)

        # 两字符是合法 DNS label。
        short = self.client.get(
            "/api/tunnel/names/check", headers=self.headers, params={"name": "ab"}
        )
        self.assertTrue(short.json()["available"], short.text)

    def test_create_enroll_token_and_plugin_checks(self):
        created = self.create_name()
        self.assertEqual(created.status_code, 200, created.text)
        issued = created.json()
        self.assertEqual(issued["status"], "reserved")
        self.assertTrue(issued["token"].startswith("wht_"))
        self.assertEqual(issued["hosts"], ["mytunnel.webharness.chat", "mytunnel.xr2.chat"])
        self.assertEqual(issued["control"]["host"], "frp.webharness.chat")
        self.assertNotIn("token_hash", issued)

        key = AgentKey()
        enrolled = self.enroll(issued["token"], key)
        self.assertEqual(enrolled.status_code, 200, enrolled.text)
        payload = enrolled.json()
        self.assertEqual(payload["name"], "mytunnel")
        self.assertEqual(payload["status"], "active")
        self.assertTrue(payload["keyRegistered"])
        self.assertTrue(payload["agent"]["keyRegistered"])
        self.assertEqual(payload["agent"]["username"], "mytunnel")

        # 邀请码一次性。
        again = self.enroll(issued["token"], key)
        self.assertEqual(again.status_code, 401, again.text)

        headers = self.agent_login(key, "mytunnel")
        me = self.client.get("/api/tunnel/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["status"], "active")

        token_response = self.client.post("/api/tunnel/token", headers=headers)
        self.assertEqual(token_response.status_code, 200, token_response.text)
        token_payload = token_response.json()
        self.assertEqual(token_payload["hosts"], issued["hosts"])
        self.assertEqual(token_payload["expiresIn"], tunnel.TUNNEL_TOKEN_TTL_SECONDS)
        verified = auth.verify_tunnel_token(token_payload["token"])
        self.assertIsNotNone(verified)
        self.assertEqual(verified["tun"], "mytunnel")
        self.assertEqual(verified["username"], "mytunnel")

        beat = self.client.post("/api/tunnel/heartbeat", headers=headers)
        self.assertEqual(beat.status_code, 200, beat.text)

        # frps 插件：Login 必须 token 与 user 匹配。
        allow = tunnel.evaluate_plugin_request(
            {
                "op": "Login",
                "content": {"user": "mytunnel", "metas": {"token": token_payload["token"]}},
            }
        )
        self.assertFalse(allow["reject"], allow)
        wrong_user = tunnel.evaluate_plugin_request(
            {
                "op": "Login",
                "content": {"user": "other", "metas": {"token": token_payload["token"]}},
            }
        )
        self.assertTrue(wrong_user["reject"], wrong_user)
        missing = tunnel.evaluate_plugin_request(
            {"op": "Login", "content": {"user": "mytunnel"}}
        )
        self.assertTrue(missing["reject"], missing)

        proxy_ok = tunnel.evaluate_plugin_request(
            {
                "op": "NewProxy",
                "content": {
                    "user": {
                        "user": "mytunnel",
                        "metas": {"token": token_payload["token"]},
                        "run_id": "run-1",
                    },
                    "proxy_type": "http",
                    "custom_domains": ["mytunnel.webharness.chat", "mytunnel.xr2.chat"],
                },
            }
        )
        self.assertFalse(proxy_ok["reject"], proxy_ok)
        proxy_bad_token = tunnel.evaluate_plugin_request(
            {
                "op": "NewProxy",
                "content": {
                    "user": {"user": "mytunnel", "metas": {"token": "forged"}},
                    "proxy_type": "http",
                    "custom_domains": ["mytunnel.webharness.chat"],
                },
            }
        )
        self.assertTrue(proxy_bad_token["reject"], proxy_bad_token)
        proxy_bad_domain = tunnel.evaluate_plugin_request(
            {
                "op": "NewProxy",
                "content": {
                    "user": "mytunnel",
                    "proxy_type": "http",
                    "custom_domains": ["someone-else.webharness.chat"],
                },
            }
        )
        self.assertTrue(proxy_bad_domain["reject"], proxy_bad_domain)
        proxy_bad_type = tunnel.evaluate_plugin_request(
            {
                "op": "NewProxy",
                "content": {
                    "user": "mytunnel",
                    "proxy_type": "tcp",
                    "custom_domains": ["mytunnel.webharness.chat"],
                },
            }
        )
        self.assertTrue(proxy_bad_type["reject"], proxy_bad_type)

        listing = self.client.get("/api/tunnel/names", headers=self.headers).json()
        row = next(item for item in listing["names"] if item["name"] == "mytunnel")
        self.assertEqual(row["status"], "active")
        self.assertTrue(row["agent"]["keyRegistered"])
        self.assertNotIn("token", row)

    def test_disable_reenable_and_key_reset(self):
        issued = self.create_name("switchme").json()
        key = AgentKey()
        self.assertEqual(self.enroll(issued["token"], key).status_code, 200)
        headers = self.agent_login(key, "switchme")

        disabled = self.client.patch(
            "/api/tunnel/names/switchme", headers=self.headers, json={"status": "disabled"}
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json()["status"], "disabled")
        # 停用会 token_epoch +1，旧 Bearer 立即失效。
        stale = self.client.post("/api/tunnel/token", headers=headers)
        self.assertEqual(stale.status_code, 401, stale.text)

        fresh_headers = self.agent_login(key, "switchme")
        denied = self.client.post("/api/tunnel/token", headers=fresh_headers)
        self.assertEqual(denied.status_code, 403, denied.text)

        enabled = self.client.patch(
            "/api/tunnel/names/switchme", headers=self.headers, json={"status": "active"}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual(
            self.client.post("/api/tunnel/token", headers=fresh_headers).status_code, 200
        )

        # 已注册密钥时重新邀请必须带 resetKey。
        denied_invite = self.client.post(
            "/api/tunnel/names/switchme/reinvite", headers=self.headers, json={}
        )
        self.assertEqual(denied_invite.status_code, 409, denied_invite.text)

        reset = self.client.post(
            "/api/tunnel/names/switchme/reinvite",
            headers=self.headers,
            json={"resetKey": True},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        reset_payload = reset.json()
        self.assertEqual(reset_payload["status"], "reserved")
        self.assertFalse(reset_payload["agent"]["keyRegistered"])

        # 旧私钥不能再登录；新私钥用新邀请码注册后恢复。
        self.assertEqual(
            self.client.post(
                "/api/agent-auth/challenge", json={"username": "switchme"}
            ).status_code,
            409,
        )
        new_key = AgentKey()
        re_enrolled = self.enroll(reset_payload["token"], new_key)
        self.assertEqual(re_enrolled.status_code, 200, re_enrolled.text)
        self.assertTrue(re_enrolled.json()["agent"]["keyRegistered"])
        self.assertEqual(
            self.client.post("/api/tunnel/token", headers=self.agent_login(new_key, "switchme")).status_code,
            200,
        )

    def test_plugin_state_lookup_revokes_disabled_and_old_tokens(self):
        issued = self.create_name("revoked").json()
        self.assertIn("revoked.webharness.chat 1;", self.block_map())  # 未激活也要阻断

        key = AgentKey()
        enrolled = self.enroll(issued["token"], key).json()
        agent_id = enrolled["userId"]
        self.assertNotIn("revoked.webharness.chat 1;", self.block_map())

        headers = self.agent_login(key, "revoked")
        old_token = self.client.post("/api/tunnel/token", headers=headers).json()["token"]
        login_body = {
            "op": "Login",
            "content": {"user": "revoked", "metas": {"token": old_token}},
        }
        allow = tunnel.evaluate_plugin_request(login_body, lookup=tunnel.auth_state)
        self.assertFalse(allow["reject"], allow)

        # 插件状态查询能识别停用；查询失败一律拒绝。
        state = tunnel.auth_state("revoked")
        self.assertEqual(state, {"status": "active", "agentUserId": agent_id, "epoch": 0})
        self.assertIsNone(tunnel.auth_state("nobody"))
        failed = tunnel.evaluate_plugin_request(
            login_body, lookup=lambda name: (_ for _ in ()).throw(RuntimeError("db down"))
        )
        self.assertTrue(failed["reject"], failed)

        disabled = self.client.patch(
            "/api/tunnel/names/revoked", headers=self.headers, json={"status": "disabled"}
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertIn("revoked.webharness.chat 1;", self.block_map())
        self.assertIn("revoked.xr2.chat 1;", self.block_map())
        revoked = tunnel.evaluate_plugin_request(login_body, lookup=tunnel.auth_state)
        self.assertTrue(revoked["reject"], revoked)
        # NewProxy 即便没带 token，也要按状态拦下。
        proxy = tunnel.evaluate_plugin_request(
            {
                "op": "NewProxy",
                "content": {
                    "user": "revoked",
                    "proxy_type": "http",
                    "custom_domains": ["revoked.webharness.chat"],
                },
            },
            lookup=tunnel.auth_state,
        )
        self.assertTrue(proxy["reject"], proxy)

        # 重新启用后，旧 token 的 epoch 已经落后，仍然被拒；新 token 才能用。
        enabled = self.client.patch(
            "/api/tunnel/names/revoked", headers=self.headers, json={"status": "active"}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertNotIn("revoked.webharness.chat 1;", self.block_map())
        still_revoked = tunnel.evaluate_plugin_request(login_body, lookup=tunnel.auth_state)
        self.assertTrue(still_revoked["reject"], still_revoked)

        fresh = self.agent_login(key, "revoked")
        fresh_token = self.client.post("/api/tunnel/token", headers=fresh).json()["token"]
        allow_again = tunnel.evaluate_plugin_request(
            {"op": "Login", "content": {"user": "revoked", "metas": {"token": fresh_token}}},
            lookup=tunnel.auth_state,
        )
        self.assertFalse(allow_again["reject"], allow_again)

    def test_block_map_render_and_delete(self):
        self.create_name("mapme")
        self.assertIn("mapme.webharness.chat 1;", self.block_map())
        self.assertIn("mapme.xr2.chat 1;", self.block_map())
        self.assertEqual(
            tunnel.render_block_map(["a"]).splitlines()[1:],
            ["a.webharness.chat 1;", "a.xr2.chat 1;"],
        )
        self.client.delete("/api/tunnel/names/mapme", headers=self.headers)
        self.assertNotIn("mapme.webharness.chat", self.block_map())

        # 重新占名并注册：active 后解除阻断；resetKey 退回 reserved 再阻断。
        again = self.create_name("mapme").json()
        self.assertIn("mapme.webharness.chat 1;", self.block_map())
        self.assertEqual(self.enroll(again["token"], AgentKey()).status_code, 200)
        self.assertNotIn("mapme.webharness.chat 1;", self.block_map())
        reset = self.client.post(
            "/api/tunnel/names/mapme/reinvite",
            headers=self.headers,
            json={"resetKey": True},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertIn("mapme.webharness.chat 1;", self.block_map())

    def test_delete_only_unenrolled_names(self):
        reserved = self.create_name("deleteme").json()
        deleted = self.client.delete("/api/tunnel/names/deleteme", headers=self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])

        # 名称可以重新申请。
        again = self.create_name("deleteme")
        self.assertEqual(again.status_code, 200, again.text)

        key = AgentKey()
        self.assertEqual(self.enroll(again.json()["token"], key).status_code, 200)
        denied = self.client.delete("/api/tunnel/names/deleteme", headers=self.headers)
        self.assertEqual(denied.status_code, 409, denied.text)

        # 已被已有 Agent 占用的名字不能申请。
        conflict = self.create_name("bot")
        self.assertEqual(conflict.status_code, 409, conflict.text)


if __name__ == "__main__":
    unittest.main()
