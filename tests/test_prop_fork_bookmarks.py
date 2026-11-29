"""道具 M2：实例另存为个人道具（数据模板派生）与官方收藏（引用式）。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main


class PropForkBookmarkTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-fork-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            for user_id, name in ((1, "owner"), (2, "member"), (3, "outsider")):
                conn.execute(
                    "INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)",
                    (user_id, name, auth.hash_password("test-pass")),
                )
        self.owner = {"Authorization": "Bearer " + auth.create_token(1, "owner")}
        self.member = {"Authorization": "Bearer " + auth.create_token(2, "member")}
        self.outsider = {"Authorization": "Bearer " + auth.create_token(3, "outsider")}
        created = self.client.post("/api/rooms", headers=self.owner, json={"roomName": "ForkRoom", "visibility": "public"})
        self.assertEqual(created.status_code, 200, created.text)
        joined = self.client.post("/api/rooms", headers=self.member, json={"roomName": "ForkRoom"})
        self.assertEqual(joined.status_code, 200, joined.text)
        self.base = "/api/rooms/ForkRoom/files"

    def board(self, headers):
        response = self.client.post(f"{self.base}/from-prop", headers=headers, json={"assetId": "task-board"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["file"]

    def invoke(self, file, method, args, headers):
        response = self.client.post(
            f"{self.base}/{file['id']}/invoke",
            headers=headers,
            json={"method": method, "args": args, "baseUpdatedAt": file["updatedAt"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["file"]

    def test_official_asset_exposes_version_and_fork_flag(self):
        catalog = self.client.get("/api/system-props", headers=self.owner).json()
        asset = next(item for item in catalog["official"] if item["assetId"] == "task-board")
        self.assertIsInstance(asset["versionId"], int)
        self.assertEqual(asset["runtimeAssetId"], "task-board")
        self.assertTrue(asset["canFork"])
        self.assertIsNone(asset["sourceAssetId"])
        self.assertEqual(catalog["bookmarks"], [])

    def test_save_as_prop_keeps_tasks_and_traces_source(self):
        file = self.board(self.owner)
        file = self.invoke(file, "addTask", {"title": "模板里的任务"}, self.owner)

        response = self.client.post(
            f"{self.base}/{file['id']}/save-as-prop",
            headers=self.owner,
            json={"name": "我的看板模板", "description": "带模板任务"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        forked = response.json()
        self.assertTrue(forked["assetId"].startswith("u_"))
        self.assertEqual(forked["name"], "我的看板模板")
        self.assertEqual(forked["kind"], "task_board")
        self.assertEqual(forked["runtimeAssetId"], "task-board")
        self.assertEqual(forked["sourceAssetId"], "task-board")
        self.assertEqual(forked["status"], "private")
        self.assertTrue(forked["editable"])
        self.assertEqual(forked["pricePoints"], 0)
        self.assertIsInstance(forked["versionId"], int)
        self.assertEqual(forked["forkedFrom"]["roomName"], "ForkRoom")
        self.assertEqual(forked["forkedFrom"]["fileId"], file["id"])
        # 另存只带数据，不带官方代码，因此没有可下载包/渲染器
        self.assertIsNone(forked["packageUrl"])
        self.assertIsNone(forked["rendererUrl"])

        mine = self.client.get("/api/system-props", headers=self.owner).json()["mine"]
        stored = next(item for item in mine if item["assetId"] == forked["assetId"])
        self.assertEqual(stored["sourceAssetId"], "task-board")
        self.assertIsNotNone(stored["sourceVersionId"])

        # 个人道具只对作者可见
        other = self.client.get("/api/system-props", headers=self.member).json()
        self.assertNotIn(forked["assetId"], {item["assetId"] for item in other["mine"] + other["official"]})

    def test_fork_instance_carries_template_tasks(self):
        file = self.board(self.owner)
        file = self.invoke(file, "addTask", {"title": "模板任务 A"}, self.owner)
        forked = self.client.post(
            f"{self.base}/{file['id']}/save-as-prop", headers=self.owner, json={}
        ).json()
        self.assertTrue(forked["name"])

        created = self.client.post(f"{self.base}/from-prop", headers=self.owner, json={"assetId": forked["assetId"]})
        self.assertEqual(created.status_code, 200, created.text)
        new_file = created.json()["file"]
        self.assertNotEqual(new_file["id"], file["id"])
        self.assertEqual(new_file["propAssetId"], forked["assetId"])
        self.assertIsNotNone(new_file["propVersionId"])
        data = self.client.get(new_file["contentUrl"], headers=self.owner).json()
        titles = [task["title"] for task in data["tasks"]]
        self.assertIn("模板任务 A", titles)
        original = self.client.get(file["contentUrl"], headers=self.owner).json()
        self.assertNotEqual(data["boardId"], original["boardId"])

    def test_save_as_prop_requires_membership_and_prop_file(self):
        file = self.board(self.owner)
        denied = self.client.post(f"{self.base}/{file['id']}/save-as-prop", headers=self.outsider, json={})
        self.assertIn(denied.status_code, (403, 404))
        text = self.client.post(
            f"{self.base}", headers=self.owner,
            json={"name": "随手记.txt", "content": "hello"},
        )
        self.assertEqual(text.status_code, 200, text.text)
        plain = text.json()["file"]
        rejected = self.client.post(f"{self.base}/{plain['id']}/save-as-prop", headers=self.owner, json={})
        self.assertEqual(rejected.status_code, 400)

    def test_bookmarks_are_references_and_idempotent(self):
        added = self.client.post("/api/prop-bookmarks", headers=self.owner, json={"assetId": "task-board"})
        self.assertEqual(added.status_code, 200, added.text)
        self.assertTrue(added.json()["bookmarked"])
        again = self.client.post("/api/prop-bookmarks", headers=self.owner, json={"assetId": "task-board", "pinned": False})
        self.assertEqual(again.status_code, 200, again.text)

        listed = self.client.get("/api/prop-bookmarks", headers=self.owner).json()["bookmarks"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["assetId"], "task-board")
        self.assertFalse(listed[0]["pinned"])
        self.assertIsInstance(listed[0]["versionId"], int)

        catalog = self.client.get("/api/system-props", headers=self.owner).json()
        self.assertEqual([item["assetId"] for item in catalog["bookmarks"]], ["task-board"])
        official = next(item for item in catalog["official"] if item["assetId"] == "task-board")
        self.assertTrue(official["bookmarked"])
        # 收藏不复制资产：官方目录里仍只有一个 task-board
        self.assertEqual(sum(item["assetId"] == "task-board" for item in catalog["official"]), 1)

        removed = self.client.delete("/api/prop-bookmarks/task-board", headers=self.owner)
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertTrue(removed.json()["removed"])
        self.assertEqual(self.client.get("/api/prop-bookmarks", headers=self.owner).json()["bookmarks"], [])
        missing = self.client.delete("/api/prop-bookmarks/task-board", headers=self.owner)
        self.assertFalse(missing.json()["removed"])

    def test_cannot_bookmark_other_users_private_prop_or_unknown(self):
        file = self.board(self.owner)
        forked = self.client.post(f"{self.base}/{file['id']}/save-as-prop", headers=self.owner, json={}).json()
        denied = self.client.post("/api/prop-bookmarks", headers=self.member, json={"assetId": forked["assetId"]})
        self.assertEqual(denied.status_code, 403)
        unknown = self.client.post("/api/prop-bookmarks", headers=self.owner, json={"assetId": "nope-not-here"})
        self.assertEqual(unknown.status_code, 404)


if __name__ == "__main__":
    unittest.main()
