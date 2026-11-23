"""语音消息补写与作者改写（v2.21 / v2.36）回归单元测试。

覆盖：
1. 作者本人（人类或 Agent）可补写空语音文本，也可多次覆盖改写已有文本；
2. 作者名下 Agent 可为主人空语音或占位「（空）」补写，但主人已有正文时返回 409；
3. 无关第三方尝试补写/改写返回 403；
4. 禁止携带 @@ 或 # 前缀（400）及空字符串（422）；
5. 增量拉取（afterId + sinceUpdatedAt）无需携带 streamIds 即可收到改写后的旧语音消息。
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main

FAKE_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00D\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00"


class VoiceTextPatchTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-voice-text-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))

        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind) VALUES (1, 'alice', ?, 'human')",
                (auth.hash_password("alice-pass"),),
            )
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind) VALUES (2, 'bob', ?, 'human')",
                (auth.hash_password("bob-pass"),),
            )
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind, owner_id) VALUES (3, 'alice_bot', '', 'agent', 1)"
            )
        self.alice = {"Authorization": "Bearer " + auth.create_token(1, "alice", "human")}
        self.bob = {"Authorization": "Bearer " + auth.create_token(2, "bob", "human")}
        self.agent = {"Authorization": "Bearer " + auth.create_token(3, "alice_bot", "agent")}

        for h in (self.alice, self.bob, self.agent):
            r = self.client.post("/api/rooms", headers=h, json={"roomName": "VoiceRoom", "visibility": "public"})
            self.assertEqual(r.status_code, 200, r.text)

    def send_voice(self, headers, text=""):
        data = {"text": text} if text else {}
        r = self.client.post(
            "/api/rooms/VoiceRoom/voice",
            headers=headers,
            files={"file": ("clip.wav", FAKE_WAV, "audio/wav")},
            data=data,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_author_can_backfill_and_overwrite_own_voice_text(self):
        v = self.send_voice(self.alice, text="")
        mid = v["id"]

        # 首次补写
        r1 = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "初版识别"})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["content"], "初版识别")

        # 作者本人再次改写覆盖
        r2 = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "更正后的原话"})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["content"], "更正后的原话")

        # Agent 作者同样可改写自己发的语音
        va = self.send_voice(self.agent, text="旧播报")
        ra = self.client.patch(f"/api/rooms/VoiceRoom/voice/{va['id']}/text", headers=self.agent, json={"text": "新播报"})
        self.assertEqual(ra.status_code, 200, ra.text)
        self.assertEqual(ra.json()["content"], "新播报")

    def test_owner_agent_can_only_backfill_empty_not_overwrite_owner_text(self):
        v = self.send_voice(self.alice, text="")
        mid = v["id"]

        # 先补写占位「（空）」
        r_empty = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.agent, json={"text": "（空）"})
        self.assertEqual(r_empty.status_code, 200, r_empty.text)

        # 占位「（空）」仍允许补写真实文本
        r_fill = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.agent, json={"text": "帮主人转写"})
        self.assertEqual(r_fill.status_code, 200, r_fill.text)
        self.assertEqual(r_fill.json()["content"], "帮主人转写")

        # 已有真实正文后，Agent 再改必须 409
        r_conflict = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.agent, json={"text": "企图篡改"})
        self.assertEqual(r_conflict.status_code, 409, r_conflict.text)

        # 主人本人仍可修改
        r_owner = self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "主人最终定稿"})
        self.assertEqual(r_owner.status_code, 200, r_owner.text)

    def test_stranger_and_prefix_guards_and_incremental_sync(self):
        v = self.send_voice(self.alice, text="初始文本")
        mid = v["id"]
        baseline_updated = v["updatedAt"]

        # 发一条后续普通文本消息推进房间最新 ID
        later = self.client.post("/api/rooms/VoiceRoom/messages", headers=self.bob, json={"content": "后来的消息"})
        self.assertEqual(later.status_code, 200, later.text)
        last_id = later.json()["id"]

        # 第三方 403
        self.assertEqual(
            self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.bob, json={"text": "越权"}).status_code,
            403,
        )
        # 禁止私聊/群组前缀 400
        self.assertEqual(
            self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "@@bob 悄悄话"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "#wolves 群聊"}).status_code,
            400,
        )
        # 空文本 422
        self.assertEqual(
            self.client.patch(f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "   "}).status_code,
            422,
        )

        # 作者改写历史语音文字后，bob 带 afterId=last_id & sinceUpdatedAt 应收到该旧语音更新
        patched = self.client.patch(
            f"/api/rooms/VoiceRoom/voice/{mid}/text", headers=self.alice, json={"text": "历史语音已修订"}
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        inc = self.client.get(
            f"/api/rooms/VoiceRoom/messages?afterId={last_id}&sinceUpdatedAt={baseline_updated}",
            headers=self.bob,
        )
        self.assertEqual(inc.status_code, 200, inc.text)
        msgs = inc.json()["messages"]
        matched = [m for m in msgs if m["id"] == mid]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["content"], "历史语音已修订")


if __name__ == "__main__":
    unittest.main()
