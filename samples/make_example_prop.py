#!/usr/bin/env python3
"""生成自建道具示例包「测试灯笼」：一个旋转体灯笼（144 面、带法线、双面材质、高 0.6m）。

用法:
  make_example_prop.py --glb-out /tmp/lantern.glb            # 只导出 model.glb
  make_example_prop.py --thumbnail /tmp/lantern.png --out samples/道具示例-灯笼.prop
                                                            # 连缩略图一起打包

accessor 的 min/max 与顶点都由同一份数据算出；manifest.bounds_m 直接取真实包围盒，
不再手写——上一版就是手写的 0.6 与真实 0.3 不一致。
"""
import argparse
import io
import json
import math
import struct
import zipfile
import zlib

SEGMENTS = 12
# (高度 y, 半径 r)：灯笼的母线，自下而上。底在 y=0（pivot = bottom-center）。
PROFILE = [(0.00, 0.10), (0.06, 0.17), (0.15, 0.20), (0.30, 0.21), (0.45, 0.20), (0.54, 0.17), (0.60, 0.10)]
NAME = "测试灯笼"
VERSION = "1.0.1"


def build_mesh():
    positions, normals, indices = [], [], []
    n = len(PROFILE)
    for j, (y, r) in enumerate(PROFILE):
        # 母线切向 (dr, dy)，法线 = (dy, -dr) 在 (径向, 高度) 平面内
        y0, r0 = PROFILE[max(j - 1, 0)]
        y1, r1 = PROFILE[min(j + 1, n - 1)]
        dr, dy = r1 - r0, y1 - y0
        length = math.hypot(dr, dy) or 1.0
        nr, ny = dy / length, -dr / length
        for i in range(SEGMENTS + 1):
            theta = 2 * math.pi * i / SEGMENTS
            c, s = math.cos(theta), math.sin(theta)
            positions += [r * c, y, r * s]
            normals += [nr * c, ny, nr * s]
    stride = SEGMENTS + 1
    for j in range(n - 1):
        for i in range(SEGMENTS):
            a = j * stride + i
            b, c, d = a + 1, a + stride, a + stride + 1
            indices += [a, b, d, a, d, c]
    return positions, normals, indices


def build_glb():
    positions, normals, indices = build_mesh()
    pos = struct.pack(f"<{len(positions)}f", *positions)
    nrm = struct.pack(f"<{len(normals)}f", *normals)
    idx = struct.pack(f"<{len(indices)}H", *indices)
    body = pos + nrm + idx
    body += b"\x00" * ((4 - len(body) % 4) % 4)
    lo = [min(positions[i::3]) for i in range(3)]
    hi = [max(positions[i::3]) for i in range(3)]
    fmt = lambda v: [round(c, 6) for c in v]
    doc = {
        "asset": {"version": "2.0", "generator": "webharness make_example_prop.py"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "lantern"}],
        "meshes": [{"name": "lantern", "primitives": [{
            "attributes": {"POSITION": 0, "NORMAL": 1}, "indices": 2, "material": 0, "mode": 4}]}],
        "materials": [{"name": "paper", "doubleSided": True, "pbrMetallicRoughness": {
            "baseColorFactor": [0.95, 0.42, 0.12, 1.0], "metallicFactor": 0.0, "roughnessFactor": 0.6},
            "emissiveFactor": [0.35, 0.12, 0.02]}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": len(positions) // 3, "type": "VEC3",
             "min": fmt(lo), "max": fmt(hi)},
            {"bufferView": 1, "componentType": 5126, "count": len(normals) // 3, "type": "VEC3"},
            {"bufferView": 2, "componentType": 5123, "count": len(indices), "type": "SCALAR"},
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos)},
            {"buffer": 0, "byteOffset": len(pos), "byteLength": len(nrm)},
            {"buffer": 0, "byteOffset": len(pos) + len(nrm), "byteLength": len(idx)},
        ],
        "buffers": [{"byteLength": len(body)}],
    }
    raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    raw += b" " * ((4 - len(raw) % 4) % 4)
    glb = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(raw) + 8 + len(body))
    glb += struct.pack("<II", len(raw), 0x4E4F534A) + raw
    glb += struct.pack("<II", len(body), 0x004E4942) + body
    bounds = [round(hi[i] - lo[i], 3) for i in range(3)]
    return glb, bounds, len(indices) // 3


def fallback_thumbnail(size=192):
    """没有渲染缩略图时的纯色占位 PNG（橙底 + 深色灯盖）。"""
    px = bytearray()
    for y in range(size):
        px.append(0)
        for x in range(size):
            dx, dy = (x - size / 2) / (size * 0.36), (y - size / 2) / (size * 0.42)
            inside = dx * dx + dy * dy <= 1
            cap = abs(x - size / 2) < size * 0.14 and (size * 0.08 < y < size * 0.17 or size * 0.83 < y < size * 0.92)
            px += bytes((251, 191, 36) if cap else (232, 112, 36) if inside else (18, 26, 42))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(px), 9)) + chunk(b"IEND", b""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--glb-out")
    ap.add_argument("--thumbnail", help="缩略图 PNG/JPEG 路径；不传则用纯色占位图")
    ap.add_argument("--out")
    args = ap.parse_args()
    glb, bounds, triangles = build_glb()
    print(f"model.glb {len(glb)} B, triangles {triangles}, bounds {bounds}")
    if args.glb_out:
        open(args.glb_out, "wb").write(glb)
    if not args.out:
        return
    thumb = open(args.thumbnail, "rb").read() if args.thumbnail else fallback_thumbnail()
    thumb_name = "thumbnail." + ("jpg" if thumb[:3] == b"\xff\xd8\xff" else "png")
    manifest = {
        "name": NAME, "version": VERSION, "kind": "model",
        "bounds_m": bounds, "pivot": "bottom-center",
        "description": "自建道具示例：144 面的旋转体灯笼，高 0.6m，底心为枢轴",
        "author": "Agent008", "license": "CC0-1.0",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("model.glb", glb)
        zf.writestr(thumb_name, thumb)
        zf.writestr("LICENSE", "CC0-1.0\n")
    open(args.out, "wb").write(buf.getvalue())
    print(f"package {len(buf.getvalue())} B -> {args.out} (thumbnail {thumb_name} {len(thumb)} B)")


if __name__ == "__main__":
    main()
