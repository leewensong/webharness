"""任务看板官方包与通用道具方法调用回归测试。只使用临时数据库/目录。"""

import copy
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main
from app.prop_packages.task_board import methods


class TaskBoardApiTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-task-board-test-secret"),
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
        created = self.client.post("/api/rooms", headers=self.owner, json={"roomName": "BoardRoom", "visibility": "public"})
        self.assertEqual(created.status_code, 200, created.text)
        joined = self.client.post("/api/rooms", headers=self.member, json={"roomName": "BoardRoom"})
        self.assertEqual(joined.status_code, 200, joined.text)
        self.base = "/api/rooms/BoardRoom/files"

    def add_board(self, headers=None):
        response = self.client.post(f"{self.base}/from-prop", headers=headers or self.owner, json={"assetId": "task-board"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["file"]

    def read_board(self, file, headers=None):
        response = self.client.get(file["contentUrl"], headers=headers or self.owner)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def invoke(self, file, method, args=None, headers=None, base_updated_at=None):
        current = file.get("file", file)
        return self.client.post(
            f"{self.base}/{current['id']}/invoke", headers=headers or self.owner,
            json={"method": method, "args": args or {}, "baseUpdatedAt": base_updated_at or current["updatedAt"]},
        )

    def test_official_catalog_renderer_and_source_package(self):
        catalog = self.client.get("/api/system-props", headers=self.owner)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        asset = next(item for item in catalog.json()["official"] if item["assetId"] == "task-board")
        self.assertEqual(asset["kind"], "task_board")
        self.assertEqual(asset["pricePoints"], 0)
        self.assertFalse(asset["editable"])
        self.assertEqual({action["name"] for action in asset["actions"]}, {
            "addTask", "updateTask", "moveTask", "deleteTask", "setBoardTitle",
            "setColumnLabel", "moveColumn",
            "addSubtask", "toggleSubtask", "updateSubtask", "deleteSubtask", "setEstimate",
            "saveTemplate", "applyTemplate", "deleteTemplate", "exportTemplate", "importTemplate",
        })
        renderer = self.client.get(asset["rendererUrl"])
        self.assertEqual(renderer.status_code, 200, renderer.text)
        self.assertIn("mountTaskBoard", renderer.text)
        package = self.client.get(asset["packageUrl"], headers=self.owner)
        self.assertEqual(package.status_code, 200, package.text)
        with zipfile.ZipFile(io.BytesIO(package.content)) as zf:
            self.assertEqual(set(zf.namelist()), {"manifest.json", "data.json", "methods.py", "render.js", "README.md", "thumbnail.svg"})
            self.assertEqual(json.loads(zf.read("manifest.json"))["packageFormat"], "webharness.prop/2")

    def test_instantiate_is_isolated_and_all_methods_mutate_data(self):
        first = self.add_board()
        second = self.add_board()
        self.assertEqual(first["kind"], "task_board")
        self.assertTrue(first["name"].endswith(".taskboard"))
        data = self.read_board(first)
        self.assertEqual([column["id"] for column in data["columns"]], list(methods.STATUS_IDS))
        self.assertEqual(data["tasks"], [])
        self.assertNotEqual(data["boardId"], self.read_board(second)["boardId"])

        added = self.invoke(first, "addTask", {
            "title": "实现任务看板", "status": "todo", "assignee": "member",
            "description": "2D + XR", "priority": "high", "dueDate": "2026-12-01",
        })
        self.assertEqual(added.status_code, 200, added.text)
        task = added.json()["result"]["task"]
        self.assertEqual(task["createdBy"], "owner")
        latest = added.json()
        self.assertGreater(latest["revision"], 0)

        updated = self.invoke(latest, "updateTask", {"taskId": task["id"], "title": "联调任务看板"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["result"]["task"]["title"], "联调任务看板")
        moved = self.invoke(updated.json(), "moveTask", {"taskId": task["id"], "toStatus": "in_progress", "toIndex": 0})
        self.assertEqual(moved.status_code, 200, moved.text)
        no_reason = self.invoke(moved.json(), "moveTask", {"taskId": task["id"], "toStatus": "blocked"})
        self.assertEqual(no_reason.status_code, 400, no_reason.text)
        self.assertEqual(no_reason.json()["detail"]["code"], "blocked_reason_required")
        blocked = self.invoke(moved.json(), "moveTask", {"taskId": task["id"], "toStatus": "blocked", "blockedReason": "等待接口"})
        self.assertEqual(blocked.status_code, 200, blocked.text)
        done = self.invoke(blocked.json(), "moveTask", {"taskId": task["id"], "toStatus": "done"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIsNotNone(done.json()["result"]["task"]["completedAt"])
        self.assertEqual(done.json()["result"]["task"]["blockedReason"], "")
        self.assertEqual(self.read_board(second)["tasks"], [])

        retitled = self.invoke(done.json(), "setBoardTitle", {"title": "WHC 开发看板"})
        self.assertEqual(retitled.status_code, 200, retitled.text)
        deleted = self.invoke(retitled.json(), "deleteTask", {"taskId": task["id"]})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        repeated = self.invoke(deleted.json(), "deleteTask", {"taskId": task["id"]})
        self.assertEqual(repeated.status_code, 404)
        self.assertEqual(self.read_board(first)["title"], "WHC 开发看板")
        self.assertEqual(self.read_board(first)["tasks"], [])

    def test_optimistic_lock_and_unknown_method_do_not_overwrite(self):
        board = self.add_board()
        stale = board["updatedAt"]
        first = self.invoke(board, "addTask", {"title": "first"}, base_updated_at=stale)
        self.assertEqual(first.status_code, 200, first.text)
        conflict = self.invoke(board, "addTask", {"title": "stale"}, base_updated_at=stale)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"]["code"], "prop_version_conflict")
        unknown = self.invoke(first.json(), "notThere")
        self.assertEqual(unknown.status_code, 404)
        data = self.read_board(board)
        self.assertEqual([task["title"] for task in data["tasks"]], ["first"])

    def test_member_write_permission_lock_and_nonmember(self):
        board = self.add_board()
        added = self.invoke(board, "addTask", {"title": "member task"}, headers=self.member)
        self.assertEqual(added.status_code, 200, added.text)
        denied = self.invoke(added.json(), "addTask", {"title": "outsider"}, headers=self.outsider)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(self.client.put(
            "/api/rooms/BoardRoom/permissions/member", headers=self.owner, json={"canEditFiles": False},
        ).status_code, 200)
        no_edit = self.invoke(added.json(), "addTask", {"title": "denied"}, headers=self.member)
        self.assertEqual(no_edit.status_code, 403, no_edit.text)
        governor = self.invoke(added.json(), "addTask", {"title": "governor"}, headers=self.owner)
        self.assertEqual(governor.status_code, 200, governor.text)
        self.assertEqual(self.client.patch("/api/rooms/BoardRoom", headers=self.owner, json={"filesLocked": True}).status_code, 200)
        locked_governor = self.invoke(governor.json(), "addTask", {"title": "owner still writes"})
        self.assertEqual(locked_governor.status_code, 200, locked_governor.text)

    def test_board_is_placeable_and_plain_json_cannot_call_methods(self):
        board = self.add_board()
        placed = self.client.put(f"{self.base}/{board['id']}/placement", headers=self.owner, json={"visible": True, "position": [0, 1, -1]})
        self.assertEqual(placed.status_code, 200, placed.text)
        plain = self.client.post(self.base, headers=self.owner, json={"name": "plain.json", "content": "{}"}).json()["file"]
        response = self.invoke(plain, "addTask", {"title": "no"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "prop_method_unavailable")


class TaskBoardMethodTests(unittest.TestCase):
    def setUp(self):
        template = json.loads((db.TASK_BOARD_PACKAGE_DIR / "data.json").read_text(encoding="utf-8"))
        self.context = {"username": "tester", "userId": 9, "now": "2026-11-30 12:00:00.000"}
        self.board = methods.create_instance(template, self.context)

    def call(self, method, args):
        self.board, result = methods.invoke(self.board, method, args, self.context)
        return result

    def test_input_does_not_mutate_on_failure_and_dates_are_validated(self):
        self.call("addTask", {"title": "keep"})
        before = copy.deepcopy(self.board)
        for args in (
            {"title": "bad", "dueDate": "2026-02-30"},
            {"title": "bad", "priority": "urgent"},
            {"title": "bad", "status": "unknown"},
        ):
            with self.assertRaises(methods.PropMethodError):
                methods.invoke(self.board, "addTask", args, self.context)
            self.assertEqual(self.board, before)
        with self.assertRaises(methods.PropMethodError):
            methods.invoke(self.board, "updateTask", {"taskId": self.board["tasks"][0]["id"], "status": "done"}, self.context)

    def test_task_limit(self):
        self.board["tasks"] = [
            {"id": f"t_{index}", "title": str(index), "status": "todo"} for index in range(methods.MAX_TASKS)
        ]
        with self.assertRaises(methods.PropMethodError) as caught:
            methods.invoke(self.board, "addTask", {"title": "overflow"}, self.context)
        self.assertEqual(caught.exception.code, "task_limit_exceeded")

    def test_move_to_index_within_target_column(self):
        first = self.call("addTask", {"title": "a"})["task"]
        self.call("addTask", {"title": "b"})
        self.call("addTask", {"title": "c", "status": "done"})
        result = self.call("moveTask", {"taskId": first["id"], "toStatus": "done", "toIndex": 0})
        self.assertEqual(result["task"]["status"], "done")
        self.assertEqual([task["title"] for task in self.board["tasks"] if task["status"] == "done"], ["a", "c"])

    def test_column_label_and_order(self):
        column = self.call("setColumnLabel", {"status": "assigned", "label": "归属"})["column"]
        self.assertEqual(column["label"]["zh"], "归属")
        self.assertEqual(column["label"]["en"], "Assigned")
        self.call("setColumnLabel", {"status": "assigned", "label": "Owner", "lang": "en"})
        order = [item["id"] for item in self.call("moveColumn", {"status": "done", "toIndex": 0})["columns"]]
        self.assertEqual(order[0], "done")
        self.assertEqual(self.call("moveColumn", {"status": "done", "toIndex": 5})["columns"][5]["id"], "done")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("setColumnLabel", {"status": "nope", "label": "x"})
        self.assertEqual(caught.exception.code, "invalid_status")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("setColumnLabel", {"status": "todo", "label": "x" * 17})
        self.assertEqual(caught.exception.code, "argument_too_long")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("moveColumn", {"status": "todo", "toIndex": 9})
        self.assertEqual(caught.exception.code, "invalid_argument")

    def test_reordered_columns_are_valid_board_data(self):
        self.call("moveColumn", {"status": "blocked", "toIndex": 0})
        self.assertEqual(self.board["columns"][0]["id"], "blocked")
        # 顺序变了还能继续写（旧校验按固定顺序比对，会 422）
        self.call("addTask", {"title": "顺序变了也能加"})
        broken = copy.deepcopy(self.board)
        broken["columns"] = broken["columns"][:-1]
        with self.assertRaises(methods.PropMethodError) as caught:
            methods.invoke(broken, "addTask", {"title": "x"}, self.context)
        self.assertEqual(caught.exception.code, "invalid_board_data")

    def test_subtasks_and_estimate(self):
        task = self.call("addTask", {"title": "带子任务", "estimate": 5})["task"]
        self.assertEqual(task["estimate"], 5)
        self.assertEqual(task["subtasks"], [])
        self.call("addSubtask", {"taskId": task["id"], "title": "拆第一步"})
        second = self.call("addSubtask", {"taskId": task["id"], "title": "拆第二步"})["subtask"]
        self.assertTrue(second["id"].startswith("s_"))
        self.assertFalse(second["done"])
        self.assertEqual([item["title"] for item in self.board["tasks"][0]["subtasks"]], ["拆第一步", "拆第二步"])

        toggled = self.call("toggleSubtask", {"taskId": task["id"], "subtaskId": second["id"], "done": True})["subtask"]
        self.assertTrue(toggled["done"])
        self.assertEqual(toggled["doneAt"], self.context["now"])
        again = self.call("toggleSubtask", {"taskId": task["id"], "subtaskId": second["id"]})["subtask"]
        self.assertFalse(again["done"])
        self.assertIsNone(again["doneAt"])

        renamed = self.call("updateSubtask", {"taskId": task["id"], "subtaskId": second["id"], "title": "改过的第二步"})
        self.assertEqual(renamed["subtask"]["title"], "改过的第二步")
        deleted = self.call("deleteSubtask", {"taskId": task["id"], "subtaskId": second["id"]})
        self.assertEqual(deleted["deletedSubtaskId"], second["id"])
        self.assertEqual(len(self.board["tasks"][0]["subtasks"]), 1)

        self.assertEqual(self.call("setEstimate", {"taskId": task["id"], "estimate": 8})["task"]["estimate"], 8)
        self.assertEqual(self.call("setEstimate", {"taskId": task["id"], "estimate": 0})["task"]["estimate"], 0)

        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("toggleSubtask", {"taskId": task["id"], "subtaskId": "s_missing"})
        self.assertEqual(caught.exception.code, "subtask_not_found")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("setEstimate", {"taskId": task["id"], "estimate": 100})
        self.assertEqual(caught.exception.code, "invalid_argument")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("addSubtask", {"taskId": task["id"], "title": "x" * methods.MAX_SUBTASK_TITLE + "x"})
        self.assertEqual(caught.exception.code, "argument_too_long")

        self.board["tasks"][0]["subtasks"] = [
            {"id": f"s_{index}", "title": "满", "done": False} for index in range(methods.MAX_SUBTASKS)
        ]
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("addSubtask", {"taskId": task["id"], "title": "再塞"})
        self.assertEqual(caught.exception.code, "subtask_limit_exceeded")

    def test_board_data_validates_subtasks_and_estimate(self):
        task = self.call("addTask", {"title": "校验"})["task"]
        bad = copy.deepcopy(self.board)
        bad["tasks"][0]["subtasks"] = "不是列表"
        with self.assertRaises(methods.PropMethodError) as caught:
            methods.invoke(copy.deepcopy(bad), "addSubtask", {"taskId": task["id"], "title": "x"}, self.context)
        self.assertEqual(caught.exception.code, "invalid_board_data")
        bad = copy.deepcopy(self.board)
        bad["tasks"][0]["subtasks"] = [{"id": "s_1", "title": 3}]
        with self.assertRaises(methods.PropMethodError) as caught:
            methods.invoke(bad, "setEstimate", {"taskId": task["id"], "estimate": 1}, self.context)
        self.assertEqual(caught.exception.code, "invalid_board_data")
        bad = copy.deepcopy(self.board)
        bad["tasks"][0]["estimate"] = -1
        with self.assertRaises(methods.PropMethodError) as caught:
            methods.invoke(bad, "addTask", {"title": "x"}, self.context)
        self.assertEqual(caught.exception.code, "invalid_board_data")
        # 老看板（没有 subtasks/estimate 字段）仍可写，create_instance 会补默认值
        legacy = copy.deepcopy(self.board)
        legacy["tasks"][0].pop("subtasks", None)
        legacy["tasks"][0].pop("estimate", None)
        methods.invoke(legacy, "addTask", {"title": "老板也能加"}, self.context)

    def test_templates_save_apply_export_import(self):
        self.call("setColumnLabel", {"status": "todo", "label": "待整理"})
        self.call("moveColumn", {"status": "done", "toIndex": 0})
        saved = self.call("saveTemplate", {"name": "研发流程"})["template"]
        self.assertTrue(saved["id"].startswith("tp_"))
        self.assertEqual(saved["columns"][0]["id"], "done")
        self.assertEqual(self.board["templates"][0]["name"], "研发流程")

        # 改回默认列定义，再套用模板
        self.call("applyTemplate", {"templateId": saved["id"]})
        self.assertEqual(self.board["columns"][0]["id"], "done")
        self.assertEqual(self.board["columns"][1]["label"]["zh"], "待整理")

        exported = self.call("exportTemplate", {"templateId": saved["id"]})
        self.assertEqual(exported["name"], "研发流程")
        self.assertEqual(len(exported["columns"]), len(methods.STATUS_IDS))

        other = copy.deepcopy(self.board)
        other["columns"] = copy.deepcopy(self.board["columns"])
        other["templates"] = []
        imported, result = methods.invoke(other, "importTemplate", {"name": "从别处来", "columns": exported["columns"]}, self.context)
        self.assertEqual(imported["columns"][0]["id"], "done")
        self.assertEqual(imported["templates"][0]["name"], "从别处来")

        # 导出当前列定义（不给 templateId）
        current = self.call("exportTemplate", {})
        self.assertEqual(len(current["columns"]), len(methods.STATUS_IDS))

        deleted = self.call("deleteTemplate", {"templateId": saved["id"]})
        self.assertEqual(deleted["deletedTemplateId"], saved["id"])
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("deleteTemplate", {"templateId": saved["id"]})
        self.assertEqual(caught.exception.code, "template_not_found")
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("saveTemplate", {"name": "x" * 41})
        self.assertEqual(caught.exception.code, "argument_too_long")

        self.board["templates"] = [
            {"id": f"tp_{index}", "name": "满", "columns": copy.deepcopy(self.board["columns"])}
            for index in range(methods.MAX_TEMPLATES)
        ]
        with self.assertRaises(methods.PropMethodError) as caught:
            self.call("saveTemplate", {"name": "再存"})
        self.assertEqual(caught.exception.code, "template_limit_exceeded")

    def test_import_template_rejects_bad_columns(self):
        for bad in ([], [{"id": "todo", "label": {"zh": "a", "en": "a"}}],
                    [{"id": "todo"}, {"id": "todo"}, {"id": "assigned"}, {"id": "in_progress"},
                     {"id": "blocked"}, {"id": "review"}],
                    [{"id": "nope", "label": {"zh": "a", "en": "a"}}] * 6):
            with self.assertRaises(methods.PropMethodError) as caught:
                self.call("importTemplate", {"name": "坏模板", "columns": bad})
            self.assertEqual(caught.exception.code, "invalid_template")
        # 只给中文列名时英文回退默认，不报错
        payload = [{"id": status, "label": {"zh": f"列{status}"}} for status in methods.STATUS_IDS]
        result = self.call("importTemplate", {"name": "只有中文", "columns": payload})
        self.assertEqual(result["columns"][0]["label"]["en"], methods.DEFAULT_LABELS["todo"][1])

    def test_xr_pick_is_synchronous_boolean(self):
        """XR pick 必须是同步布尔：async 返回的 Promise 恒为真，会吞掉所有点击，
        看板摆进 3D 后人类就选不中它、也就改不了位置和大小。"""
        root = Path(__file__).resolve().parent.parent
        renderer = (root / "app/prop_packages/task_board/render.js").read_text(encoding="utf-8")
        self.assertIn("pick: activate", renderer)
        self.assertNotIn("async function activate", renderer)
        self.assertIn("function activate(hit)", renderer)
        host = (root / "static/xr/xr-files.js").read_text(encoding="utf-8")
        self.assertIn("rec.prop.pick(mp) === true", host)


if __name__ == "__main__":
    unittest.main()
