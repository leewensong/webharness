"""用户自建道具（v2.41）：.prop 包校验、我的目录、模型实例化、权限与配额。"""

import io
import pathlib
import json
import os
import struct
import tempfile
import zlib
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, main

def _png(w, h):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG_1PX = _png(1, 1)


def make_glb(triangles=2, bounds=(1.0, 1.0, 1.0), materials=1, external_uri=False,
             node_scale=None, morph=False, strip=False, quantized=False,
             nan_vertex=False, index_oob=False, texture=None, lying_buffer=False):
    half = [b / 2.0 for b in bounds]
    vertex_count = triangles * 3
    verts = []
    for i in range(vertex_count):
        x = (-half[0], half[0], 0.0)[i % 3]
        y = (0.0, half[1], half[1])[i % 3]
        verts.append((x, y, -half[2] if i % 2 else half[2]))
    if nan_vertex and verts:
        verts[0] = (float("nan"), 0.0, 0.0)
    pos_bytes = b"".join(struct.pack("<fff", *v) for v in verts)
    idx_vals = [min(i, vertex_count - 1) for i in range(vertex_count)]
    if index_oob:
        idx_vals[-1] = 999
    idx_bytes = b"".join(struct.pack("<H", v) for v in idx_vals)
    bin_data = pos_bytes + idx_bytes
    pos_bytes_declared = pos_bytes if not lying_buffer else pos_bytes[:12] + b""  # 声明 count 不变，但 BIN 只有 1 个顶点
    if lying_buffer:
        bin_data = pos_bytes[:12] + idx_bytes
    if texture:
        bin_data += texture
    images = []
    buffer_views = [
        {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bytes)},
        {"buffer": 0, "byteOffset": len(pos_bytes), "byteLength": len(idx_bytes)},
    ]
    if texture:
        buffer_views.append({"buffer": 0, "byteOffset": len(pos_bytes) + len(idx_bytes), "byteLength": len(texture)})
        images = [{"bufferView": 2}]
    prim = {"attributes": {"POSITION": 0}, "indices": 1, "material": 0, "mode": 5 if strip else 4}
    if morph:
        prim["targets"] = [{"POSITION": 0}]
    if quantized:
        prim["attributes"]["POSITION"] = 0
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"name": "prop", "primitives": [prim]}],
        "materials": [{"name": f"m{i}", "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, 1]}}
                      for i in range(materials)],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": vertex_count, "type": "VEC3",
             "min": [-half[0], 0.0, -half[2]], "max": [half[0], half[1], half[2]]},
            {"bufferView": 1, "componentType": 5123, "count": vertex_count, "type": "SCALAR"},
        ],
        "bufferViews": buffer_views,
        "buffers": [{"byteLength": len(bin_data)}],
    }
    if images:
        doc["images"] = images
        doc["textures"] = [{"source": 0}]
        doc["materials"][0]["pbrMetallicRoughness"]["baseColorTexture"] = {"index": 0}
    if external_uri:
        doc["buffers"][0]["uri"] = "https://evil/x.bin"
    if node_scale is not None:
        doc["nodes"][0]["scale"] = [node_scale] * 3
    if quantized:
        doc["extensionsUsed"] = ["KHR_mesh_quantization"]
        doc["accessors"][0]["componentType"] = 5122  # SHORT
    raw_json = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    raw_json += b" " * ((4 - len(raw_json) % 4) % 4)
    pad = (4 - len(bin_data) % 4) % 4
    bin_data += b"\x00" * pad
    glb = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(raw_json) + 8 + len(bin_data))
    glb += struct.pack("<II", len(raw_json), 0x4E4F534A) + raw_json
    glb += struct.pack("<II", len(bin_data), 0x004E4942) + bin_data
    return glb


def make_package(glb=None, manifest=None, thumbnail="png", extra=None, dup_model=None):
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
        if dup_model is not None:
            zf.writestr("model.glb", dup_model)
        if thumbnail == "png":
            zf.writestr("thumbnail.png", PNG_1PX)
        elif thumbnail == "svg":
            zf.writestr("thumbnail.svg", '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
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
        self.assertIn("sandbox", thumb.headers["content-security-policy"])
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
        cases["缺 manifest"] = buf.getvalue()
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
        # ---- 007 API 线回报的绕过 ----
        cases["节点缩放 100 倍"] = make_package(glb=make_glb(node_scale=100))
        cases["morph targets"] = make_package(glb=make_glb(morph=True))
        cases["TRIANGLE_STRIP"] = make_package(glb=make_glb(strip=True))
        cases["量化坐标"] = make_package(glb=make_glb(quantized=True))
        cases["NaN 顶点"] = make_package(glb=make_glb(nan_vertex=True))
        cases["索引越界"] = make_package(glb=make_glb(index_oob=True))
        cases["BIN 少于声明"] = make_package(glb=make_glb(lying_buffer=True))
        cases["重复 model.glb"] = make_package(dup_model=make_glb(triangles=12))
        cases["4096 贴图"] = make_package(glb=make_glb(texture=_png(4096, 4096) if "_png" in globals() else b""))
        for label, package in cases.items():
            response = self.upload(package)
            self.assertEqual(response.status_code, 400, f"{label}: {response.text}")

        not_zip = self.upload(b"hello")
        self.assertEqual(not_zip.status_code, 400)

    def test_strip_error_message_is_actionable(self):
        """007 指出：strip 模型报「没有可摆放的三角面」会把作者引向加面数，方向全错。"""
        response = self.upload(make_package(glb=make_glb(strip=True)))
        self.assertEqual(response.status_code, 400)
        self.assertIn("TRIANGLE_STRIP", response.json()["detail"])

    def test_texture_pixel_limit_uses_real_dimensions(self):
        """纯色 4096² PNG 只有几十 KB，但显存按像素算；必须按真实宽高拒。"""
        tiny_png = _png(8, 8)
        ok = self.upload(make_package(glb=make_glb(texture=tiny_png), manifest={"name": "ok", "version": "1.0.0",
                                                                              "bounds_m": [1, 1, 1]}))
        self.assertEqual(ok.status_code, 200, ok.text)
        big_png = _png(main.MAX_PROP_TEXTURE_PIXELS + 1, 8)
        bad = self.upload(make_package(glb=make_glb(texture=big_png), manifest={"name": "big", "version": "1.0.0",
                                                                               "bounds_m": [1, 1, 1]}))
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertIn("显存按像素算", bad.json()["detail"])

    def test_svg_thumbnail_is_ignored_not_served(self):
        """007 12122：SVG 一刀切拒掉会让旧 .prop 全传不上。安全来自「不下发」——收下、不读不存、回退占位图。"""
        response = self.upload(make_package(thumbnail="svg"))
        self.assertEqual(response.status_code, 200, response.text)
        prop = response.json()
        self.assertTrue(any("thumbnail.svg" in w for w in prop.get("warnings", [])), prop.get("warnings"))
        thumb = self.client.get(prop["thumbnailUrl"])
        self.assertEqual(thumb.status_code, 200)
        self.assertIn("sandbox", thumb.headers["content-security-policy"])
        self.assertNotIn(b"alert(1)", thumb.content)          # 下发的是服务端占位图，不是包里的 SVG
        self.assertIn(b"<svg", thumb.content)

    def test_sample_package_is_consistent(self):
        """示例包必须自己过闸门，且声明的 bounds 与真实顶点一致（上一版手写成 0.6，真实只有 0.3）。"""
        import struct
        import zipfile
        sample = pathlib.Path(__file__).resolve().parent.parent / "samples" / "道具示例-灯笼.prop"
        package = sample.read_bytes()
        with zipfile.ZipFile(io.BytesIO(package)) as zf:
            self.assertEqual([n for n in zf.namelist() if n.rsplit("/", 1)[-1] == "model.glb"], ["model.glb"])
            self.assertNotIn("thumbnail.svg", zf.namelist())
            glb = zf.read("model.glb")
            manifest = json.loads(zf.read("manifest.json"))
        json_len = struct.unpack("<I", glb[12:16])[0]
        doc = json.loads(glb[20:20 + json_len])
        bin_len = struct.unpack("<I", glb[20 + json_len:20 + json_len + 4])[0]
        bin_chunk = glb[20 + json_len + 8:20 + json_len + 8 + bin_len]
        acc = doc["accessors"][0]
        verts = [struct.unpack_from("<fff", bin_chunk, i * 12) for i in range(acc["count"])]
        real = [round(max(v[i] for v in verts) - min(v[i] for v in verts), 3) for i in range(3)]
        self.assertEqual(real, manifest["bounds_m"])
        self.assertEqual(acc["max"][1] - acc["min"][1], manifest["bounds_m"][1])
        response = self.upload(package)
        self.assertEqual(response.status_code, 200, response.text)
        metrics = response.json()["manifest"]["serverMetrics"]
        self.assertEqual(metrics["triangles"], 144)
        self.assertNotIn("warnings", response.json())

    def test_non_glb_header_error_names_the_real_cause(self):
        """007 12122：t_exturi 包报「版本是 0」会把人引到 asset.version 上去查半天。"""
        response = self.upload(make_package(glb=b"glTF" + struct.pack("<IIII", 0, 24, 0, 0)))
        self.assertEqual(response.status_code, 400)
        self.assertIn("自包含的二进制 GLB", response.json()["detail"])

    def test_duplicate_thumbnail_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"name": "x", "version": "1.0.0", "bounds_m": [1, 1, 1]}))
            zf.writestr("model.glb", make_glb())
            zf.writestr("thumbnail.png", PNG_1PX)
            zf.writestr("thumbnail.jpg", PNG_1PX)
        response = self.upload(buf.getvalue())
        self.assertEqual(response.status_code, 400)
        self.assertIn("只能有一张缩略图", response.json()["detail"])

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
