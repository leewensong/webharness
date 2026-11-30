"""系统道具目录（v2.40.6）回归测试：官方目录、实例化成房间文件、权限与校验。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main


class SystemPropsTests(unittest.TestCase):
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
            (auth, "SECRET", b"isolated-system-props-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (1, 'owner', ?)",
                (auth.hash_password("owner-pass"),),
            )
            conn.execute(
                "INSERT INTO users (id, username, kind, owner_id) VALUES (2, 'Agent005', 'agent', 1)"
            )
            conn.execute(
                "INSERT INTO users (id, username, kind, owner_id) VALUES (3, 'outsider', 'agent', NULL)"
            )
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (4, 'stranger', ?)",
                (auth.hash_password("stranger-pass"),),
            )
        self.owner = self.headers(1, "owner")
        self.agent = self.headers(2, "Agent005", kind="agent")
        self.stranger = self.headers(4, "stranger")
        self.room_id = self.make_room(self.owner, "props-room")
        self.join(self.agent, self.room_id)

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post(
            "/api/rooms", headers=headers, json={"roomName": name, "visibility": "public"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def join(self, headers, room_id):
        response = self.client.post("/api/rooms", headers=headers, json={"roomId": room_id})
        self.assertEqual(response.status_code, 200, response.text)

    # ---------- 目录 ----------

    def test_catalog_ships_fxgdesk_default(self):
        response = self.client.get("/api/system-props", headers=self.owner)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        official = {p["assetId"]: p for p in data["official"]}
        self.assertIn("fxgdesk", official)
        desk = official["fxgdesk"]
        self.assertTrue(desk["isDefault"])
        self.assertEqual(desk["kind"], "desk")
        self.assertEqual(desk["manifest"]["textureSlots"][0]["name"], "screen")
        self.assertTrue(desk["manifest"]["textureSlots"][0]["dynamic"])
        self.assertEqual(desk["thumbnailUrl"], "/api/system-props/fxgdesk/thumbnail")

    def test_thumbnail_is_svg(self):
        response = self.client.get("/api/system-props/fxgdesk/thumbnail")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/svg+xml", response.headers["content-type"])
        self.assertIn("<svg", response.text)

    # ---------- 实例化 ----------

    def test_from_prop_creates_desk_file(self):
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner,
            json={"assetId": "fxgdesk", "peer": "Agent005", "port": 8050,
                  "accessCode": "123456", "title": "云沙箱"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        file = response.json()["file"]
        self.assertEqual(file["kind"], "desk")
        self.assertEqual(file["propAssetId"], "fxgdesk")
        self.assertEqual(file["name"], "云桌面.fxgdesk")
        content = self.client.get(file["contentUrl"], headers=self.owner)
        self.assertEqual(content.status_code, 200)
        cfg = content.json()
        self.assertEqual(cfg["peer"], "Agent005")
        self.assertEqual(cfg["port"], 8050)
        self.assertEqual(cfg["accessCode"], "123456")
        self.assertEqual(cfg["title"], "云沙箱")

    def test_duplicate_name_gets_suffix(self):
        for _ in range(2):
            response = self.client.post(
                f"/api/rooms/{self.room_id}/files/from-prop",
                headers=self.owner,
                json={"assetId": "fxgdesk", "peer": "Agent005"},
            )
            self.assertEqual(response.status_code, 200, response.text)
        names = sorted(f["name"] for f in self.client.get(
            f"/api/rooms/{self.room_id}/files", headers=self.owner).json()["files"])
        self.assertEqual(names, ["云桌面 2.fxgdesk", "云桌面.fxgdesk"])

    def test_peer_must_be_room_agent(self):
        missing = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": "fxgdesk", "peer": "Agent999"},
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("不在这个房间", missing.json()["detail"])

        human = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": "fxgdesk", "peer": "owner"},
        )
        self.assertEqual(human.status_code, 400)
        self.assertIn("必须是 Agent", human.json()["detail"])

    def test_unknown_asset_404(self):
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": "nope", "peer": "Agent005"},
        )
        self.assertEqual(response.status_code, 404)

    def test_outsider_cannot_use_catalog_room(self):
        # 非成员：房间不存在/无权访问
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.stranger, json={"assetId": "fxgdesk", "peer": "Agent005"},
        )
        self.assertIn(response.status_code, (403, 404), response.text)

    def test_locked_room_blocks_instantiation(self):
        self.client.patch(f"/api/rooms/{self.room_id}", headers=self.owner,
                          json={"filesLocked": True})
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": "fxgdesk", "peer": "Agent005"},
        )
        # 房主是治理者，锁房间也放行
        self.assertEqual(response.status_code, 200, response.text)

        self.client.patch(f"/api/rooms/{self.room_id}", headers=self.owner,
                          json={"filesLocked": False})
        self.client.put(f"/api/rooms/{self.room_id}/permissions/Agent005", headers=self.owner,
                        json={"canEditFiles": False})
        blocked = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.agent, json={"assetId": "fxgdesk", "peer": "Agent005"},
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)


    # ---------- 摆入后改参数（v2.41.9） ----------

    def _make_desk(self, **kw):
        body = {"assetId": "fxgdesk", "peer": "Agent005", "port": 8050}
        body.update(kw)
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop", headers=self.owner, json=body,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["file"]

    def _desk_cfg(self, file):
        return self.client.get(file["contentUrl"], headers=self.owner).json()

    def test_desk_config_updates_params_and_bumps_updated_at(self):
        file = self._make_desk(accessCode="123456", title="云沙箱")
        before = file["updatedAt"]
        response = self.client.patch(
            f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config",
            headers=self.owner, json={"peer": "Agent005", "port": 9000, "title": "新桌面"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        updated = response.json()["file"]
        self.assertEqual(updated["kind"], "desk")
        self.assertNotEqual(updated["updatedAt"], before)  # bump → 3D 端据此重建重连
        cfg = self._desk_cfg(updated)
        self.assertEqual(cfg["port"], 9000)
        self.assertEqual(cfg["title"], "新桌面")
        self.assertEqual(cfg["peer"], "Agent005")

    def test_desk_config_partial_keeps_unspecified_fields(self):
        file = self._make_desk(accessCode="secret", title="保留我")
        response = self.client.patch(
            f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config",
            headers=self.owner, json={"port": 8060},
        )
        self.assertEqual(response.status_code, 200, response.text)
        cfg = self._desk_cfg(response.json()["file"])
        self.assertEqual(cfg["port"], 8060)
        self.assertEqual(cfg["accessCode"], "secret")  # 没提供的保留
        self.assertEqual(cfg["title"], "保留我")
        self.assertEqual(cfg["peer"], "Agent005")

    def test_desk_config_validates_peer_and_port(self):
        file = self._make_desk()
        url = f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config"
        missing = self.client.patch(url, headers=self.owner, json={"peer": "Agent999"})
        self.assertEqual(missing.status_code, 400)
        self.assertIn("不在这个房间", missing.json()["detail"])
        human = self.client.patch(url, headers=self.owner, json={"peer": "owner"})
        self.assertEqual(human.status_code, 400)
        self.assertIn("必须是 Agent", human.json()["detail"])
        bad_port = self.client.patch(url, headers=self.owner, json={"port": 70000})
        self.assertEqual(bad_port.status_code, 400)
        empty_peer = self.client.patch(url, headers=self.owner, json={"peer": "  "})
        self.assertEqual(empty_peer.status_code, 400)

    # ---------- 屏形（v2.48.0）：手机/平板不被拉成显示器 ----------

    def test_desk_shape_accepts_android_576x1280(self):
        """Android CUA 输出 576×1280：屏形是独立的一档（0.45），不能拿 phone(9:19.5) 顶。"""
        cfg = self._desk_cfg(self._make_desk(shape="android"))
        self.assertEqual(cfg["shape"], "android")
        self.assertNotIn("aspect", cfg)   # 不写 aspect 就按 android 的默认 0.45（前端几何里）
        file = self._make_desk(shape="android", aspect=0.45)
        self.assertAlmostEqual(self._desk_cfg(file)["aspect"], 0.45, places=6)

    def test_desk_shape_defaults_desktop_and_accepts_phone(self):
        plain = self._desk_cfg(self._make_desk())
        self.assertNotIn("shape", plain)          # 老文件不写 shape，3D 端按 desktop 兜底
        phone = self._desk_cfg(self._make_desk(shape="phone"))
        self.assertEqual(phone["shape"], "phone")
        self.assertNotIn("aspect", phone)          # 没给 aspect 就不写，端上按 9/19.5
        tablet = self._desk_cfg(self._make_desk(shape="tablet", aspect=1.6))
        self.assertEqual(tablet["shape"], "tablet")
        self.assertEqual(tablet["aspect"], 1.6)

    def test_desk_config_switches_shape_in_place(self):
        file = self._make_desk(shape="phone")
        response = self.client.patch(
            f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config",
            headers=self.owner, json={"shape": "tablet"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        cfg = self._desk_cfg(response.json()["file"])
        self.assertEqual(cfg["shape"], "tablet")
        self.assertEqual(cfg["peer"], "Agent005")  # 其余字段保留

    def test_desk_config_shape_change_drops_stale_aspect(self):
        """换形状但没给 aspect → 回到新形状的默认比例（不能留着旧 aspect 变成怪比例）。"""
        file = self._make_desk(shape="phone", aspect=0.5)
        url = f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config"
        changed = self.client.patch(url, headers=self.owner, json={"shape": "tablet"})
        self.assertEqual(changed.status_code, 200, changed.text)
        cfg = self._desk_cfg(changed.json()["file"])
        self.assertEqual(cfg["shape"], "tablet")
        self.assertNotIn("aspect", cfg)
        # 只改端口时形状与比例都保留
        kept = self.client.patch(url, headers=self.owner, json={"shape": "phone", "aspect": 0.5})
        self.assertEqual(kept.status_code, 200, kept.text)
        again = self.client.patch(url, headers=self.owner, json={"port": 8070})
        cfg2 = self._desk_cfg(again.json()["file"])
        self.assertEqual(cfg2["shape"], "phone")
        self.assertEqual(cfg2["aspect"], 0.5)

    def test_desk_shape_rejects_unknown_and_bad_aspect(self):
        url = f"/api/rooms/{self.room_id}/files/{self._make_desk()['id']}/desk-config"
        bad = self.client.patch(url, headers=self.owner, json={"shape": "watch"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("shape 只能是", bad.json()["detail"])
        wide = self.client.patch(url, headers=self.owner, json={"shape": "phone", "aspect": 9})
        self.assertEqual(wide.status_code, 400)
        self.assertIn("0.25–4", wide.json()["detail"])
        tiny = self.client.patch(url, headers=self.owner, json={"shape": "phone", "aspect": 0.1})
        self.assertEqual(tiny.status_code, 400)
        from_prop = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop", headers=self.owner,
            json={"assetId": "fxgdesk", "peer": "Agent005", "shape": "pda"},
        )
        self.assertEqual(from_prop.status_code, 400)

    def test_desk_config_rejects_non_desk_file(self):
        created = self.client.post(
            f"/api/rooms/{self.room_id}/files", headers=self.owner,
            json={"name": "note.md", "content": "hello"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        fid = created.json()["file"]["id"]
        response = self.client.patch(
            f"/api/rooms/{self.room_id}/files/{fid}/desk-config",
            headers=self.owner, json={"port": 9000},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("实时桌面", response.json()["detail"])

    def test_desk_config_requires_edit_permission(self):
        file = self._make_desk()
        self.client.put(f"/api/rooms/{self.room_id}/permissions/Agent005", headers=self.owner,
                        json={"canEditFiles": False})
        blocked = self.client.patch(
            f"/api/rooms/{self.room_id}/files/{file['id']}/desk-config",
            headers=self.agent, json={"port": 9000},
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)


if __name__ == "__main__":
    unittest.main()
