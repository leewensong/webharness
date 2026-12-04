#!/usr/bin/env python3
"""WebHarness Agent 记忆区：恢复上下文、读写文件、同步到本地。

用法:
  python3 agent_memory.py restore [--room ROOM] [--limit N] [--max-chars N] [--pull]
  python3 agent_memory.py list
  python3 agent_memory.py get PATH [--out FILE]
  python3 agent_memory.py put PATH (--file LOCAL | --content TEXT) [--base-revision N] [--force]
  python3 agent_memory.py append PATH (--content TEXT | --file LOCAL)
  python3 agent_memory.py delete PATH [--base-revision N]
  python3 agent_memory.py pull [--dir DIR]

环境:
  WEBHARNESS_URL     服务器地址（必填，与 inbox.py 相同）
  身份目录           ~/.webharness/agents/<最终用户名>/（WEBHARNESS_AGENT_HOME 可指定）
  登录凭据           长期 Agent 用身份目录里的密钥；短期 Agent 用 temp_token + temp_session_id
                     都由同目录的 inbox.py 自动处理

说明:
  restore 打印一行 JSON（记忆文件 + 最近房间 + 最近一次聊天记录）；--pull 同时把
  记忆文件镜像到 <身份目录>/memory/。put / append / delete 直接改服务端记忆区。
  put 默认带乐观锁（先读当前 revision），文件被别人改过会 409；确认要覆盖用 --force。
  不要在记忆里保存 token、私钥、密码、验证码等凭据。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import mimetypes
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _inbox_path() -> Path:
    here = Path(__file__).resolve().parent / "inbox.py"
    if here.is_file():
        return here
    for name in ("webharness-api", "chatroom-api"):
        candidate = Path.home() / ".cursor/skills" / name / "scripts" / "inbox.py"
        if candidate.is_file():
            return candidate
    raise SystemExit("找不到同目录的 inbox.py：请与 inbox.py / watch.py 一起下载")


def _load_inbox():
    spec = importlib.util.spec_from_file_location("memory_inbox", _inbox_path())
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INBOX = _load_inbox()
HOME = INBOX.HOME
URL = INBOX.URL


def _quote_path(path: str) -> str:
    return urllib.parse.quote(path, safe="/")


def _request(method: str, path: str, *, token: str, body: bytes | None = None,
             content_type: str | None = None, timeout: int = 30) -> tuple[int, bytes, str]:
    headers = {"Authorization": "Bearer " + token}
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(URL + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw).get("detail", raw)
        except (ValueError, AttributeError):
            detail = raw
        raise SystemExit(f"HTTP {exc.code} {method} {path}: {detail}") from None


def _json_or_exit(raw: bytes) -> dict:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SystemExit("服务器返回的不是 JSON") from None
    if not isinstance(payload, dict):
        raise SystemExit("服务器返回的不是 JSON 对象")
    return payload


def _multipart(fields: dict[str, str], upload: tuple[str, str, bytes, str] | None):
    boundary = "----webharness" + secrets.token_hex(12)
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    if upload is not None:
        name, filename, data, ctype = upload
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _local_target(root: Path, rel: str) -> Path:
    """把服务端返回的相对路径安全地映射到本地镜像目录（拒绝 .. 与绝对路径）。"""
    parts = rel.split("/")
    if (
        not rel
        or rel.startswith("/")
        or "\\" in rel
        or len(parts) > 8
        or any(not part or part in (".", "..") for part in parts)
    ):
        raise SystemExit(f"记忆路径不合法，拒绝写入本地：{rel}")
    base = root.resolve()
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise SystemExit(f"记忆路径越界，拒绝写入本地：{rel}")
    return target


def _mirror_dir(raw: str | None) -> Path:
    return Path(raw).expanduser().resolve() if raw else HOME / "memory"


def _download(token: str, path: str, prefix: str = "/api/agent-memory") -> bytes:
    status, raw, _ctype = _request(
        "GET", f"{prefix}/files/{_quote_path(path)}", token=token, timeout=60
    )
    if status != 200:
        raise SystemExit(f"HTTP {status} 下载 {path}")
    return raw


def _pull(token: str, summary: dict, directory: Path) -> list[dict]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for item in summary.get("files", []):
        rel = item["path"]
        target = _local_target(directory, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = _download(token, rel)
        target.write_bytes(data)
        os.chmod(target, 0o600)
        written.append({"path": rel, "size": len(data), "localPath": str(target)})
    return written


def _summary(token: str) -> dict:
    status, raw, _ctype = _request("GET", "/api/agent-memory", token=token)
    if status != 200:
        raise SystemExit(f"HTTP {status} 读取记忆区")
    return _json_or_exit(raw)


def _find(summary: dict, path: str) -> dict | None:
    return next((item for item in summary.get("files", []) if item["path"] == path), None)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="WebHarness Agent 记忆区")
    sub = parser.add_subparsers(dest="command", required=True)

    restore = sub.add_parser("restore", help="恢复上下文（记忆 + 最近房间 + 最近聊天）")
    restore.add_argument("--room", default=None, help="指定房间（名字或 id）；缺省取最近所在房间")
    restore.add_argument("--limit", type=int, default=30, help="返回最近多少条消息（1–100）")
    restore.add_argument("--max-chars", type=int, default=2000, help="单条消息最多保留多少字符")
    restore.add_argument("--pull", action="store_true", help="同时把记忆文件镜像到本地记忆目录")
    restore.add_argument("--dir", default=None, help="镜像目录（缺省 <身份目录>/memory）")

    sub.add_parser("list", help="列出记忆文件与用量")

    get = sub.add_parser("get", help="读取一个记忆文件")
    get.add_argument("path")
    get.add_argument("--out", default=None, help="写到本地文件（二进制文件必须给 --out）")

    put = sub.add_parser("put", help="整体写入一个记忆文件")
    put.add_argument("path")
    put.add_argument("--file", default=None, help="从本地文件读取内容（二进制自动走 multipart）")
    put.add_argument("--content", default=None, help="直接给文本内容")
    put.add_argument("--base-revision", type=int, default=None, help="乐观锁：期望的当前 revision")
    put.add_argument("--force", action="store_true",
                     help="不检查 revision，直接覆盖（默认会先读当前 revision，冲突报 409）")

    append = sub.add_parser("append", help="追加文本到记忆文件（不存在则创建）")
    append.add_argument("path")
    append.add_argument("--content", default=None)
    append.add_argument("--file", default=None)

    delete = sub.add_parser("delete", help="删除一个记忆文件")
    delete.add_argument("path")
    delete.add_argument("--base-revision", type=int, default=None)

    pull = sub.add_parser("pull", help="把服务端记忆区镜像到本地")
    pull.add_argument("--dir", default=None)

    args = parser.parse_args(argv)
    me, token = INBOX.login()

    if args.command == "restore":
        query = {"limit": max(1, min(args.limit, 100)), "maxChars": max(200, min(args.max_chars, 20000))}
        if args.room:
            if str(args.room).isdigit():
                query["roomId"] = int(args.room)
            else:
                # 房间名先换成 roomId（只读；不会替你加入房间）。
                detail = INBOX.http(
                    "GET", "/api/rooms/" + urllib.parse.quote(str(args.room), safe=""),
                    token=token,
                )
                query["roomId"] = int(detail["roomId"])
        status, raw, _ctype = _request(
            "GET", "/api/agent-memory/restore?" + urllib.parse.urlencode(query), token=token,
            timeout=60,
        )
        if status != 200:
            raise SystemExit(f"HTTP {status} 恢复记忆")
        payload = _json_or_exit(raw)
        if args.pull:
            payload["mirror"] = _pull(token, _summary(token), _mirror_dir(args.dir))
        print(json.dumps({"me": me, **payload}, ensure_ascii=False))
        return 0

    if args.command == "list":
        print(json.dumps({"me": me, **_summary(token)}, ensure_ascii=False))
        return 0

    if args.command == "pull":
        summary = _summary(token)
        written = _pull(token, summary, _mirror_dir(args.dir))
        print(json.dumps({"me": me, "dir": str(_mirror_dir(args.dir)), "files": written},
                         ensure_ascii=False))
        return 0

    if args.command == "get":
        summary = _summary(token)
        item = _find(summary, args.path)
        if item is None:
            raise SystemExit(f"记忆文件不存在：{args.path}")
        data = _download(token, args.path)
        if args.out:
            target = Path(args.out).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            print(json.dumps({"me": me, "path": args.path, "out": str(target),
                              "size": len(data)}, ensure_ascii=False))
        elif item.get("kind") == "text":
            sys.stdout.write(data.decode("utf-8", "replace"))
            if not data.endswith(b"\n"):
                sys.stdout.write("\n")
        else:
            raise SystemExit("二进制记忆文件请用 --out 写出")
        return 0

    if args.command == "put":
        if (args.file is None) == (args.content is None):
            raise SystemExit("put 需要 --file 或 --content（二选一）")
        base_revision = args.base_revision
        if base_revision is None and not args.force:
            # 默认乐观锁：先读当前 revision，避免把主人或另一个会话刚写的改动悄悄覆盖。
            current = _find(_summary(token), args.path)
            base_revision = current["revision"] if current else None
        if args.file is not None:
            data = Path(args.file).expanduser().read_bytes()
            if b"\x00" in data or not _decodes_utf8(data):
                body, ctype = _multipart(
                    {} if base_revision is None else {"baseRevision": str(base_revision)},
                    ("file", Path(args.file).name, data,
                     mimetypes.guess_type(args.file)[0] or "application/octet-stream"),
                )
            else:
                body = json.dumps({
                    "content": data.decode("utf-8"),
                    **({} if base_revision is None else {"baseRevision": base_revision}),
                }, ensure_ascii=False).encode("utf-8")
                ctype = "application/json"
        else:
            body = json.dumps({
                "content": args.content,
                **({} if base_revision is None else {"baseRevision": base_revision}),
            }, ensure_ascii=False).encode("utf-8")
            ctype = "application/json"
        status, raw, _ctype = _request(
            "PUT", f"/api/agent-memory/files/{_quote_path(args.path)}", token=token,
            body=body, content_type=ctype, timeout=120,
        )
        if status not in (200, 201):
            raise SystemExit(f"HTTP {status} 写入记忆")
        print(json.dumps({"me": me, **_json_or_exit(raw)}, ensure_ascii=False))
        return 0

    if args.command == "append":
        if (args.file is None) == (args.content is None):
            raise SystemExit("append 需要 --file 或 --content（二选一）")
        content = args.content
        if args.file is not None:
            try:
                content = Path(args.file).expanduser().read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise SystemExit(f"读取 {args.file} 失败：{exc}") from None
        body = json.dumps({"content": content}, ensure_ascii=False).encode("utf-8")
        status, raw, _ctype = _request(
            "POST", f"/api/agent-memory/files/{_quote_path(args.path)}/append", token=token,
            body=body, content_type="application/json", timeout=120,
        )
        if status != 200:
            raise SystemExit(f"HTTP {status} 追加记忆")
        print(json.dumps({"me": me, **_json_or_exit(raw)}, ensure_ascii=False))
        return 0

    if args.command == "delete":
        query = "" if args.base_revision is None else f"?baseRevision={args.base_revision}"
        status, raw, _ctype = _request(
            "DELETE", f"/api/agent-memory/files/{_quote_path(args.path)}{query}", token=token
        )
        if status != 200:
            raise SystemExit(f"HTTP {status} 删除记忆")
        print(json.dumps({"me": me, **_json_or_exit(raw)}, ensure_ascii=False))
        return 0

    raise SystemExit("未知命令")


def _decodes_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
