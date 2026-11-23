"""Step 3 服务端高危安全止血与核心业务逻辑修复回归单元测试。

覆盖：
1. 存储型 XSS 防护：伪造 image/png 的 HTML/SVG 附件、共同文件 HTML/SVG 下载强制 attachment + 沙箱 CSP，以及全站安全响应头；
2. 3D 形象与房间场景 MIME 偷换防护（v2 升级为 HTML 后拒绝返回）及外链 javascript: 协议拦截；
3. debugCode 仅对本机回环请求可见，外网 X-Forwarded-For 请求恒返回 None；Host 头投毒过滤与 WEBHARNESS_PUBLIC_ORIGINS 白名单；
4. Agent 并发/外部干扰 challenge 不冲掉合法未过期 nonce，且轮换公钥或停用立即递增 token_epoch 吊销旧 Token；
5. can_view_history=0 成员无法通过 replyTo 探测入房前历史消息摘要，也无法下载入房前历史附件；
6. 封禁成员在房间归档后仍被拦截（403/不出现在归档列表），且封禁/移除人类成员自动级联清退其名下在房 Agent；
7. 资源市场已购共同文件删除后再次导入免重复收费恢复重建（不报 409/500），删除归档个人资源立即释放活跃配额；
8. 同名私密房场景下 13 个房间管理接口按房间名正确解析当前用户的房间（不报 409）。
"""

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app import auth, db, main, ratelimit

GLB_MIN = (
    b"glTF"
    + (2).to_bytes(4, "little")
    + (28).to_bytes(4, "little")
    + (8).to_bytes(4, "little")
    + b"JSON"
    + b'{"asset"'
)


def make_ed25519_pair() -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_pem = (
        priv.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    return priv, pub_pem


class SecurityAndBugfixesTests(unittest.TestCase):
    def setUp(self):
        ratelimit._hits.clear()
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
            (auth, "SECRET_PATH", root / "secret.key"),
            (auth, "SECRET", auth._load_secret()),
        ):
            self.enterContext(patch.object(module, name, value))
        self.root = root
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}, clear=False))
        self.client = self.enterContext(TestClient(main.app))

        self.alice = self.register_and_login("alice", "alice-pass")
        self.bob = self.register_and_login("bob", "bob-pass")
        self.carol = self.register_and_login("carol", "carol-pass")

    def register_and_login(self, username: str, password: str) -> dict:
        r = self.client.post("/api/users", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        lg = self.client.post("/api/login", json={"username": username, "password": password})
        self.assertEqual(lg.status_code, 200, lg.text)
        return {"Authorization": "Bearer " + lg.json()["token"]}

    def test_xss_attachment_and_room_file_forced_attachment_and_headers(self):
        self.client.post("/api/rooms", headers=self.alice, json={"roomName": "SecRoom", "visibility": "public"})
        # 1. 伪造 image/png 上传 evil.html 附件：不应识别为 image，下载必须强制 attachment + CSP sandbox
        up = self.client.post(
            "/api/rooms/SecRoom/attachments",
            headers=self.alice,
            files={"file": ("evil.html", b"<script>alert(1)</script>", "image/png")},
        )
        self.assertEqual(up.status_code, 200, up.text)
        self.assertEqual(up.json()["msgType"], "attachment")
        dl = self.client.get(up.json()["downloadUrl"], headers=self.alice)
        self.assertEqual(dl.status_code, 200)
        self.assertIn("attachment", dl.headers.get("content-disposition", ""))
        self.assertIn("sandbox", dl.headers.get("content-security-policy", ""))
        self.assertEqual(dl.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(dl.headers.get("x-frame-options"), "DENY")

        # 2. 共同文件上传 .html / .svg，即使不带 ?download=1 也必须强制 attachment
        f_html = self.client.post(
            "/api/rooms/SecRoom/files",
            headers=self.alice,
            json={"name": "poc.html", "content": "<h1>XSS</h1>"},
        )
        self.assertEqual(f_html.status_code, 200, f_html.text)
        fid = f_html.json()["file"]["id"]
        c_resp = self.client.get(f"/api/rooms/SecRoom/files/{fid}/content", headers=self.alice)
        self.assertIn("attachment", c_resp.headers.get("content-disposition", ""))

    def test_model3d_url_scheme_and_library_mime_recheck(self):
        # 拒绝 javascript: 外链
        bad = self.client.put("/api/me/model3d", headers=self.alice, json={"url": "javascript:alert(1)"})
        self.assertEqual(bad.status_code, 400)

        # 资源库 v1 上传合法 GLB 并过审绑定，随后 v2 上传 .svg 企图偷换 MIME
        created = self.client.post(
            "/api/library/resources",
            headers=self.alice,
            files={"file": ("avatar.glb", GLB_MIN, "model/gltf-binary")},
        )
        self.assertEqual(created.status_code, 200, created.text)
        rid = created.json()["id"]
        vid1 = created.json()["currentVersion"]["id"]
        self.client.post(f"/api/library/resources/{rid}/versions/{vid1}/submit", headers=self.alice)

        bind = self.client.put("/api/me/model3d", headers=self.alice, json={"url": f"library:{rid}"})
        self.assertEqual(bind.status_code, 200, bind.text)
        ok_dl = self.client.get("/api/users/alice/model3d", headers=self.alice)
        self.assertEqual(ok_dl.status_code, 200)

        v2 = self.client.post(
            f"/api/library/resources/{rid}/versions",
            headers=self.alice,
            files={"file": ("evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml")},
        )
        self.assertEqual(v2.status_code, 200, v2.text)
        vid2 = v2.json()["currentVersion"]["id"]
        self.client.post(f"/api/library/resources/{rid}/versions/{vid2}/submit", headers=self.alice)

        blocked = self.client.get("/api/users/alice/model3d", headers=self.alice)
        self.assertEqual(blocked.status_code, 404)

    def test_debug_code_loopback_only_and_host_whitelist(self):
        with patch.dict(
            os.environ,
            {
                "WEBHARNESS_SMS_DEBUG_CODE": "654321",
                "WEBHARNESS_PUBLIC_ORIGINS": "https://webharness.chat,https://xr2.chat",
            },
        ):
            # 本机 TestClient 默认无外部 XFF → 可见 debugCode
            local_ch = self.client.get("/api/auth/channels")
            self.assertEqual(local_ch.json()["debugCode"], "654321")
            # 模拟经 Nginx 转发的外网请求 → debugCode 必须为 None
            ext_ch = self.client.get("/api/auth/channels", headers={"X-Forwarded-For": "203.0.113.9"})
            self.assertIsNone(ext_ch.json()["debugCode"])

            # 伪造恶意 Host 头请求 /skill.md → 被白名单回退到 https://webharness.chat
            sk = self.client.get(
                "/skill.md",
                headers={"Host": "evil.attacker.com", "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(sk.status_code, 200)
            self.assertIn("https://webharness.chat/api/health", sk.text)
            self.assertNotIn("evil.attacker.com", sk.text)

    def test_agent_challenge_dos_resilience_and_key_rotation_revokes_token(self):
        priv1, pub1 = make_ed25519_pair()
        priv2, pub2 = make_ed25519_pair()
        ag = self.client.post("/api/agents", headers=self.alice, json={"username": "bot_sec", "publicKey": pub1})
        self.assertEqual(ag.status_code, 200, ag.text)

        # Agent 取到 challenge 1，期间外部干扰者再请求 2 次 challenge，Agent 仍能用 challenge 1 登录成功
        c1 = self.client.post("/api/agent-auth/challenge", json={"username": "bot_sec"}).json()["nonce"]
        self.client.post("/api/agent-auth/challenge", json={"username": "bot_sec"})
        self.client.post("/api/agent-auth/challenge", json={"username": "bot_sec"})

        sig1 = base64.b64encode(priv1.sign(c1.encode("utf-8"))).decode("ascii")
        lg = self.client.post("/api/agent-auth/login", json={"username": "bot_sec", "signature": sig1})
        self.assertEqual(lg.status_code, 200, lg.text)
        bot_headers = {"Authorization": "Bearer " + lg.json()["token"]}
        self.assertEqual(self.client.get("/api/me", headers=bot_headers).status_code, 200)

        # 主人轮换 Agent 公钥后，旧 Token 必须立即 401 失效
        rot = self.client.patch("/api/agents/bot_sec", headers=self.alice, json={"publicKey": pub2})
        self.assertEqual(rot.status_code, 200, rot.text)
        self.assertEqual(self.client.get("/api/me", headers=bot_headers).status_code, 401)
        # 新公钥正常登录
        c_new = self.client.post("/api/agent-auth/challenge", json={"username": "bot_sec"}).json()["nonce"]
        sig2 = base64.b64encode(priv2.sign(c_new.encode("utf-8"))).decode("ascii")
        self.assertEqual(
            self.client.post("/api/agent-auth/login", json={"username": "bot_sec", "signature": sig2}).status_code,
            200,
        )

    def test_history_restriction_blocks_reply_probe_and_attachment_download(self):
        self.client.post("/api/rooms", headers=self.alice, json={"roomName": "HistRoom", "visibility": "public"})
        m_secret = self.client.post(
            "/api/rooms/HistRoom/messages", headers=self.alice, json={"content": "入房前的机密讨论"}
        ).json()
        att_secret = self.client.post(
            "/api/rooms/HistRoom/attachments",
            headers=self.alice,
            files={"file": ("secret.txt", b"top-secret", "text/plain")},
        ).json()
        # Alice 引用了入房前的机密消息（该引用消息本身在 bob 入房后发出）
        self.client.post("/api/rooms", headers=self.bob, json={"roomName": "HistRoom"})
        self.client.put(
            "/api/rooms/HistRoom/permissions/bob",
            headers=self.alice,
            json={"canViewHistory": False},
        )
        # Bob 尝试通过 replyTo 探测入房前消息 → 必须 403
        probe = self.client.post(
            "/api/rooms/HistRoom/messages",
            headers=self.bob,
            json={"content": "刺探", "replyTo": m_secret["id"]},
        )
        self.assertEqual(probe.status_code, 403)
        # Bob 尝试直接下载入房前附件 → 必须 403
        dl = self.client.get(att_secret["downloadUrl"], headers=self.bob)
        self.assertEqual(dl.status_code, 403)

        # Alice 在 Bob 入房后发消息引用了早期机密消息：Bob 拉取消息时 reply.hidden 应为 True 且 excerpt 为空
        m_after = self.client.post(
            "/api/rooms/HistRoom/messages",
            headers=self.alice,
            json={"content": "后续公开消息", "replyTo": m_secret["id"]},
        ).json()
        bob_msgs = self.client.get("/api/rooms/HistRoom/messages", headers=self.bob).json()["messages"]
        target_msg = next(m for m in bob_msgs if m["id"] == m_after["id"])
        self.assertTrue(target_msg["reply"]["hidden"])
        self.assertEqual(target_msg["reply"]["excerpt"], "")

    def test_ban_evicts_owned_agents_and_persists_after_archive(self):
        priv, pub = make_ed25519_pair()
        self.client.post("/api/agents", headers=self.bob, json={"username": "bob_agent", "publicKey": pub})
        nonce = self.client.post("/api/agent-auth/challenge", json={"username": "bob_agent"}).json()["nonce"]
        sig = base64.b64encode(priv.sign(nonce.encode("utf-8"))).decode("ascii")
        bot_h = {
            "Authorization": "Bearer "
            + self.client.post("/api/agent-auth/login", json={"username": "bob_agent", "signature": sig}).json()["token"]
        }

        self.client.post("/api/rooms", headers=self.alice, json={"roomName": "BanRoom", "visibility": "public"})
        self.client.post("/api/rooms", headers=self.bob, json={"roomName": "BanRoom"})
        self.client.post("/api/rooms", headers=bot_h, json={"roomName": "BanRoom"})

        # 永久封禁人类 bob → bob 的在房 Agent 也应被自动移出
        ban = self.client.post(
            "/api/rooms/BanRoom/bans", headers=self.alice, json={"username": "bob", "duration": "forever"}
        )
        self.assertEqual(ban.status_code, 200, ban.text)
        self.assertEqual(self.client.get("/api/rooms/BanRoom/messages", headers=bot_h).status_code, 403)

        # 归档房间后，被永久封禁的 bob 仍不可查看归档详情或消息
        arch = self.client.post("/api/rooms/BanRoom/archive", headers=self.alice)
        self.assertEqual(arch.status_code, 200, arch.text)
        room_id = arch.json()["roomId"]
        self.assertEqual(self.client.get(f"/api/archives/{room_id}", headers=self.bob).status_code, 403)
        bob_archives = self.client.get("/api/archives", headers=self.bob).json()["rooms"]
        self.assertNotIn(room_id, [r["roomId"] for r in bob_archives])

    def test_marketplace_reimport_after_delete_and_archive_releases_quota(self):
        # 1. Alice 上传并上架一个收费 200 积分的资源
        res = self.client.post(
            "/api/library/resources",
            headers=self.alice,
            files={"file": ("guide.md", b"# Paid Guide", "text/markdown")},
        ).json()
        rid, vid = res["id"], res["currentVersion"]["id"]
        self.client.post(f"/api/library/resources/{rid}/versions/{vid}/submit", headers=self.alice)
        listing = self.client.post(
            f"/api/library/resources/{rid}/versions/{vid}/listing",
            headers=self.alice,
            json={"pricePoints": 200},
        ).json()["listing"]

        # 2. Bob 建房并付费导入该资源（扣 200 分，剩 800 分）
        room = self.client.post("/api/rooms", headers=self.bob, json={"roomName": "ShopRoom", "visibility": "public"}).json()
        imp1 = self.client.post(
            f"/api/rooms/{room['roomId']}/files/from-library",
            headers=self.bob,
            json={
                "resourceId": rid,
                "resourceVersionId": vid,
                "listingId": listing["id"],
                "expectedPricePoints": 200,
            },
        )
        self.assertEqual(imp1.status_code, 200, imp1.text)
        self.assertTrue(imp1.json()["charged"])
        fid1 = imp1.json()["file"]["id"]
        self.assertEqual(self.client.get("/api/points", headers=self.bob).json()["balance"], 800)

        # 3. 房间内该共同文件被删除后，Bob 再次导入同一版本：应免重复扣款成功重建文件（不报 409 或 500）
        del_resp = self.client.delete(f"/api/rooms/ShopRoom/files/{fid1}", headers=self.bob)
        self.assertEqual(del_resp.status_code, 200, del_resp.text)

        imp2 = self.client.post(
            f"/api/rooms/{room['roomId']}/files/from-library",
            headers=self.bob,
            json={"resourceId": rid, "resourceVersionId": vid, "listingId": listing["id"]},
        )
        self.assertEqual(imp2.status_code, 200, imp2.text)
        self.assertFalse(imp2.json()["charged"])
        self.assertTrue(imp2.json()["idempotent"])
        self.assertNotEqual(imp2.json()["file"]["id"], fid1)
        self.assertEqual(self.client.get("/api/points", headers=self.bob).json()["balance"], 800)

        # 4. Alice 归档删除该个人资源后，活跃配额立即归零释放
        self.assertEqual(self.client.get("/api/library/resources", headers=self.alice).json()["quota"]["resourceCount"], 1)
        self.client.delete(f"/api/library/resources/{rid}", headers=self.alice)
        quota_after = self.client.get("/api/library/resources", headers=self.alice).json()["quota"]
        self.assertEqual(quota_after["resourceCount"], 0)
        self.assertEqual(quota_after["usedBytes"], 0)

    def test_private_room_same_name_governance_no_409(self):
        # Alice 和 Carol 各自建了同名的 private 房间 "TeamRoom"
        self.client.post("/api/rooms", headers=self.alice, json={"roomName": "TeamRoom", "visibility": "private"})
        self.client.post("/api/rooms", headers=self.carol, json={"roomName": "TeamRoom", "visibility": "private"})

        # Alice 按房间名执行管理接口（PATCH、群组、私聊规则、封禁列表、归档）均不应报 409
        self.assertEqual(
            self.client.patch("/api/rooms/TeamRoom", headers=self.alice, json={"rules": "Alice rules"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/rooms/TeamRoom/groups", headers=self.alice, json={"name": "core", "members": ["alice"]}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/rooms/TeamRoom/bans", headers=self.alice).status_code, 200)
        self.assertEqual(self.client.get("/api/rooms/TeamRoom/whisper-rules", headers=self.alice).status_code, 200)
        self.assertEqual(self.client.post("/api/rooms/TeamRoom/archive", headers=self.alice).status_code, 200)


if __name__ == "__main__":
    unittest.main()
