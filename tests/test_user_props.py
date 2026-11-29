"""用户自建道具（v2.41）：.prop 包校验、我的目录、模型实例化、权限与配额。"""

import base64
import io
import json
import os
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def make_glb(triangles=2, bounds=(1.0, 1.0, 1.0), materials=1, external_uri=False):
    vertex_count = triangles * 3
    pos_bytes = vertex_count * 12
    idx_bytes = vertex_count * 2
    total = pos_bytes + idx_bytes
    half = [b / 2.0 for b in bounds]
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"name": "prop", "primitives": [
            {"attributes": {"POSITION": 0}, "indices": 1, "material": 0, "mode": 4}
        ]}],
        "materials": [{"name": f"m{i}", "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, 1]}}
                      for i in range(materials)],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": vertex_count, "type": "VEC3",
             "min": [-half[0], -half[1], -half[2]], "max": [half[0], half[1], half[2]]},
            {"bufferView": 1, "componentType": 5123, "count": vertex_count, "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": pos_bytes},
            {"buffer": 0, "byteOffset": pos_bytes, "byteLength": idx_bytes},
        ],
        "buffers": [{"byteLength": total}],
    }
    if external_uri:
        doc["buffers"][0]["uri"] = "prop.bin"
        doc.pop("bufferViews", None)
        doc.pop("accessors", None)
        doc["meshes"][0]["primitives"][0]["attributes"] = {"POSITION": 0}
        doc["accessors"] = [{"componentType": 5126, "count": vertex_count, "type": "VEC3"}]
    raw_json = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    raw_json += b" " * ((4 - len(raw_json) % 4) % 4)
    bin_data = b"\x00" * total
    glb = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(raw_json) + 8 + len(bin_data))
    glb += struct.pack("<II", len(raw_json), 0x4E4F534A) + raw_json
    glb += struct.pack("<II", len(bin_data), 0x004E4942) + bin_data
    return glb


def make_package(glb=None, manifest=None, thumbnail=True, extra=None):
    glb = glb if glb is not None else make_glb()
    manifest = manifest if manifest is not None else {
        "name": "灯笼",
        "version": "1.0.0",
        "kind": "model",
        "bounds_m": [0.4, 0.6, 0.4],
        "pivot": "bottom-center",
        "description": "测试用的小灯笼",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        zf.writestr("model.glb", glb)
        if thumbnail:
            zf.writestr("thumbnail.png", PNG_1PX)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


class UserPropsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, name, value in (
            (db, "DATA_DIR", root),
            (db, "DB_PATH", root / "test.db"),
            (db, "UPLOADS_DIR", root / "uploads"),
            (db, "FILES_DIR", root / "files"),
            (db, "LIBRARY_DIR", root / "library"),
            (db, "PROPS_DIR", root / "props"),
            (main, "UPLOADS_DIR", root / "uploads"),
            (main, "FILES_DIR", root / "files"),
            (main, "LIBRARY_DIR", root / "library"),
            (main, "PROPS_DIR", root / "props"),
            (auth, "SECRET", b"isolated-user-props-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        self.client = self.enterContext(TestClient(main.app))
        with db.get_db() as conn:
            conn.execute("INSERT INTO users (id, username, password_hash) VALUES (1, 'owner', ?)",
                         (auth.hash_password("owner-pass"),))
            conn.execute("INSERT INTO users (id, username, password_hash) VALUES (2, 'stranger', ?)",
                         (auth.hash_password("stranger-pass"),))
        self.owner = self.headers(1, "owner")
        self.stranger = self.headers(2, "stranger")
        self.room_id = self.make_room(self.owner, "prop-lab")

    @staticmethod
    def headers(user_id, username, kind="human"):
        return {"Authorization": "Bearer " + auth.create_token(user_id, username, kind, 0)}

    def make_room(self, headers, name):
        response = self.client.post("/api/rooms", headers=headers,
                                    json={"roomName": name, "visibility": "public"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roomId"]

    def upload(self, package=None, headers=None, filename="灯笼.prop"):
        return self.client.post(
            "/api/props",
            headers=headers or self.owner,
            files={"file": (filename, package if package is not None else make_package(),
                            "application/zip")},
        )

    # ---------- 上传与目录 ----------

    def test_upload_valid_package_becomes_private_prop(self):
        response = self.upload()
        self.assertEqual(response.status_code, 200, response.text)
        prop = response.json()
        self.assertTrue(prop["assetId"].startswith("u_"))
        self.assertEqual(prop["name"], "灯笼")
        self.assertEqual(prop["status"], "draft")
        self.assertTrue(prop["editable"])
        self.assertEqual(prop["thumbnailUrl"], f"/api/props/{prop['assetId']}/thumbnail")
        self.assertGreater(prop["size"], 0)
        self.assertEqual(prop["manifest"]["serverMetrics"]["triangles"], 2)

        catalog = self.client.get("/api/system-props", headers=self.owner).json()
        self.assertIn(prop["assetId"], [p["assetId"] for p in catalog["mine"]])
        self.assertNotIn(prop["assetId"], [p["assetId"] for p in self.client.get(
            "/api/system-props", headers=self.stranger).json()["mine"]])

        thumb = self.client.get(prop["thumbnailUrl"])
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.headers["content-type"], "image/png")
        self.assertEqual(thumb.content, PNG_1PX)

        model = self.client.get(prop["modelUrl"], headers=self.owner)
        self.assertEqual(model.status_code, 200)
        self.assertIn("model/gltf-binary", model.headers["content-type"])
        self.assertEqual(model.content[:4], b"glTF")
        self.assertEqual(self.client.get(prop["modelUrl"], headers=self.stranger).status_code, 403)

    def test_upload_rejects_broken_packages(self):
        cases = {}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("model.glb", make_glb())
        cases["真缺 manifest"] = buf.getvalue()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"name": "x", "version": "1.0.0",
                                                     "bounds_m": [1, 1, 1]}))
        cases["缺 model"] = buf.getvalue()
        cases["外链 buffer"] = make_package(glb=make_glb(external_uri=True))
        cases["面数超限"] = make_package(glb=make_glb(triangles=main.MAX_PROP_TRIANGLES + 1))
        cases["包围盒超限"] = make_package(glb=make_glb(bounds=(4.0, 1.0, 1.0)))
        cases["材质超限"] = make_package(glb=make_glb(materials=main.MAX_PROP_MATERIALS + 1))
        cases["版本号非法"] = make_package(manifest={"name": "x", "version": "v1",
                                                     "bounds_m": [1, 1, 1]})
        cases["kind 不支持"] = make_package(manifest={"name": "x", "version": "1.0.0",
                                                      "kind": "desk", "bounds_m": [1, 1, 1]})
        for label, package in cases.items():
            response = self.upload(package)
            self.assertEqual(response.status_code, 400, f"{label}: {response.text}")

        not_zip = self.upload(b"hello")
        self.assertEqual(not_zip.status_code, 400)

    def test_upload_rejects_oversized_model(self):
        glb = make_glb()
        padded = glb + b"\x00" * (main.MAX_PROP_MODEL_BYTES + 1 - len(glb))
        response = self.upload(make_package(glb=padded))
        self.assertEqual(response.status_code, 400)
        self.assertIn("600KB", response.json()["detail"])

    def test_quota_per_user(self):
        with patch.object(main, "MAX_PROPS_PER_USER", 1):
            self.assertEqual(self.upload().status_code, 200)
            second = self.upload()
        self.assertEqual(second.status_code, 400)
        self.assertIn("最多", second.json()["detail"])

    # ---------- 加入房间 ----------

    def test_add_model_prop_to_room_and_read_bytes(self):
        prop = self.upload().json()
        response = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": prop["assetId"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        file = response.json()["file"]
        self.assertEqual(file["kind"], "model")
        self.assertEqual(file["name"], "灯笼.glb")
        self.assertEqual(file["propAssetId"], prop["assetId"])
        content = self.client.get(file["contentUrl"], headers=self.owner)
        self.assertEqual(content.status_code, 200)
        self.assertEqual(content.content, make_glb())

        again = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": prop["assetId"]},
        )
        self.assertEqual(again.json()["file"]["name"], "灯笼 2.glb")

    def test_other_user_cannot_use_or_delete_my_prop(self):
        prop = self.upload().json()
        self.client.post("/api/rooms", headers=self.stranger, json={"roomId": self.room_id})
        use = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.stranger, json={"assetId": prop["assetId"]},
        )
        self.assertEqual(use.status_code, 403)
        delete = self.client.delete(f"/api/props/{prop['assetId']}", headers=self.stranger)
        self.assertEqual(delete.status_code, 403)
        self.assertEqual(self.client.delete("/api/props/fxgdesk", headers=self.owner).status_code, 403)

    def test_delete_prop_keeps_existing_room_file(self):
        prop = self.upload().json()
        file = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": prop["assetId"]},
        ).json()["file"]
        removed = self.client.delete(f"/api/props/{prop['assetId']}", headers=self.owner)
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(removed.json()["removed"])
        catalog = self.client.get("/api/system-props", headers=self.owner).json()
        self.assertNotIn(prop["assetId"], [p["assetId"] for p in catalog["mine"]])
        self.assertEqual(self.client.get(prop["modelUrl"], headers=self.owner).status_code, 404)
        self.assertEqual(self.client.get(file["contentUrl"], headers=self.owner).status_code, 200)
        again = self.client.post(
            f"/api/rooms/{self.room_id}/files/from-prop",
            headers=self.owner, json={"assetId": prop["assetId"]},
        )
        self.assertEqual(again.status_code, 404)


if __name__ == "__main__":
    unittest.main()
