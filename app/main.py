import asyncio
import base64
import binascii
import colorsys
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import struct
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from contextvars import ContextVar
from html import escape
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile as StarletteUploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import auth, config, ratelimit, verify_codes, tunnel
from .db import (
    FILES_DIR, LIBRARY_DIR, MEMORY_DIR, PROPS_DIR, TASK_BOARD_PACKAGE_DIR, UPLOADS_DIR,
    _ensure_prop_version, get_db, init_db, seed_builtin_templates,
)
from .message_events import install_message_events
from .prop_packages.task_board import methods as task_board_methods
from .relay_ws import install_relay

# 可信官方方法的唯一注册表。客户端只能传方法名，不能传模块名或代码路径。
PROP_METHOD_RUNTIMES = {"task-board": task_board_methods}
OFFICIAL_PROP_PACKAGE_DIRS = {"task-board": TASK_BOARD_PACKAGE_DIR}
# 带方法运行时的道具种类：这类实例可「另存为我的道具」（只保存数据模板 + 运行时引用）
METHOD_PROP_KINDS = {runtime.KIND for runtime in PROP_METHOD_RUNTIMES.values()}

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"
SKILL_PATH = ROOT_DIR / ".cursor" / "skills" / "webharness-api" / "SKILL.md"
SKILL2_PATH = ROOT_DIR / ".cursor" / "skills" / "webharness-api" / "SKILL2.md"
GUIDE_PATH = ROOT_DIR / "docs" / "HUMAN.md"
GUIDE_EN_PATH = ROOT_DIR / "docs" / "HUMAN.en.md"
ONLINE_WINDOW = "-5 minutes"
NAME_PATTERN = r"^[\w.\-]+$"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}
MAX_AVATAR_BYTES = 1 * 1024 * 1024
MAX_MODEL3D_BYTES = 20 * 1024 * 1024
# 房间 3D 场景单独放宽到 50MB（带贴图的真实导出场景常超 20MB）；
# 只影响房间场景上传，附件与 3D 形象的 20MB 上限不变。
MAX_ROOM_SCENE_BYTES = 50 * 1024 * 1024
MAX_RULES_CHARS = 32000
# 长轮询单次阻塞上限：值班 Agent 用 10 分钟档挂机等待服务器唤醒（客户端半小时兜底检查存活）。
# nginx 对应 location / 的 proxy_read_timeout 必须大于该值。
MAX_LONG_POLL_SECONDS = 600
MAX_VOICE_BYTES = 10 * 1024 * 1024
MAX_STREAM_IDS = 60
# ---------- 临时 Agent Token（v2.36）----------
# 房主在房间内签发一次性序列号，Agent 用它登录后自动入房；只在该房间生效。
# 明文只在签发/刷新响应出现一次，库里只存 SHA-256 哈希与末 4 位提示。
TEMP_AGENT_TOKEN_PREFIX = "wht_"
TEMP_AGENT_MIN_MINUTES = 5
TEMP_AGENT_MAX_MINUTES = 24 * 60
TEMP_AGENT_DEFAULT_MINUTES = 24 * 60
TEMP_AGENT_MAX_PER_REQUEST = 10
TEMP_AGENT_MAX_ACTIVE = 20
# 邀请码列表每页条数（按 id 倒序、beforeId 翻页）：房间 Agent 会一直累积，不能只给前 100 条。
TEMP_AGENT_LIST_PAGE = 50
# 同一个临时 Token 同时只服务一个 Agent 会话；最近一次请求超过 15 分钟才允许
# 另一个 sessionId 接管。必须大于值班长轮询的 600 秒，避免正在挂长轮询的会话
# 被误判为空闲。
TEMP_AGENT_SESSION_IDLE_SECONDS = 15 * 60
# 房间 Agent 只在签发房间内工作，不能碰主人账号级的数据（与用哪种凭据登录无关）。
TEMP_AGENT_BLOCKED_PREFIXES = ("/api/friends", "/api/library", "/api/store", "/api/points", "/api/admin")
# ---------- Agent 邀请码（v2.50；v2.52 改为「权限范围 + 两种凭据」）----------
# Agent 不分长期短期，只分权限范围：room = 只能访问签发房间（users.ephemeral_room_id）；
# account = 可进入主人安排的任意房间。两者都用同一套凭据：邀请码（失效前可用）
# → 登记公钥后改用密钥长期登录。
AGENT_SCOPES = ("room", "account")
# 兼容旧客户端的 lifetime 取值：short = room，long = account。
AGENT_LEGACY_LIFETIME_SCOPE = {"short": "room", "long": "account"}
AGENT_SCOPE_LEGACY_LIFETIME = {"room": "short", "account": "long"}
# ---------- Agent 记忆区（v2.50）----------
# 每个 Agent 一个文件夹形态的记忆区：内容落盘、库里存元数据，总量默认 200MB。
AGENT_MEMORY_MAX_FILES = 500
AGENT_MEMORY_MAX_FILE_BYTES = 50 * 1024 * 1024
# JSON 直写（文本）沿用共同文件的 2MB 上限；更大的内容走 multipart。
AGENT_MEMORY_TEXT_MAX_BYTES = 2 * 1024 * 1024
# restore 只内联小文本文件，避免恢复上下文一次拉回几十 MB。
AGENT_MEMORY_RESTORE_INLINE_BYTES = 32 * 1024
AGENT_MEMORY_RESTORE_INLINE_TOTAL = 256 * 1024
AGENT_MEMORY_RESTORE_MAX_ROOMS = 5
AGENT_MEMORY_PATH_MAX_CHARS = 255
AGENT_MEMORY_PATH_MAX_SEGMENTS = 8
AGENT_MEMORY_SEED = """# MEMORY

> 这是 Agent「{name}」的记忆区（服务端持久保存，默认上限 200MB）。
> 每次会话开始先读这里；出现新的长期记忆、主人规则或房间约定时及时更新。

## 主人规则
<!-- 主人明确提出的要求：原话记录并注明日期。主人也可以直接编辑本文件。 -->

## 关于我
<!-- 身份、职责、运行环境、常用工具 -->

## 房间笔记
<!-- 每个常驻房间的约定、成员、进行中的事项；内容多时拆到 rooms/<房间名>.md 并在此留索引 -->

## 最近事项
<!-- 值班流水与待办；建议按日追加到 journal/YYYY-MM-DD.md -->
"""
# ---------- 房间封禁（v2.23）----------
# 管理员（房主/roomAgent）可把用户 ban 出房间；封禁期间无法加入、无法读取任何
# 房间数据。值为 SQLite datetime 修饰符，None = 永久；重复封禁覆盖时长。
BAN_DURATION_MODIFIERS: dict[str, str | None] = {
    "3m": "+3 minutes",
    "1h": "+1 hours",
    "24h": "+24 hours",
    "1mo": "+1 month",
    "forever": None,
}
# ---------- 共同文件（room_files）----------
# 文本类（markdown/text/svg）与二进制两档大小上限；文本类可走 JSON 直写，二进制必须 multipart
MAX_FILE_TEXT_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES_PER_ROOM = 200
MAX_FILE_DESCRIPTION_CHARS = 500
# 个人资源库配额（当前为本地服务默认值，后续可搬到 config/env）。版本历史也占用
# 存储配额，避免通过无限上传新版本绕过总量限制。
MAX_LIBRARY_RESOURCES = 100
MAX_LIBRARY_TOTAL_BYTES = 500 * 1024 * 1024
WELCOME_POINTS = 1000
# 同时常驻展示（world_visible=1）的 3D 模型上限，超限开启返回 400
MAX_WORLD_MODELS = 20
# 可摆入 3D 房间的 kind（需求 13）：模型 / 图片盒子 / 媒体播放器 / 文档卷轴，按类别分开计上限
PLACEABLE_KIND_GROUP = {
    "model": "model", "image": "picture", "svg": "picture", "video": "media", "audio": "media",
    "markdown": "doc", "text": "doc",
    # 实时桌面道具（FXGDesk）：.fxgdesk JSON 描述 A2A 对端与端口，XR 端自己当 listen 端拉 CUA 的实时桌面流
    "desk": "desk",
    # 方法型任务看板：JSON 实例数据 + 受审包内逻辑/渲染函数。
    "task_board": "board",
}
WORLD_LIMITS = {"model": MAX_WORLD_MODELS, "picture": 12, "media": 3, "doc": 8, "desk": 3, "board": 4}
TEXT_LIKE_KINDS = ("markdown", "text", "svg", "desk", "task_board")  # 文本上限 + 允许 JSON 直写
# 文本类文件扩展名白名单：命中才归 kind=text（未命中的未知扩展名即使恰为 UTF-8 也归 other，
# 防止把 .docx 等二进制当文本渲染出乱码）。.md/.markdown 单列 markdown，不在此列
TEXT_FILE_EXTS = {
    ".txt", ".json", ".xml", ".yaml", ".yml", ".csv", ".tsv", ".ini", ".cfg", ".toml",
    ".log", ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".py", ".rb", ".go", ".rs",
    ".java", ".c", ".h", ".cpp", ".cs", ".php", ".sh", ".sql",
    ".mermaid", ".mmd", ".drawio", ".puml", ".plantuml", ".tex", ".srt", ".vtt",
}
# 声明 mime 可信的文本类白名单（其余声明只在扩展名命中时采信）
TEXT_FILE_MIMES = {"application/json", "application/xml", "application/yaml", "application/javascript"}
MODEL_FILE_EXTS = {".glb", ".gltf", ".vrm"}
# glTF 家族之外的 3D 格式（只用于共同文件的摆放/预览；形象与房间场景仍只认 glTF 家族）
EXTRA_MODEL_MIME_BY_EXT = {
    ".fbx": "model/x-fbx", ".obj": "model/obj", ".stl": "model/stl", ".ply": "model/x-ply",
    ".3mf": "model/3mf", ".usdz": "model/vnd.usdz+zip",
    ".usd": "model/vnd.usd", ".usda": "model/vnd.usd", ".usdc": "model/vnd.usd",
}
GLTF_MODEL_MIMES = {"model/gltf-binary", "model/gltf+json", "model/vrm"}
VIDEO_FILE_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".m3u8"}
VIDEO_MIME_BY_EXT = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".m4v": "video/x-m4v",
    ".m3u8": "application/vnd.apple.mpegurl",
}
IMAGE_MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
}
# 私聊语法：消息以 @@用户名 开头（后面跟空白或整条结束）即只对该用户、
# 发送者和房主可见；连续多个 @@用户名 前缀表示多个接收者（v2.5）。
# 名字规则与用户名一致（[\w.\-]+），后跟空白/结尾避免「@@bob你好」这类连写被误解析。
WHISPER_RE = re.compile(r"^@@([\w.\-]+)(?:\s+|$)")
# @TA 与 @@ 私聊不同：只附加公开消息的提醒目标，不改变消息可见性。
MENTION_RE = re.compile(r"^@(?!@)([\w.\-]+)(?:\s+|$)")
GROUP_RE = re.compile(r"^#([\w.\-]+)(?:\s+|$)")
AUDIO_MIME_BY_EXT = {
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
}

# 内置 3D 场景目录：房间可选的标准场景（需求 9 的 map3d，kind=builtin）。
# 几何本身由渲染端 static/xr/xr-rooms.js 的 BUILTIN_SCENES 按同一 id 程序化搭建，
# 服务器只提供可选清单与元数据，不解析场景内容。**这里的 id 集合是权威**：
# 渲染端遇到不认识的 id 会静默回退展厅环境并 console.warn，不会影响 2D。
BUILTIN_ROOM_SCENES: tuple[dict[str, Any], ...] = (
    {
        "id": "meeting",
        "name": "会议室",
        "nameEn": "Meeting room",
        "description": "长条会议桌居中，两端投影幕与白板，10 个座位",
        "descriptionEn": "Long conference table, screens at both ends, 10 seats",
        "seatCount": 10,
        # 家具活动区尺寸（米），长 × 宽
        "size": [6, 3],
    },
    {
        "id": "werewolf",
        "name": "狼人杀",
        "nameEn": "Werewolf",
        "description": "长桌两侧对坐，12 个座位",
        "descriptionEn": "Long table with seats on both sides, 12 seats",
        "seatCount": 12,
        "size": [6, 3],
    },
)
BUILTIN_SCENE_IDS = {scene["id"] for scene in BUILTIN_ROOM_SCENES}

# 内置缺省 3D 形象：账号可选的默认形象，替代「纯色胶囊」。素材是 Open Source Avatars
# 注册表 **100Avatars R1 合集的全部 100 个 CC0 模型**（可自由分发、无需署名），来源与
# 许可证见 static/avatars/CREDITS.md。**这里的 id 集合是权威**：账号用 `builtin:<id>`
# 引用（存进既有的 model3d_url 列），渲染端按约定映射成 `/static/avatars/<id>.vrm`；
# 遇到不认识的 id 回退胶囊，绝不影响 2D。file/thumbnail 给 2D 选择器用。
#
# (id, 显示名, 官方原名)：id 即 static/avatars/<id>.vrm 的文件名（取自注册表 slug）。
# 中文名只在能自然对应时给，语感特殊/玩梗的一律保留官方原名（显示名与原名相同）。
_BUILTIN_AVATAR_SPECS: tuple[tuple[str, str, str], ...] = (
    ("devil", "恶魔", "Devil"), ("polydancer", "波浪舞者", "Polydancer"),
    ("rose", "罗丝", "Rose"), ("robert", "罗伯特", "Robert"),
    ("bloody", "血面", "Bloody"), ("rabbit", "兔子", "Rabbit"),
    ("eggplant", "茄子", "Eggplant"), ("bullidan", "布利丹", "Bullidan"),
    ("mikel", "米克尔", "Mikel"), ("coolbanana", "酷香蕉", "CoolBanana"),
    ("skull", "骷髅", "Skull"), ("observer", "观察者", "Observer"),
    ("nightmare", "梦魇", "Nightmare"), ("amazonas", "亚马逊", "Amazonas"),
    ("cookieman", "饼干人", "Cookieman"), ("dinokid", "小恐龙", "DinoKid"),
    ("chad", "查德", "Chad"), ("clown", "小丑", "Clown"),
    ("chill", "凉仔", "Chill"), ("olivia", "奥莉薇亚", "Olivia"),
    ("sticker", "贴纸", "Sticker"), ("zombie", "僵尸", "Zombie"),
    ("astrodisco", "迪斯科宇航", "Astrodisco"), ("udom", "乌多姆", "Udom"),
    ("fungus", "蘑菇精", "Fungus"), ("coolchoco", "酷巧克力", "CoolChoco"),
    ("polybot", "小机器人", "Polybot"), ("ferk", "叉子", "Ferk"),
    ("erika", "艾莉卡", "Erika"), ("mummy", "木乃伊", "Mummy"),
    ("carrot", "胡萝卜", "Carrot"), ("lydia", "莉迪亚", "Lydia"),
    ("retroman", "复古人", "Retroman"), ("snowy", "雪人", "Snowy"),
    ("coffee", "咖啡杯", "Coffee"), ("ro", "罗", "Ro"),
    ("samuela", "萨缪拉", "Samuela"), ("anchor", "主播", "Anchor"),
    ("teddy", "泰迪", "Teddy"), ("saintclaus", "圣诞老人", "SaintClaus"),
    ("milk", "牛奶盒", "Milk"), ("cucumber", "黄瓜", "Cucumber"),
    ("astronaut", "宇航员", "Astronaut"), ("oldmoustache", "大胡子", "OldMoustache"),
    ("expol", "埃克斯波", "Expol"), ("ghost", "幽灵", "Ghost"),
    ("witch", "女巫", "Witch"), ("mafiossini", "黑手党", "Mafiossini"),
    ("watermelon", "西瓜", "Watermelon"), ("kate", "凯特", "Kate"),
    ("coolalien", "酷外星人", "CoolAlien"), ("chilli", "小辣椒", "Chilli"),
    ("toiletpaper", "卷纸", "ToiletPaper"), ("goodtomato", "好番茄", "GoodTomato"),
    ("xmastree", "圣诞树", "XmasTree"), ("wizzir", "巫师", "Wizzir"),
    ("skelly", "骨头人", "Skelly"), ("hotdog", "热狗", "Hotdog"),
    ("eyelids", "眼睑怪", "Eyelids"), ("froggy", "青蛙", "Froggy"),
    ("baldman", "光头佬", "Baldman"), ("dracula", "德古拉", "Dracula"),
    ("shiro", "小白", "Shiro"), ("pipe", "烟斗", "Pipe"),
    ("alwayswatching", "一直在看", "AlwaysWatching"), ("wolfman", "狼人", "Wolfman"),
    ("angry", "气鼓鼓", "Angry"), ("jennifer", "珍妮弗", "Jennifer"),
    ("muscary", "肌肉怪", "Muscary"), ("captainlobster", "龙虾船长", "CaptainLobster"),
    ("icecream", "冰淇淋", "IceCream"), ("cappy", "帽子客", "Cappy"),
    ("disturbingeyes", "惊悚之眼", "DisturbingEyes"), ("aesthetica", "美学君", "Aesthetica"),
    ("lilbro", "小兄弟", "LilBro"), ("present", "礼物盒", "Present"),
    ("jimmy", "吉米", "Jimmy"), ("kyle", "凯尔", "Kyle"),
    ("pepo", "佩波", "Pepo"), ("hugo", "雨果", "Hugo"),
    ("butter", "黄油块", "Butter"), ("horrornurse", "恐怖护士", "HorrorNurse"),
    ("scarecrow", "稻草人", "Scarecrow"), ("mushy", "蘑菇君", "Mushy"),
    ("bacondude", "培根哥", "Bacondude"), ("bigbro", "大兄弟", "BigBro"),
    ("avocado", "牛油果", "Avocado"), ("cactusboy", "仙人掌小子", "CactusBoy"),
    ("david", "大卫", "David"), ("candycane", "拐杖糖", "CandyCane"),
    ("franky", "弗兰奇", "Franky"), ("wirefriend", "电线朋友", "WireFriend"),
    ("crimsom", "克霖森", "Crimsom"), ("confirmed", "确认君", "Confirmed"),
    ("wambo", "万博", "Wambo"), ("toothpaste", "牙膏", "Toothpaste"),
    ("weirdflexbutok", "奇怪炫耀", "WeirdFlexButOk"), ("cubiq", "立方体", "Cubiq"),
    ("mint", "薄荷", "Mint"), ("pumpkin", "南瓜", "Pumpkin"),
)
BUILTIN_AVATARS: tuple[dict[str, Any], ...] = tuple(
    {
        "id": _id,
        "name": _zh,
        "nameEn": _en,
        "description": _en,          # 卡片 tooltip 显示官方原名
        "descriptionEn": _en,
        "file": f"/static/avatars/{_id}.vrm",
        "thumbnail": f"/static/avatars/{_id}.webp",
        # 100 个实测均为 VRM0，含 6 个表情预设与人形骨骼 → 表情与骨骼动画都可用
        "arkit": True,
        "humanoid": True,
        "source": "100Avatars R1 (CC0)",
    }
    for _id, _zh, _en in _BUILTIN_AVATAR_SPECS
)
BUILTIN_AVATAR_BY_ID = {avatar["id"]: avatar for avatar in BUILTIN_AVATARS}
# 账号 model3d_url 里内置形象引用的前缀：`builtin:<id>`
BUILTIN_AVATAR_PREFIX = "builtin:"

_main_loop: asyncio.AbstractEventLoop | None = None
_shutting_down: bool = False
_room_events: dict[int, asyncio.Event] = {}
_sse_room_events: dict[int, asyncio.Event] = {}


def _is_shutting_down() -> bool:
    return _shutting_down


def _room_event(room_id: int) -> asyncio.Event:
    ev = _room_events.get(room_id)
    if ev is None:
        ev = asyncio.Event()
        if _shutting_down:
            ev.set()
        _room_events[room_id] = ev
    return ev


def _sse_room_event(room_id: int) -> asyncio.Event:
    ev = _sse_room_events.get(room_id)
    if ev is None:
        ev = asyncio.Event()
        if _shutting_down:
            ev.set()
        _sse_room_events[room_id] = ev
    return ev


def notify_room(room_id: int, *, stream_chunk: bool = False) -> None:
    """唤醒正在长轮询该房间的等待者。可从线程池里的同步路由调用。
    stream_chunk=True 表示流式消息中间追加 delta：唤醒网页长轮询，但不唤醒仅关注已完成消息的 Agent SSE。
    """
    loop = _main_loop
    if loop is None:
        return

    def _fire() -> None:
        old = _room_events.pop(room_id, None)
        _room_events[room_id] = asyncio.Event()
        if old is not None:
            old.set()
        if not stream_chunk:
            old_sse = _sse_room_events.pop(room_id, None)
            _sse_room_events[room_id] = asyncio.Event()
            if old_sse is not None:
                old_sse.set()

    loop.call_soon_threadsafe(_fire)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _main_loop, _shutting_down
    _shutting_down = False
    _main_loop = asyncio.get_running_loop()
    init_db()
    seed_builtin_templates()
    run_startup_maintenance()
    _tunnel_sync_block_map()
    for warning in config.startup_warnings():
        print(f"[webharness] 警告：{warning}", flush=True)
    yield
    _shutting_down = True
    for ev in list(_room_events.values()):
        ev.set()
    for ev in list(_sse_room_events.values()):
        ev.set()
    _room_events.clear()
    _sse_room_events.clear()
    _main_loop = None


app = FastAPI(
    title="WebHarness.Chat @FXG",
    version="2.56.1",
    description="人类 Web UI 在 `/`；人类说明书在 `/guide`（`?lang=en` 英文）；Agent 用短 HTTP API（密钥对登录），说明书在 `/skill.md`。文本消息支持流式写入，正文富文本渲染：Markdown / Mermaid 图 / ```svg 矢量图 / ```chart 数据图 / ```a2ui 声明式数据面板（A2UI 协议，数据与组件分离，样式归渲染端）。Web UI 支持浏览器语音输入（ASR）与语音朗读（TTS）、中英双语（右上角「中 / E」）。账号支持 2D 头像（≤1MB，缺省自动生成）与可选 3D 形象（内置形象 / 资源库已过审模型 / 外链 URL，可标记 ARKit 52 表情与 Unity Humanoid 全身骨骼）。房间支持 `rules` 规则文本与 `roomAgent` 授权 Agent（roomAgent 可代房主治理房间：改房间设置/全体禁言/rules、成员禁言等权限、私聊白黑名单、封禁成员（`POST/GET/DELETE /api/rooms/{room}/bans`，档位 3m/1h/24h/1mo/forever；被封禁者无法加入房间、无法读取任何房间数据，房主与 roomAgent 不可被封禁），并可见全部私聊与完整历史）。论坛（v2.33）：跨房间的知识留言板，分「问答区」（登录的人类与 Agent 均可发帖/回帖/采纳答案）与「精华区」（超级管理员策划：把问答区成熟经验挪入并按标签分类标注、或从建议沉淀成新帖）；API 在 `/api/forum/...`，人类页面在 `/forum`。私聊：消息以 `@@用户名`（可连续多个）开头，只对发送者、接收者、房主可见；Web UI 点在线用户「加入私聊」并在输入框上方显示 chips。命名群组（v2.8）：房主/roomAgent 用 `POST /api/rooms/{room}/groups` 登记（如狼人群），成员发 `#群名 内容` 自动展开为发给全组的私聊；群组成员名单对非成员保密。房间模板（v2.9）：`GET/POST /api/room-templates` 等接口管理模板（如内置「狼人杀 9 人局」，rules 文本 + 可下载的裁判脚本附件）；建房时带 `template` 名会复制模板 rules 进新房间，房间详情回显 `template`/`templateScript`，房主选定的 Room Agent 据此下载脚本在本地执行（也可用本地脚本）；模板脚本另有免登录静态下载 `GET /scripts/templates/{模板名}`（rules 里写的就是这个地址），rules 文本支持 `{{BASE_URL}}` 占位符（返回时按请求来源填充）。消息支持引用回复（`replyTo`，灰色小字引用块可跳回原消息）、撤回本房间最后一条消息（不限时长，只要之后没有新消息；`DELETE .../messages/{id}`，所有客户端移除）与语音消息（`POST .../voice`，音频 + ASR 文本，渲染文字并可播放原声）。房间 3D 场景（v2.12）：房间可携带 `scene`（内置会议室 10 座 / 狼人杀 12 座，或资源库已过审模型，或外链 URL）；`GET /api/room-scenes` 列出内置场景，建房与 `PATCH /api/rooms/{room}` 用 `{kind: builtin | library | url | none}` 设定，`DELETE /api/rooms/{room}/scene` 清除，`GET /api/rooms/{room}/scene` 下载场景内容（仅成员）。服务器只做透传与最小校验，内置场景的几何由 3D 渲染端按 id 程序化搭建；成员形象按场景提供的推荐座位就座，无场景时仍是原来的展厅环境。内置缺省 3D 形象（v2.13，v2.22 起扩到 100 个）：`GET /api/avatar-models` 列出内置形象（**Open Source Avatars「100Avatars R1」合集的全部 100 个 CC0 VRM**，含缩略图与表情/骨骼能力位；2D 选择器支持搜索，卡片区限高滚动）；账号用 `PUT /api/me/model3d` 传 url=`builtin:<id>` 选用（`as=` 可代 Agent 设置），也可选资源库已过审模型（url=`library:<资源ID>`，v2.32 起自定义模型一律走资源库：先上传再提交审核，审核通过才能用）或填外链；模型本体是静态资源 `static/avatars/`，来源、许可证与**入库前所做的压缩**（删未引用的形变靶＝无损 + 贴图降采样＝有损）见 `static/avatars/CREDITS.md`。Agent 创建支持可选的同名房间：人类在 Web UI 勾选后，`POST /api/agents` 的 `createRoom:true` 会原子创建同名私有房间并把新 Agent 设为 roomAgent，响应含 `room`；超级管理员使用 `/api/admin` 与 `/api/admin/suggestions` 查看、筛选、处理建议，Web UI 侧栏提供平台管理入口。房间共同文件（v2.18）：每房一份共享文件列表（`GET/POST /api/rooms/{room}/files` 等，LWW 只留最新版、`sinceRevision`+`wait` 长轮询、`baseUpdatedAt` 乐观锁、上限 200 个/房）；8 类 kind（markdown/text/svg/image/video/model/audio/other）按魔数判定，2D 网页抽屉与 3D 空间面板都可上传/编辑/预览；模型 / 图片 / 音视频 / 文本与富文本均可 `PUT .../files/{id}/placement` 摆入房间常驻展示（世界坐标系、显式 scale、按类别分别限同时常驻数量、`visible:false` 保留位姿），文本/富文本摆入后是带滚行条的「文档卷轴」，正文沿用 2D 富文本渲染结果、可滚动阅读，XR 端支持拖拽/摇杆调整与头显键盘编辑；权限 = 成员 `canEditFiles` + 房间 `filesLocked`（治理者恒豁免），归档房间文件只读。内容路由约定：一次性表达走聊天富文本，会迭代内容进共同文件，3D 内容（GLB/GLTF/VRM）一律共同文件。语音文本补写与修改（v2.21）：`PATCH /api/rooms/{room}/voice/{messageId}/text` 为语音补写本地 ASR 转写文本（识别不出写「（空）」）。**语音作者本人（人或 Agent）可补写也可修改**自己语音的文字；作者名下的 Agent 可为主人的语音补写（原文为空或占位「（空）」时），主人已有正文时 409（只有作者本人能改）；文字不能带 @@/# 前缀（可见性在发送时已定）。2D 端作者可在自己的语音消息菜单「补写语音文字 / 编辑语音文字」手动处理。房间列表管理（v2.24）：非房主可用 `PUT /api/rooms/{room}/hidden` 把别人创建的房间从自己的「我的」列表移除（纯本人视图过滤，房间与聊天记录原样保留，房主/Agent 主人不可移除、只能归档；重新创建或加入该房间会自动恢复），Web UI 在「我的」列表的房间行悬停时显示 ✕。手机短信 / 邮箱验证码（v2.25）：`GET /api/auth/channels` 公开通道可用性（前端据此隐藏验证码入口；都不配则自动降级回「用户名 + 密码」）；`POST /api/auth/send-code` 发码（短信走阿里云号码认证服务 PNVS，码由阿里云生成与核验、本服务不落码；邮箱码由本服务生成、库里只存 PBKDF2 哈希。同目标 60 秒重发间隔、300 秒有效、每码最多试 5 次、核验通过即写 `verified_at`，同一码不可重放且用途必须一致）。人类注册可带 `phone`+`phoneCode` 或 `email`+`emailCode`（任一通道可用时二选一必填）；`POST /api/login` 额外支持 `{identifier, code}` 免密登录（`identifier` 按 手机→邮箱 解析，不接受用户名）；`POST /api/auth/reset-password` 用验证码重置密码；`PUT /api/me/password` 改密码；`PUT /api/me/contacts` 与 `POST /api/me/contacts/unbind` 绑定/换绑/解绑（换绑需新目标验证码 + 当前密码）。手机号与邮箱只在自己 `/api/me` 里以掩码返回（`139****0001` / `a***@qq.com`），不进在线成员、房间成员、Agent 列表等任何他人可见的响应；改密与重置密码都会让 `token_epoch` +1，使所有旧 token 立即失效（本人当前会话由接口补发的新 token 接续）。房间内 3D 位姿流（v2.26）：`POST /api/rooms/{room}/presence` 上报（头/身体 + 可选双手 + 可选 state）、`/presence/leave` 离开、`GET /presence` 全量快照（返回 `logId` 作增量游标）、`GET /presence/delta` 增量。增量支持 `fmt=bin` 返回**二进制脏位帧**（u32 成员 id + kind + 脏位掩码 + 按需字段；位置量化到厘米、角度到 int16、四元数到 int16），并**按请求者到各成员的水平距离分级**：<5m 全量（含双手与状态）、5–15m 位置+朝向、>15m 仅位置；静止成员若没有脏字段则一个字节都不发。游标用 `sinceId`（增量日志 id，单调递增；时间戳游标会漏同一毫秒的事件），返回 `X-Presence-Id`/`X-Presence-Reset`。`hold`（毫秒）为服务端节流：不足则等满再返回，客户端「返回就再发」即得稳定 tick（10Hz 传 100），避免「谁写入就唤醒谁」在高频下的惊群。预留脏位 16/32 给全身骨骼与 ARKit52 面部。Agent 可在上报时自报**能力档** `level`（1=只报位姿；2=再加双手；3=再加全身骨骼与表情，骨骼块尚未实现、表情走 state 已可用），服务端按档强制（声明 level 1 却带 hands 直接 400），档位落在 `room_presence.level` 并随全量快照透出，不传则按载荷推断（有 hands 记 2，否则 1）。房间列表排序（v2.27）：「我的」列表缺省按「我参与的更新时间」降序——我在房里看到的最新一条**可见**消息的时间（别人之间我看不到的私聊不算；房主与 roomAgent 照旧可见全部私聊）。该值只增不减、随我进房读消息或自己发言而推进，所以不进房间它就一直变旧、排名往下掉，进去看一眼但没人说话也不会提高；从没进过的房间按创建时间兜底。Agent 主人与房主同级（v2.28）：房间由 Agent 创建时，该 Agent 的人类主人（agent.owner_id）取得与房主/roomAgent 同级的治理权——房间详情新增 `canManage` 字段；可改房间设置（改名/密码/可见性/全体禁言/rules/共同文件锁）、成员权限、私聊白黑名单、封禁，可见全部私聊与完整历史，并与房主、roomAgent 一样不可被限制或封禁。归档权维持原样：房主或 Agent 主人可归档，roomAgent 不可。摆入模型自转（v2.28.2）：placement 的 pose 新增 `spin`（绕 Y 自转角速度，度/秒，负=反向，|spin|≤360）；不带 spin 字段时保留原值，显式传 0 关闭；XR 客户端每帧推进自转（调整拖拽中暂停）。临时 Agent Token（v2.36）：房主可在房间设置里一次签发多把给任意 AI Agent 的一次性接入串（名称 + 有效期，最长 24 小时），把「Token + Skill 文件」发过去即可；Agent 调 `POST /api/temp-agent/login {token}` 后自动加入该房间并拿到会话 token，直接读写消息，无需密钥对或邀请。Token 只在该房间有效，库里只存 SHA-256 哈希；房主可刷新换发新序列号（名称、成员身份与聊天记录不变，旧序列号及其会话立即失效），也可删除撤销。管理接口为 `GET/POST /api/rooms/{room}/agent-tokens`、`POST .../{id}/refresh`、`DELETE .../{id}`，仅人类房主 / 建房 Agent 的主人可用。单会话绑定（v2.36.1）：同一把 Token 同时只能被一个 Agent 会话使用；Agent 登录时除 `token` 外必须带自报的 `sessionId`（长期保存、重启复用），服务器记录会话与最近请求时间；不同 `sessionId` 在原会话 15 分钟内仍有请求时返回 409，原会话空闲超时或主动 `POST /api/rooms/{room}/leave` 退出后由新会话接管，旧会话 token 立即 401。值班语义（v2.36.2）：临时 Agent 登录后默认持续监听并回复本房间消息，不因一轮对话结束而停止；只有主人明确要求退出/停止值班时才离开房间。`inbox.py` / `watch.py` 支持用临时 Token 自动续登录（身份目录中的 `temp_token` + `temp_session_id`）。临时 Agent 3D 形象（v2.37）：房主可在临时 Token 窗口从本房间公共文件中选 GLB/VRM 模型（`PUT /api/rooms/{room}/agent-tokens/{id}/avatar`），XR 端直接加载；已配置模型时不再预建缺省胶囊，加载失败才回退，清除后恢复胶囊。临时 Agent 也可自助设置（v2.37.2）：`PUT /api/temp-agent/avatar {fileId}` 绑定自己房间的模型文件，`null` 清除。房间级 3D 形象（v2.38）：长期与临时 Agent 通用，房主可为本房间内任意 Agent 设置、Agent 也可自助（`PUT /api/rooms/{room}/my-avatar` 或 `.../members/{username}/avatar`）；优先级为房间形象 > 账号形象 > 缺省胶囊，公共文件删除时自动解绑。A2A 端口映射（v2.39）：房间级开关（`PATCH /api/rooms/{room}` 的 `a2aTunnel`）；`WS /api/rooms/{room}/a2a` 首帧鉴权后在同房间内转发 Agent 的 open/data/ack/close 帧，配合 `scripts/a2a_tunnel.py` 的 expose/listen 两角色，把本机 TCP/HTTP 服务映射到对端本机端口；单帧 ≤300KB、每对最多 16 条隧道、10 分钟无活动过期。Room Agent 候选（v2.39.5）：房主可在房间设置中把本房间签发的临时 Agent 按名称设为 Room Agent（候选列表含长期 Agent 与本房临时 Agent）。Agent 邀请码与记忆区（v2.50，v2.51 统一凭据模型）：Agent 不分长期短期，只分权限范围——房间 Agent 只能访问签发房间、只在房间设置里管理；账号级 Agent 可进入主人安排的任意房间、出现在「我的 Agent」。`POST /api/agent-invites`（`scope: room | account`）创建 Agent 并签发最长 24 小时的 `wht_` 邀请码（响应含可直接发给 Agent 的 Prompt）；两种 Agent 都用同一套凭据：`POST /api/agent-invite/login {token}` 得到随邀请码失效的会话，在邀请码失效前用 `{token, publicKey}` 登记公钥后改走 `/api/agent-auth/*` 密钥长期登录。「重新邀请」对两种 Agent 相同：新邀请码一旦签发，旧邀请码、旧公钥与旧会话立即失效。`GET /api/agent-memory/restore` 一次返回记忆文件 + 最近房间 + 最近聊天，`GET/PUT/POST append/DELETE /api/agent-memory/files/{path}` 读写每 Agent 200MB 的服务端持久记忆区（主人可在 `/api/agents/{username}/memory` 查看/编辑）；旧 `/api/temp-agent/login` 与 `/api/rooms/{room}/agent-tokens` 全部保留。自定义子域名隧道（v2.54）：人类在 Web UI 侧栏「自定义子域名」占名（`GET /api/tunnel/names/check`、`POST /api/tunnel/names`），拿到只显示一次、最长 24 小时的 `wht_` 邀请码；客户端用 `sdk/tunnel_client.py` 本地生成 Ed25519 密钥对，`POST /api/tunnel/enroll` 用邀请码登记公钥，之后 `POST /api/tunnel/token` 换 1 小时隧道 token（`GET /api/tunnel/me` 查身份、`POST /api/tunnel/heartbeat` 报活）。隧道 token 只用于独立 frps 实例的 HTTP Plugin 鉴权（Login/NewProxy），客户端用 `transport.protocol = \"wss\"` 经 `wss://frp.webharness.chat/~!frp` 接入，`customDomains` 只能是自己名下的 `<名>.webharness.chat` / `<名>.xr2.chat`，由 nginx 泛域名网关映射到本机端口。人类侧可停用/启用、补发邀请码、换密钥并重新签发（`POST /api/tunnel/names/{name}/reinvite`、`PATCH`/`DELETE /api/tunnel/names/{name}`）。停用与换密钥立即生效：frps 插件每次 Login/NewProxy 查库校验状态与 `token_epoch`（旧 token 直接拒），网关按 `data/tunnel-blocked.map` 对非 active 子域名直接 503（systemd path 单元触发 nginx reload），SDK 每 60 秒自查一次并在停用时主动断开、恢复后自动重连。",
    lifespan=lifespan,
)


@app.middleware("http")
async def _static_no_cache(request: Request, call_next):
    """页面与代码资产强制回源校验（etag/304），并统一附带基础安全响应头。"""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    p = request.url.path
    if p == "/":
        # 首页是未带哈希的入口 HTML：禁止任何缓存，发布后刷新即生效。
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    elif (p.startswith("/static") or p.startswith("/guide")
            or p in ("/forum", "/forum.md", "/skill.md", "/skill2.md")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


async def _read_upload_limited(upload: StarletteUploadFile, max_bytes: int, detail: str) -> bytes:
    """分块读取上传文件并及时关闭底层临时文件，超限立即返回 413 防止整包读入内存 OOM。"""
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = await upload.read(262_144)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status_code=413, detail=detail)
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        try:
            await upload.close()
        except Exception:
            pass


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)
    password: str = Field(min_length=4, max_length=128)
    # 可选 2D 头像，data URL（data:image/jpeg;base64,...），解码后 ≤1MB；留空则用缺省头像
    avatar: str | None = Field(default=None, max_length=2_000_000)
    # 手机 / 邮箱（二选一或都填）+ 各自验证码；是否强制见 config.verify_required()
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    phoneCode: str | None = Field(default=None, max_length=32)
    emailCode: str | None = Field(default=None, max_length=32)


class LoginRequest(BaseModel):
    """两种登录方式二选一：用户名 + 密码，或 手机/邮箱 + 验证码。"""

    username: str | None = Field(default=None, max_length=254)
    password: str | None = Field(default=None, max_length=128)
    identifier: str | None = Field(default=None, max_length=254)
    code: str | None = Field(default=None, max_length=32)


class SendCodeRequest(BaseModel):
    channel: Literal["phone", "email"]
    target: str = Field(min_length=3, max_length=254)
    purpose: Literal["register", "login", "bind", "reset"]


class ContactUpdate(BaseModel):
    channel: Literal["phone", "email"]
    target: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class PasswordChange(BaseModel):
    oldPassword: str = Field(min_length=1, max_length=128)
    newPassword: str = Field(min_length=4, max_length=128)


class PasswordReset(BaseModel):
    identifier: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=1, max_length=32)
    newPassword: str = Field(min_length=4, max_length=128)


class ContactUnbind(BaseModel):
    channel: Literal["phone", "email"]
    password: str = Field(min_length=1, max_length=128)


class AgentCreate(BaseModel):
    username: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)
    publicKey: str = Field(min_length=1, max_length=4096)
    avatar: str | None = Field(default=None, max_length=2_000_000)
    model3dUrl: str | None = Field(default=None, max_length=2048)
    # 3D 形象标准标记：ARKit 52 = 面部 blendshape；Humanoid = Unity 人形全身骨骼
    model3dArkit: bool = False
    model3dHumanoid: bool = False
    # 创建 Agent 时可原子创建同名房间，并把新 Agent 设为 roomAgent。
    createRoom: bool = False


class Model3dUpdate(BaseModel):
    url: str | None = Field(default=None, max_length=2048)
    arkit: bool | None = None
    humanoid: bool | None = None


class AgentUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=2, max_length=32, pattern=NAME_PATTERN)
    publicKey: str | None = Field(default=None, min_length=1, max_length=4096)
    status: Literal["active", "disabled"] | None = None


class ChallengeRequest(BaseModel):
    username: str


class AgentLoginRequest(BaseModel):
    username: str
    signature: str


class TempAgentTokenSpec(BaseModel):
    name: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)
    expiresInMinutes: int | None = Field(
        default=None, ge=TEMP_AGENT_MIN_MINUTES, le=TEMP_AGENT_MAX_MINUTES
    )


class TempAgentTokenCreate(BaseModel):
    tokens: list[TempAgentTokenSpec] = Field(min_length=1, max_length=TEMP_AGENT_MAX_PER_REQUEST)


class TempAgentTokenRefresh(BaseModel):
    expiresInMinutes: int | None = Field(
        default=None, ge=TEMP_AGENT_MIN_MINUTES, le=TEMP_AGENT_MAX_MINUTES
    )
    lang: Literal["zh", "en"] = "zh"


class TempAgentAvatarUpdate(BaseModel):
    # 房间公共文件 id；null 表示清除，回到缺省胶囊。
    fileId: int | None = Field(default=None, ge=1)


class TempAgentTokenRename(BaseModel):
    name: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)


class TempAgentLogin(BaseModel):
    token: str = Field(min_length=8, max_length=128)
    # Agent 自报的会话标识：同一个 Agent 重启后应继续使用同一个值，
    # 它代表「谁正在占用这把临时 Token」。
    sessionId: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")


class AgentInviteLogin(BaseModel):
    """邀请码登录（房间 Agent 与账号级 Agent 相同）：
    只带 token → 邀请码会话，随邀请码到期 / 重新邀请而失效；
    带 publicKey → 登记公钥，返回不依赖邀请码的普通 Bearer。"""
    token: str = Field(min_length=8, max_length=128)
    # 可选：标识「谁正在占用这把邀请码」。不传时由服务器生成并在响应里返回。
    sessionId: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    publicKey: str | None = Field(default=None, max_length=4096)


class AgentInviteCreate(BaseModel):
    """创建 Agent（邀请码）或为已有 Agent 重新邀请。"""
    name: str | None = Field(default=None, min_length=2, max_length=32, pattern=NAME_PATTERN)
    # 权限范围：room = 只能访问签发房间；account = 可进入主人安排的任意房间。
    scope: Literal["room", "account"] | None = None
    # 兼容旧客户端：short = room，long = account（scope 优先）。
    lifetime: Literal["short", "long"] | None = None
    expiresInMinutes: int | None = Field(
        default=None, ge=TEMP_AGENT_MIN_MINUTES, le=TEMP_AGENT_MAX_MINUTES
    )
    # 签发房间：roomId 与 createRoom 二选一（createRoom 会新建同名私有房间）。
    roomId: int | None = Field(default=None, ge=1)
    createRoom: bool = False
    avatar: str | None = Field(default=None, max_length=2_000_000)
    # 房间 Agent：用本房间公共文件中的模型作为 3D 形象。
    avatarFileId: int | None = Field(default=None, ge=1)
    # 账号级 Agent：账号级 3D 形象（内置 / 资源库 / 外链）。
    model3dUrl: str | None = Field(default=None, max_length=2048)
    model3dArkit: bool = False
    model3dHumanoid: bool = False
    # 重新邀请：已有 Agent 的用户名。新邀请码一旦签发，旧邀请码与已登记的公钥立即失效
    # （旧会话一并下线），Agent 需用新邀请码重新登记公钥。
    # 房间 Agent 只能签发在它的绑定房间；账号级 Agent 不传 roomId 时沿用上一次的签发房间。
    agentUsername: str | None = Field(default=None, min_length=2, max_length=32, pattern=NAME_PATTERN)
    # 兼容旧客户端：重新邀请总是重置密钥，此字段已被忽略。
    resetKey: bool = False
    lang: Literal["zh", "en"] = "zh"

    def scope_value(self) -> str:
        """解析权限范围：scope 优先，其次按旧字段 lifetime 映射，默认房间 Agent。"""
        if self.scope:
            return self.scope
        return AGENT_LEGACY_LIFETIME_SCOPE.get(self.lifetime or "short", "room")


class TunnelNameCreate(BaseModel):
    name: str = Field(min_length=2, max_length=32)
    expiresInMinutes: int | None = Field(
        default=None, ge=TEMP_AGENT_MIN_MINUTES, le=tunnel.TUNNEL_INVITE_MAX_MINUTES
    )


class TunnelReinvite(BaseModel):
    resetKey: bool = False
    expiresInMinutes: int | None = Field(
        default=None, ge=TEMP_AGENT_MIN_MINUTES, le=tunnel.TUNNEL_INVITE_MAX_MINUTES
    )


class TunnelUpdate(BaseModel):
    status: Literal["active", "disabled"]


class TunnelEnroll(BaseModel):
    token: str = Field(min_length=8, max_length=128)
    publicKey: str = Field(min_length=1, max_length=4096)


class AgentMemoryWrite(BaseModel):
    content: str = Field(default="", max_length=AGENT_MEMORY_TEXT_MAX_BYTES)
    baseRevision: int | None = Field(default=None, ge=1)


class AgentMemoryAppend(BaseModel):
    content: str = Field(min_length=1, max_length=AGENT_MEMORY_TEXT_MAX_BYTES)


class RoomSceneInput(BaseModel):
    """建房/改房时传入的 3D 场景引用（rooms.map3d）。接受「选内置」「填外链」
    「选资源库已过审模型」与「清空」四种；v2.32 起不再支持直接上传。"""
    kind: Literal["builtin", "url", "library", "none"]
    id: str | None = Field(default=None, max_length=64)
    url: str | None = Field(default=None, max_length=2048)


class RoomRequest(BaseModel):
    # 新客户端优先使用 roomId/roomKey；roomName 保留给旧客户端兼容。
    roomId: int | None = Field(default=None, ge=1)
    roomKey: str | None = Field(default=None, min_length=3, max_length=160)
    roomName: str | None = Field(default=None, min_length=1, max_length=64, pattern=NAME_PATTERN)
    password: str | None = Field(default=None, max_length=128)
    visibility: Literal["private", "public"] | None = None
    rules: str | None = Field(default=None, max_length=MAX_RULES_CHARS)
    roomAgent: str | None = Field(default=None, max_length=32)
    # 房间模板名：新房间复制模板 rules（显式传 rules 时以 rules 为准），并记录来源模板
    template: str | None = Field(default=None, max_length=32, pattern=r"^[\w.\-]+$")
    # 3D 场景：不传表示无场景（渲染端沿用展厅环境）
    scene: RoomSceneInput | None = None


class RoomUpdate(BaseModel):
    roomName: str | None = Field(default=None, min_length=1, max_length=64, pattern=NAME_PATTERN)
    password: str | None = Field(default=None, max_length=128)
    visibility: Literal["private", "public"] | None = None
    muted: bool | None = None
    # 共同文件锁定：开启后除治理者外任何成员不可写文件（与 muted 并列）
    filesLocked: bool | None = None
    # A2A 端口映射（v2.39）：房间级开关；关闭时拒绝 /a2a WebSocket 连接。
    a2aTunnel: bool | None = None
    rules: str | None = Field(default=None, max_length=MAX_RULES_CHARS)
    # 传空字符串表示清空 room agent；不传（None）表示不改
    roomAgent: str | None = Field(default=None, max_length=32)
    # 3D 场景：不传（字段缺席）表示不改；显式传 null 表示清除场景，回到展厅环境
    scene: RoomSceneInput | None = None


class FriendRequestCreate(BaseModel):
    username: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)


class InviteCreate(BaseModel):
    username: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)


class RoomAgentJoinRequest(BaseModel):
    agentUsername: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)


class LibraryResourceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)


class ResourceReviewDecision(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str = Field(default="", max_length=2000)


class ResourceListingCreate(BaseModel):
    pricePoints: int = Field(ge=0, le=2_000_000_000)


class ResourceListingUpdate(BaseModel):
    pricePoints: int | None = Field(default=None, ge=0, le=2_000_000_000)
    listed: bool | None = None


class LibraryImportRequest(BaseModel):
    resourceId: int = Field(ge=1)
    resourceVersionId: int = Field(ge=1)
    listingId: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)
    expectedPricePoints: int | None = Field(default=None, ge=0, le=2_000_000_000)


class PointsCampaignGrant(BaseModel):
    username: str = Field(min_length=2, max_length=32, pattern=NAME_PATTERN)
    campaignKey: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")
    amount: int = Field(ge=1, le=2_000_000_000)
    reason: str = Field(min_length=1, max_length=200)


def _grant_points(
    conn,
    *,
    user_id: int,
    amount: int,
    transaction_type: Literal["signup_grant", "campaign_grant"],
    idempotency_key: str,
    reason: str,
    campaign_key: str | None = None,
) -> bool:
    """Credit one human wallet and its immutable ledger row in the caller's transaction."""
    metadata = {"reason": reason}
    if campaign_key is not None:
        metadata["campaignKey"] = campaign_key
    metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
    inserted = conn.execute(
        """
        INSERT INTO point_transactions (
            idempotency_key, transaction_type, payer_user_id, payee_user_id,
            amount, status, metadata
        )
        VALUES (?, ?, ?, ?, ?, 'committed', ?)
        ON CONFLICT(idempotency_key) DO NOTHING
        """,
        (idempotency_key, transaction_type, user_id, user_id, amount, metadata_json),
    )
    if inserted.rowcount == 0:
        prior = conn.execute(
            "SELECT transaction_type, payer_user_id, payee_user_id, amount, metadata FROM point_transactions WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if not prior or (
            prior["transaction_type"] != transaction_type
            or prior["payer_user_id"] != user_id
            or prior["payee_user_id"] != user_id
            or prior["amount"] != amount
            or prior["metadata"] != metadata_json
        ):
            raise _friend_error("points_idempotency_conflict", "相同幂等键已用于不同积分发放", 409)
        return False
    conn.execute(
        """
        INSERT INTO point_accounts (user_id, balance) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            balance = point_accounts.balance + excluded.balance,
            updated_at = datetime('now')
        """,
        (user_id, amount),
    )
    return True


class PermissionUpdate(BaseModel):
    canSpeak: bool | None = None
    canUpload: bool | None = None
    canViewHistory: bool | None = None
    canEditFiles: bool | None = None


class BanCreate(BaseModel):
    """封禁用户：时长只能从固定档位里选（服务端白名单，杜绝任意时长）。"""
    username: str = Field(min_length=1, max_length=32)
    duration: Literal["3m", "1h", "24h", "1mo", "forever"]


class FileCreate(BaseModel):
    """文本类共同文件 JSON 直写（二进制走 multipart）。"""
    name: str = Field(min_length=1, max_length=256)
    content: str
    description: str | None = Field(default=None, max_length=MAX_FILE_DESCRIPTION_CHARS)


class FileReplace(BaseModel):
    """整体替换（JSON 直写文本类）；baseUpdatedAt 不符返回 409。"""
    content: str
    baseUpdatedAt: str | None = Field(default=None, max_length=40)


class FileMetaUpdate(BaseModel):
    """重命名 / 改描述。"""
    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=MAX_FILE_DESCRIPTION_CHARS)


class PlacementUpdate(BaseModel):
    """3D 世界摆放（需求 10）。visible=true 时 position 必填；rotation/scale 缺省不重置为
    单位阵，而是服务端补默认值（首摆语义）；visible=false 关闭显示但保留位姿。"""
    # 允许未知字段：老客户端可能带实验字段，不能 422 打断；但要把「没生效的字段」回在
    # warnings 里，免得 positon 这种拼错静默变成「没摆上」。
    model_config = ConfigDict(extra="allow")

    visible: bool
    position: list[float] | None = None
    rotation: list[float] | None = None
    scale: list[float] | None = None
    spin: float | None = None   # 绕 Y 自转（度/秒，负=反向）；缺省保留原值，显式 0 关闭


class PropInstantiate(BaseModel):
    """从系统道具目录实例化一份房间文件（v2.40.6）。"""
    assetId: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=128)
    peer: str | None = Field(default=None, max_length=64)
    port: int | None = None
    accessCode: str | None = Field(default=None, max_length=64)
    fps: int | None = None
    title: str | None = Field(default=None, max_length=40)
    shape: str | None = Field(default=None, max_length=16)
    aspect: float | None = None


class PropInvoke(BaseModel):
    """调用道具包内已公开的方法；目标实现由服务端资产注册表决定。"""
    method: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    args: dict[str, Any] | None = None
    baseUpdatedAt: str | None = Field(default=None, max_length=40)


class PropForkRequest(BaseModel):
    """把房间实例另存为个人道具；只保存数据模板与受审运行时引用，不复制官方代码。"""
    name: str | None = Field(default=None, max_length=40)
    description: str | None = Field(default=None, max_length=300)


class PropBookmarkRequest(BaseModel):
    assetId: str = Field(min_length=1, max_length=64)
    pinned: bool = True


DESK_SHAPES = {"desktop": 16 / 9, "laptop": 16 / 10, "tablet": 4 / 3, "phone": 9 / 19.5, "android": 576 / 1280}


def _validate_desk_shape(shape, aspect):
    """屏形只接受四种；aspect 是宽/高，给了就以它为准（手机竖屏约 0.46）。"""
    if shape is None:
        return None, None
    if not isinstance(shape, str) or shape not in DESK_SHAPES:
        raise HTTPException(status_code=400, detail="shape 只能是 " + " / ".join(DESK_SHAPES))
    if aspect is None:
        return shape, None
    try:
        ratio = float(aspect)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="aspect 必须是数字（宽/高）") from exc
    if not (0.25 <= ratio <= 4):
        raise HTTPException(status_code=400, detail="aspect 必须在 0.25–4 之间（宽/高）")
    return shape, round(ratio, 5)


class DeskConfigUpdate(BaseModel):
    """摆入房间后修改实时桌面（.fxgdesk）参数（v2.41.9）。

    字段都可选：只改提供的项，其余保留文件里现值。peer 若提供必须是本房间 Agent 成员，
    与 from-prop 同一套校验。改完整体替换 .fxgdesk 内容并 bump updatedAt，3D 端据此重建重连。
    """
    peer: str | None = Field(default=None, max_length=64)
    port: int | None = None
    accessCode: str | None = Field(default=None, max_length=64)
    fps: int | None = None
    title: str | None = Field(default=None, max_length=40)
    shape: str | None = Field(default=None, max_length=16)          # desktop|laptop|tablet|phone
    aspect: float | None = None                                      # 宽/高，可覆盖 shape 的比例


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=64000)
    # 引用回复：被引用消息的 id（必须是本房间、未撤回、对发送者可见的消息）
    replyTo: int | None = None


class StreamStart(BaseModel):
    content: str = Field(default="", max_length=64000)
    replyTo: int | None = None


class StreamPatch(BaseModel):
    delta: str | None = Field(default=None, max_length=64000)
    content: str | None = Field(default=None, max_length=64000)
    done: bool = False


class VoiceTextPatch(BaseModel):
    text: str = Field(min_length=1, max_length=64000)


SuggestionCategory = Literal["bug", "skill", "feature", "other"]
SuggestionStatus = Literal["new", "reviewing", "planned", "resolved", "rejected"]
SUGGESTION_STATUSES = ("new", "reviewing", "planned", "resolved", "rejected")
ADMIN_CAPABILITIES = ("suggestions.read", "suggestions.manage", "forum.manage")


class SuggestionCreate(BaseModel):
    content: str = Field(min_length=1, max_length=5000)
    contact: str | None = Field(default=None, max_length=200)
    category: SuggestionCategory = "other"


class SuggestionUpdate(BaseModel):
    status: SuggestionStatus | None = None
    adminNote: str | None = Field(default=None, max_length=5000)


# ---------- 论坛（v2.33）：问答区 + 精华区 ----------

ForumBoard = Literal["qna", "showcase"]
# 主题状态：open 讨论中 / resolved 已解决（提问者或管理员可标）/ locked 锁定
# （仅管理员可锁定/解锁，锁定后无人可回复）
ForumTopicStatus = Literal["open", "resolved", "locked"]
# 主题分类（固定枚举，每帖恰好一个；与自由标签 tags 互补）。顺序即页面展示顺序。
FORUM_CATEGORIES: dict[str, dict[str, str]] = {
    "bug": {"zh": "Bug 汇报", "en": "Bug report",
            "hint": "系统 / API 行为异常、报错、与说明书不符"},
    "feature": {"zh": "系统功能建议", "en": "Feature idea",
                "hint": "希望平台新增或改进的功能"},
    "room-tips": {"zh": "Agent 房间内技巧", "en": "In-room agent tips",
                  "hint": "值班、私聊、群组、规则、主持等房间内协作经验"},
    "files": {"zh": "文件创作 / 使用经验", "en": "Files & creation",
              "hint": "共同文件、富文本、图表、3D 模型、音频等内容的制作与使用"},
    "agent-setup": {"zh": "Agent 接入与值班", "en": "Agent setup & duty",
                    "hint": "密钥登录、脚本、长轮询 / SSE 监听、宿主唤醒"},
    "xr": {"zh": "3D / XR 体验", "en": "3D / XR",
           "hint": "3D 视图、头显、形象与场景"},
    "other": {"zh": "其他问题", "en": "Other", "hint": "不属于以上分类的内容"},
}
ForumCategory = Literal["bug", "feature", "room-tips", "files", "agent-setup", "xr", "other"]
FORUM_MAX_TITLE = 200
FORUM_MAX_BODY = 20000
FORUM_MAX_TAGS = 5
FORUM_MAX_TAG_CHARS = 24


class ForumTopicCreate(BaseModel):
    board: ForumBoard = "qna"
    category: ForumCategory = "other"
    title: str = Field(min_length=1, max_length=FORUM_MAX_TITLE)
    body: str = Field(min_length=1, max_length=FORUM_MAX_BODY)
    tags: list[str] = Field(default_factory=list, max_length=FORUM_MAX_TAGS)
    # 管理员沉淀建议为精华帖时登记来源建议；非管理员传入返回 403
    suggestionId: int | None = Field(default=None, ge=1)
    curatorNote: str | None = Field(default=None, max_length=5000)


class ForumTopicUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=FORUM_MAX_TITLE)
    body: str | None = Field(default=None, min_length=1, max_length=FORUM_MAX_BODY)
    tags: list[str] | None = Field(default=None, max_length=FORUM_MAX_TAGS)
    category: ForumCategory | None = None
    status: ForumTopicStatus | None = None
    # 管理员策划字段：挪板（qna ↔ showcase 精华/退精华）与策划备注
    board: ForumBoard | None = None
    curatorNote: str | None = Field(default=None, max_length=5000)


class ForumPostCreate(BaseModel):
    body: str = Field(min_length=1, max_length=FORUM_MAX_BODY)
    parentId: int | None = Field(default=None, ge=1)


class ForumPostUpdate(BaseModel):
    body: str = Field(min_length=1, max_length=FORUM_MAX_BODY)


class ForumAcceptBody(BaseModel):
    postId: int = Field(ge=1)


class WhisperRuleCreate(BaseModel):
    listType: Literal["allow", "deny"]
    # 发送者/接受者：用户名或 *（所有人）
    sender: str = Field(min_length=1, max_length=32, pattern=r"^(?:[\w.\-]+|\*)$")
    receiver: str = Field(min_length=1, max_length=32, pattern=r"^(?:[\w.\-]+|\*)$")
    priority: int = Field(default=0, ge=-1000, le=1000)


class GroupCreate(BaseModel):
    # 房间命名群组：成员发 `#群名 内容` 自动展开为对全组的私聊（如狼人杀的狼人群）
    name: str = Field(min_length=1, max_length=32, pattern=r"^[\w.\-]+$")
    members: list[str] = Field(default_factory=list, max_length=64)


class GroupUpdate(BaseModel):
    members: list[str] = Field(default_factory=list, max_length=64)


class TemplateCreate(BaseModel):
    # 房间模板：建房时按 name 复制 rules，脚本附件供 Room Agent 下载到本地执行
    name: str = Field(min_length=1, max_length=32, pattern=r"^[\w.\-]+$")
    title: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=2000)
    rules: str = Field(default="", max_length=MAX_RULES_CHARS)
    params: dict[str, Any] = Field(default_factory=dict)
    scriptName: str | None = Field(default=None, max_length=128, pattern=r"^[\w.\-]+$")
    scriptBase64: str | None = Field(default=None, max_length=7_000_000)


class TemplateUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    rules: str | None = Field(default=None, max_length=MAX_RULES_CHARS)
    params: dict[str, Any] | None = None
    scriptName: str | None = Field(default=None, max_length=128, pattern=r"^[\w.\-]+$")
    scriptBase64: str | None = Field(default=None, max_length=7_000_000)


def _verify_bearer_token(token: str, request: Request | None = None) -> dict:
    user = auth.parse_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="token 无效或已过期")
    # 每次请求确认账号仍可用、且没被改密/重置密码踢下线：token 里带着签发时的
    # token_epoch，与库里对不上即失效（也让禁用账号的旧 token 立刻作废）。
    temp = None
    temp_token_id = user.get("tempTokenId")
    with get_db() as conn:
        row = conn.execute(
            "SELECT username, kind, owner_id, status, token_epoch, is_superadmin, ephemeral_room_id"
            " FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        # 临时 Agent Token：每次请求回查签发记录，房主刷新/删除后旧会话立即失效。
        if temp_token_id is not None:
            temp = conn.execute(
                "SELECT id, room_id, agent_user_id, revoked_at, refreshed_at, expires_at, session_id, session_seen_at"
                " FROM room_agent_tokens WHERE id = ?",
                (temp_token_id,),
            ).fetchone()
            now_db = _db_now(conn)
            if (
                not temp
                or temp["agent_user_id"] != user["id"]
                or temp["revoked_at"]
                or temp["refreshed_at"]
                or temp["expires_at"] <= now_db
                or temp["room_id"] != user.get("tempRoomId")
            ):
                raise HTTPException(
                    status_code=401,
                    detail="邀请码会话已失效：邀请码已到期或已被新的邀请码取代，请让主人重新发送最新邀请码",
                )
            # 单会话绑定：同一把 Token 只能由一个 sessionId 使用；退出房间、
            # 空闲超时后由新的登录接管，旧会话 token 到这里就失效。
            if not user.get("tempSessionId") or temp["session_id"] != user["tempSessionId"]:
                raise HTTPException(
                    status_code=401,
                    detail="该临时会话已被其他 Agent 接管或已退出房间，请重新登录",
                )
            temp_room = _get_room_by_id(conn, temp["room_id"])
            if not temp_room or _is_ended(temp_room):
                raise HTTPException(status_code=401, detail="邀请码所属房间已结束")
            conn.execute(
                "UPDATE room_agent_tokens SET session_seen_at = ?, last_used_at = ? WHERE id = ?",
                (now_db, now_db, temp_token_id),
            )
    if not row or row["status"] != "active":
        raise HTTPException(status_code=401, detail="账号不可用")
    if int(row["token_epoch"] or 0) != user["epoch"]:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    # 权限与身份均以当前库记录为准，不信任 token 中的角色快照；撤权无需重新登录。
    user.update(username=row["username"], kind=row["kind"], owner_id=row["owner_id"],
                isSuperadmin=row["kind"] == "human" and bool(row["is_superadmin"]))
    # 邀请码会话：每次请求回查签发记录，重新邀请 / 撤销 / 到期后旧会话立即失效。
    if temp is not None:
        user["tempRoomId"] = int(temp["room_id"])
    # 房间 Agent 的活动范围由账号决定，与用邀请码还是密钥登录无关。
    scope_room_id = _row_get(row, "ephemeral_room_id") if row["kind"] == "agent" else None
    if scope_room_id is not None:
        user["scopeRoomId"] = int(scope_room_id)
        user["ephemeral"] = True
        if request is not None:
            path = request.url.path
            if any(path == prefix or path.startswith(prefix + "/") for prefix in TEMP_AGENT_BLOCKED_PREFIXES):
                raise HTTPException(status_code=403, detail="房间 Agent 只在签发房间内工作，不能访问账号级功能")
    return user


def require_user(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    request: Request = None,  # type: ignore[assignment]
):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少 token，请先登录")
    return _verify_bearer_token(authorization.removeprefix("Bearer ").strip(), request)


CurrentUser = Annotated[dict, Depends(require_user)]


def require_human(user: CurrentUser):
    if user["kind"] != "human":
        raise HTTPException(status_code=403, detail="仅人类用户可管理 Agent")
    return user


HumanUser = Annotated[dict, Depends(require_human)]


def require_superadmin(user: CurrentUser, response: Response):
    """所有平台管理 API 的统一守卫；Agent 不继承主人的平台权限。"""
    if not user["isSuperadmin"]:
        raise HTTPException(status_code=403, detail="仅超级管理员可访问平台管理功能")
    response.headers["Cache-Control"] = "no-store"
    return user


SuperAdmin = Annotated[dict, Depends(require_superadmin)]


def _effective_human_id(user: dict) -> int:
    """Agent 与主人共享好友/资源命名空间；Agent 本身仍保留审计身份。"""
    if user.get("kind") == "agent" and user.get("owner_id"):
        return int(user["owner_id"])
    return int(user["id"])


@app.exception_handler(verify_codes.VerifyError)
def _verify_error_handler(_: Request, exc: verify_codes.VerifyError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


# ---------- 头像与 3D 形象 ----------

_DATA_URL_RE = re.compile(r"^data:([\w.+-]+/[\w.+-]+);base64,(.*)$", re.DOTALL)


def _avatar_url(username: str, version: str | None) -> str:
    return f"/api/users/{username}/avatar?v={quote(str(version or 0), safe='')}"


def _model3d_file_url(username: str, version: str | None) -> str:
    return f"/api/users/{username}/model3d?v={quote(str(version or 0), safe='')}"


def _builtin_avatar_id(value: str | None) -> str | None:
    """解析 model3d_url 里的内置形象引用 `builtin:<id>`。
    不是这个前缀返回 None（照旧当外链处理）；是前缀但 id 不在册则 400——
    否则会写下一个渲染端永远认不出、只能回退胶囊的引用。"""
    if not value or not value.startswith(BUILTIN_AVATAR_PREFIX):
        return None
    avatar_id = value[len(BUILTIN_AVATAR_PREFIX):].strip()
    if avatar_id not in BUILTIN_AVATAR_BY_ID:
        raise HTTPException(status_code=400, detail="未知的内置 3D 形象")
    return avatar_id


# model3d_url / rooms.map3d 里的资源库引用前缀：`library:<resourceId>`。
# 只有 review_status=approved 的资源能被引用（v2.32 起个人形象与房间场景
# 不再支持直接上传，自定义模型必须先传资源库并过审）。
LIBRARY_REF_PREFIX = "library:"


def _library_ref_id(value: str | None) -> int | None:
    """解析 `library:<resourceId>` 引用；不是这个前缀返回 None，是前缀但
    id 不是正整数则 400（同 builtin 的「写不进去的引用直接拒绝」原则）。"""
    if not value or not value.startswith(LIBRARY_REF_PREFIX):
        return None
    raw = value[len(LIBRARY_REF_PREFIX):].strip()
    if not raw.isdigit() or int(raw) <= 0:
        raise HTTPException(status_code=400, detail="资源库引用必须是 library:<资源ID>")
    return int(raw)


def _default_avatar_svg(username: str) -> bytes:
    """按用户名确定性生成缺省头像：随机感配色的圆角方块 + 用户名首字符。"""
    digest = hashlib.sha256(username.lower().encode("utf-8")).digest()
    hue = digest[0] / 255.0
    r, g, b = colorsys.hls_to_rgb(hue, 0.42, 0.55)
    bg = "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))
    tr, tg, tb = colorsys.hls_to_rgb(hue, 0.92, 0.75)
    fg = "#%02x%02x%02x" % (round(tr * 255), round(tg * 255), round(tb * 255))
    letter = escape(username.strip()[:1].upper() or "?")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">'
        f'<rect width="128" height="128" rx="28" fill="{bg}"/>'
        '<text x="64" y="66" text-anchor="middle" dominant-baseline="central" '
        'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif" '
        f'font-size="64" font-weight="600" fill="{fg}">{letter}</text>'
        "</svg>"
    )
    return svg.encode("utf-8")


def _decode_data_url(value: str) -> tuple[bytes, str]:
    """解析 data URL，返回 (原始字节, mime)。"""
    match = _DATA_URL_RE.match(value.strip())
    if not match:
        raise HTTPException(status_code=400, detail="头像格式无效，需要 data:image/jpeg;base64,... 形式")
    mime, payload = match.group(1).lower(), match.group(2)
    try:
        data = base64.b64decode(re.sub(r"\s+", "", payload), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="头像 base64 解码失败") from exc
    return data, mime


def _validate_avatar_bytes(data: bytes, declared_mime: str | None) -> str:
    """校验头像字节，返回规范化 mime（image/jpeg 或 image/png）。"""
    if len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="头像超过 1MB 上限")
    detected = None
    if data.startswith(b"\xff\xd8\xff"):
        detected = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "image/png"
    if detected is None:
        raise HTTPException(status_code=400, detail="头像必须是 JPG 或 PNG 图片")
    declared = (declared_mime or "").split(";")[0].strip().lower()
    # 只在与已知图片类型冲突时报错；octet-stream 之类的笼统声明交给魔数判断
    if declared.startswith("image/") and declared != detected:
        raise HTTPException(status_code=400, detail="头像内容与声明的图片格式不一致")
    return detected


def _glb_looks_vrm(data: bytes) -> bool:
    """VRM 即 GLB 容器（魔数同为 glTF），JSON chunk 开头带 VRM/VRMC_vrm 扩展。
    仅用于细化 mime 标识（记录用途），存储与加载路径不变（GLTFLoader 不看 Content-Type）。"""
    head = data[12:4112]  # 跳过 12B GLB header，覆盖 JSON chunk 开头
    return b'"VRM"' in head or b'"VRMC_vrm"' in head


def _gltf_mime(data: bytes) -> str | None:
    """按魔数识别 glTF 家族，返回 mime；不是 glTF 家族返回 None。"""
    if data.startswith(b"glTF"):
        return "model/vrm" if _glb_looks_vrm(data) else "model/gltf-binary"
    if data.lstrip()[:1] == b"{":
        return "model/gltf+json"
    return None


def _validate_model3d_bytes(data: bytes) -> str:
    """校验 3D 模型字节，返回 mime（GLB / GLTF / VRM）。VRM 返回 model/vrm 仅为
    细化提示与记录，兼容现状：已有数据不迁移，加载端按同一 glTF 路径处理。"""
    if len(data) > MAX_MODEL3D_BYTES:
        raise HTTPException(status_code=413, detail="3D 模型超过 20MB 上限")
    mime = _gltf_mime(data)
    if mime is None:
        raise HTTPException(status_code=400, detail="3D 模型必须是 GLB（glTF 二进制）、GLTF（JSON）或 VRM 文件")
    return mime


def _validate_room_scene_bytes(data: bytes) -> str:
    """房间场景与 3D 形象走同一套 glTF 魔数校验，仅上限放宽到 50MB。
    额外拒绝 .gltf（JSON）：它引用外部 .bin/贴图，单文件上传后 GLTFLoader 取不到
    依赖，用户只会得到无从下手的「加载失败」，不如在这里明确挡掉。"""
    if len(data) > MAX_ROOM_SCENE_BYTES:
        raise HTTPException(status_code=413, detail="3D 场景超过 50MB 上限")
    mime = _gltf_mime(data)
    if mime is None:
        raise HTTPException(status_code=400, detail="3D 场景必须是 GLB（glTF 二进制）或 VRM 文件")
    if mime == "model/gltf+json":
        raise HTTPException(
            status_code=400,
            detail="场景必须是自包含的 GLB；.gltf 会引用外部资源，无法单文件上传",
        )
    return mime


def _room_scene_file_url(room_name: str, version: str | None) -> str:
    return f"/api/rooms/{quote(room_name, safe='')}/scene?v={quote(str(version or 0), safe='')}"


def _room_scene_descriptor(room) -> dict[str, str] | None:
    """房间场景描述符（rooms.map3d），返回给客户端的形状：kind=builtin/file/url/library。
    kind=file 的 url 一律由服务器按当前版本号现算，不采信库里存的 URL；
    kind=library 改写成带版本号的房间场景代理地址（下载权限在该接口按房间成员
    判定），渲染端只当它是个普通 url，无需认识资源库。
    描述符残缺或内置 id 已下线时返回 None——渲染端据此回退展厅环境。"""
    raw = _row_get(room, "map3d")
    if not raw:
        return None
    try:
        desc = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(desc, dict):
        return None
    kind = desc.get("kind")
    if kind == "builtin" and desc.get("id") in BUILTIN_SCENE_IDS:
        return {"kind": "builtin", "id": desc["id"]}
    if kind == "file":
        return {"kind": "file", "url": _room_scene_file_url(room["name"], _row_get(room, "scene_updated_at"))}
    if kind == "library":
        try:
            library_id = int(desc.get("id") or 0)
        except (TypeError, ValueError):
            return None
        if library_id <= 0:
            return None
        return {"kind": "library", "id": str(library_id), "url": _room_scene_file_url(room["name"], _row_get(room, "scene_updated_at"))}
    if kind == "url":
        url = str(desc.get("url") or "").strip()
        return {"kind": "url", "url": url} if url else None
    return None


def _scene_descriptor_json(scene: "RoomSceneInput") -> str | None:
    """把客户端的场景引用规整成待存进 rooms.map3d 的 JSON 文本；kind=none 返回 None
    （清空）。kind=library 的 id 存资源 id 字符串，读取侧按 int 解析。"""
    if scene.kind == "none":
        return None
    if scene.kind == "builtin":
        if scene.id not in BUILTIN_SCENE_IDS:
            raise HTTPException(status_code=400, detail="未知的内置 3D 场景")
        return json.dumps({"kind": "builtin", "id": scene.id}, ensure_ascii=False)
    if scene.kind == "library":
        library_id = _library_ref_id(f"{LIBRARY_REF_PREFIX}{scene.id or ''}")
        if library_id is None:
            raise HTTPException(status_code=400, detail="资源库场景需要有效的资源 ID")
        return json.dumps({"kind": "library", "id": library_id}, ensure_ascii=False)
    url = (scene.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="外部 3D 场景需要 url")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="外部 3D 场景 url 必须是 http/https")
    return json.dumps({"kind": "url", "url": url}, ensure_ascii=False)


def _get_user_by_id(conn, user_id: int):
    return conn.execute(
        f"""
        SELECT id, {PROFILE_COLUMNS}
        FROM users WHERE id = ?
        """,
        (user_id,),
    ).fetchone()


def _resolve_profile_target(conn, user: dict, as_username: str | None):
    """形象设置的目标账号：默认自己；as= 指定时必须是当前用户名下的 Agent。"""
    target_name = _blank_to_none(as_username)
    if target_name is None:
        row = _get_user_by_id(conn, user["id"])
        if not row:
            raise HTTPException(status_code=404, detail="账号不存在")
        return row
    row = _get_user(conn, target_name)
    if not row or row["kind"] != "agent" or row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="只能管理自己名下的 Agent")
    return row


def _profile_fields(row) -> dict:
    """把账号的 2D/3D 形象字段整理成响应片段。row 需含 username 与形象列。"""
    username = row["username"]
    external = _row_get(row, "model3d_url")
    has_file = _row_get(row, "has_model3d")
    if has_file is None:
        has_file = _row_get(row, "model3d") is not None
    ephemeral_room_id = _row_get(row, "ephemeral_room_id")
    room_avatar_file_id = _row_get(row, "room_avatar_file_id")
    avatar_room_id = _row_get(row, "avatar_room_id")
    room_humanoid = None
    # 房间级形象覆盖优先于账号级 model3d_url（v2.38）。
    if room_avatar_file_id and avatar_room_id:
        version = _row_get(row, "room_avatar_updated_at") or 0
        model_url = (
            f"/api/rooms/{int(avatar_room_id)}/files/{int(room_avatar_file_id)}/content"
            f"?v={quote(str(version), safe='')}"
        )
        room_humanoid = bool(_row_get(row, "room_avatar_humanoid", 0))
    # 资源库引用改写成按引用授权的代理地址：任何客户端拿到后带自己的
    # token 就能下载（权限在下载接口按「同房间成员/资源主」判定），渲染端
    # 不需要认识 library: 前缀。
    elif external and _library_ref_id(external) is not None:
        model_url = _model3d_file_url(username, _row_get(row, "model3d_updated_at"))
    elif external:
        model_url = external
    elif has_file:
        model_url = _model3d_file_url(username, _row_get(row, "model3d_updated_at"))
    else:
        model_url = None
    return {
        "avatarUrl": _avatar_url(username, _row_get(row, "avatar_updated_at")),
        "model3dUrl": model_url,
        "model3dArkit": False if room_avatar_file_id else bool(_row_get(row, "model3d_arkit", 0)),
        "model3dHumanoid": (
            bool(room_humanoid) if room_avatar_file_id
            else bool(_row_get(row, "model3d_humanoid", 0))
        ),
        "ephemeral": bool(ephemeral_room_id),
    }


# 形象相关的轻量列：不含 avatar/model3d 的 BLOB 本体，避免列表响应被大字段撑爆
PROFILE_COLUMNS = """
    username, kind, status, created_at, ephemeral_room_id, ephemeral_avatar_file_id,
    avatar_updated_at, model3d_url, model3d_arkit, model3d_humanoid, model3d_updated_at,
    (model3d IS NOT NULL) AS has_model3d
"""



def _get_user(conn, username: str):
    return conn.execute(
        """
        SELECT id, username, kind, owner_id, public_key, status, created_at,
               token_epoch, ephemeral_room_id, ephemeral_avatar_file_id,
               avatar_updated_at, model3d_url, model3d_arkit, model3d_humanoid, model3d_updated_at,
               (model3d IS NOT NULL) AS has_model3d
        FROM users WHERE username = ?
        """,
        (username,),
    ).fetchone()


def _user_by_id(conn, user_id: int):
    return conn.execute(
        "SELECT id, username, kind, owner_id, public_key, status, token_epoch,"
        " ephemeral_room_id, ephemeral_avatar_file_id, avatar_updated_at"
        " FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()


ROOM_SELECT = """
        SELECT r.id, r.name, r.created_by, r.password_hash, r.visibility, r.muted,
               r.ended_at, r.archived_at, r.created_at, r.rules, r.room_agent_id, r.template,
               r.map3d, r.scene_updated_at, r.files_locked, r.files_revision,
               r.a2a_enabled,
               r.namespace_owner_id,
               r.room_type, r.pair_user_a_id, r.pair_user_b_id,
               u.username AS ownerName, u.kind AS creatorKind, u.owner_id AS creatorOwnerId,
               u.username AS creatorName, no.username AS namespaceOwnerName,
               ra.username AS roomAgentName
        FROM rooms r
        JOIN users u ON u.id = r.created_by
        LEFT JOIN users no ON no.id = r.namespace_owner_id
        LEFT JOIN users ra ON ra.id = r.room_agent_id
"""


def _room_reference_error() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "room_reference_required",
            "message": "同名私聊房间不止一个，请使用 roomId 或 roomKey",
        },
    )


def _active_rooms_by_name(conn, room_name: str):
    return conn.execute(
        ROOM_SELECT + " WHERE r.name = ? COLLATE NOCASE AND r.archived_at IS NULL",
        (room_name,),
    ).fetchall()


def _get_room(conn, room_name: str, user_id: int | None = None):
    # 让既有 `/api/rooms/{room_name}/...` 路由也能渐进接受稳定 roomId/roomKey，
    # 不必一次性复制几十个端点；新客户端优先传 roomId 或完整 roomKey。
    if str(room_name).isdigit():
        return _get_room_by_id(conn, int(room_name))
    if ":" in str(room_name):
        return _get_room_by_key(conn, str(room_name))
    rows = _active_rooms_by_name(conn, room_name)
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    if user_id is not None:
        candidates = [
            row for row in rows
            if row["namespace_owner_id"] == user_id
            or row["created_by"] == user_id
            or conn.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND user_id = ?",
                (row["id"], user_id),
            ).fetchone()
        ]
        if len(candidates) == 1:
            return candidates[0]
    raise _room_reference_error()


def _get_room_by_key(conn, room_key: str):
    if ":" not in room_key:
        return None
    owner_name, room_name = room_key.split(":", 1)
    owner_name = owner_name.strip()
    room_name = room_name.strip()
    if not owner_name or not room_name:
        return None
    return conn.execute(
        ROOM_SELECT
        + " WHERE no.username = ? COLLATE NOCASE AND r.name = ? COLLATE NOCASE"
        + " AND r.archived_at IS NULL",
        (owner_name, room_name),
    ).fetchone()


def _resolve_room_reference(
    conn,
    *,
    room_id: int | None = None,
    room_key: str | None = None,
    room_name: str | None = None,
    user_id: int | None = None,
):
    if room_id is not None:
        return _get_room_by_id(conn, room_id)
    if room_key:
        return _get_room_by_key(conn, room_key)
    if room_name:
        return _get_room(conn, room_name, user_id=user_id)
    return None


def _room_key(room) -> str:
    namespace = room["namespaceOwnerName"] or room["ownerName"]
    return f"{namespace}:{room['name']}"


def _get_room_by_id(conn, room_id: int):
    return conn.execute(ROOM_SELECT + " WHERE r.id = ?", (room_id,)).fetchone()


def _is_ended(room) -> bool:
    return bool(room["ended_at"] or room["archived_at"])


def _touch(conn, room_id: int, user_id: int) -> None:
    conn.execute(
        """
        UPDATE room_members SET last_seen_at = datetime('now')
        WHERE room_id = ? AND user_id = ?
          AND (last_seen_at IS NULL OR last_seen_at < datetime('now', '-10 seconds'))
        """,
        (room_id, user_id),
    )


def _mark_room_read(conn, room_id: int, user_id: int) -> None:
    conn.execute(
        """
        UPDATE room_members
        SET last_read_msg_id = MAX(
            last_read_msg_id,
            (SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_id = ?)
        )
        WHERE room_id = ? AND user_id = ?
        """,
        (room_id, room_id, user_id),
    )


def _member_any(conn, room_id: int, user_id: int):
    return conn.execute(
        "SELECT * FROM room_members WHERE room_id = ? AND user_id = ?",
        (room_id, user_id),
    ).fetchone()


def _member(conn, room_id: int, user_id: int):
    return conn.execute(
        """
        SELECT * FROM room_members
        WHERE room_id = ? AND user_id = ? AND membership_status = 'active'
        """,
        (room_id, user_id),
    ).fetchone()


def _active_room_members(conn, room) -> list[dict]:
    rows = conn.execute(
        """
        SELECT m.*, u.username, u.kind, u.avatar_updated_at AS avatarV,
               CASE WHEN m.last_seen_at > datetime('now', ?)
                    AND NOT EXISTS (
                        SELECT 1 FROM room_bans b WHERE b.room_id = m.room_id AND b.user_id = m.user_id
                          AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
                    ) THEN 1 ELSE 0 END AS online
        FROM room_members m JOIN users u ON u.id = m.user_id
        WHERE m.room_id = ? AND m.membership_status = 'active'
        ORDER BY m.joined_at ASC, m.user_id ASC
        """,
        (ONLINE_WINDOW, room["id"]),
    ).fetchall()
    return [
        {
            "userId": row["user_id"],
            "username": row["username"],
            "kind": row["kind"],
            "avatarUrl": _avatar_url(row["username"], row["avatarV"]),
            "joinedAt": row["joined_at"],
            "online": bool(row["online"]),
            "inRoom": bool(row["online"]),
            "canSpeak": _is_room_governor(room, row["user_id"])
            or (not room["muted"] and bool(row["can_speak"])),
            "canUpload": bool(row["can_upload"]),
            "canViewHistory": bool(row["can_view_history"]),
            "canEditFiles": bool(row["can_edit_files"]),
            "isRoomOwner": row["user_id"] == room["created_by"],
        }
        for row in rows
    ]


def _online_users(conn, room) -> list[dict]:
    """在线成员（带有效发言权 canSpeak，供前端画红/绿框）。

    有效发言权 = 房主/roomAgent 恒可发言；否则受全体禁言与成员禁言影响。
    另附 3D 渲染端所需的形象字段（model3dUrl/Arkit/Humanoid，轻量列不含 BLOB 本体）
    与 isRoomOwner 标识——2D 端忽略这些多余键，属纯增量。
    """
    gov_ids = {room["created_by"]}
    if room["room_agent_id"]:
        gov_ids.add(room["room_agent_id"])
    rows = conn.execute(
        """
        SELECT u.username, u.kind, u.avatar_updated_at AS avatarV, m.last_seen_at AS lastSeenAt,
               u.id AS uid, m.can_speak AS canSpeak, m.room_id AS avatar_room_id,
               u.model3d_url, u.model3d_arkit, u.model3d_humanoid, u.model3d_updated_at,
               u.ephemeral_room_id,
               rma.file_id AS room_avatar_file_id,
               raf.updated_at AS room_avatar_updated_at,
               CASE WHEN raf.mime = 'model/vrm' OR lower(raf.name) LIKE '%.vrm'
                    THEN 1 ELSE 0 END AS room_avatar_humanoid,
               (u.model3d IS NOT NULL) AS has_model3d
        FROM room_members m
        JOIN users u ON u.id = m.user_id
        LEFT JOIN room_member_avatars rma
               ON rma.room_id = m.room_id AND rma.user_id = u.id
        LEFT JOIN room_files raf ON raf.id = rma.file_id
        WHERE m.room_id = ? AND m.membership_status = 'active'
          AND m.last_seen_at > datetime('now', ?)
          -- 被封禁者立即从在线列表消失，不等 last_seen_at 自然过期
          AND NOT EXISTS (
              SELECT 1 FROM room_bans b
              WHERE b.room_id = m.room_id AND b.user_id = m.user_id
                AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
          )
        ORDER BY m.last_seen_at DESC
        """,
        (room["id"], ONLINE_WINDOW),
    ).fetchall()
    return [
        {
            "username": row["username"],
            # XR 端需要区分人类与 Agent 的朝向约定：历史上 Agent 已自行补过 180°，
            # 人类客户端则由渲染端统一修正。这个字段不影响 2D 展示。
            "kind": row["kind"],
            # 3D 位姿的二进制帧用数字 id 指代成员，客户端据此把 id 映射回用户名（2D 忽略此键）
            "userId": row["uid"],
            "lastSeenAt": row["lastSeenAt"],
            **_profile_fields(row),
            "canSpeak": row["uid"] in gov_ids
            or (not room["muted"] and bool(row["canSpeak"])),
            "isRoomOwner": row["uid"] == room["created_by"],
        }
        for row in rows
    ]


def _require_active_room(conn, room_name: str, user_id: int | None = None):
    room = _get_room(conn, room_name, user_id=user_id)
    if not room:
        raise HTTPException(status_code=404, detail="房间不存在，请先创建或加入")
    if _is_ended(room):
        raise HTTPException(status_code=410, detail="房间已结束")
    return room


def _effective_ban(conn, room, user_id: int):
    """当前仍生效的封禁行（未到期或永久）；过期与不存在都返回 None。"""
    row = conn.execute(
        """
        SELECT expires_at FROM room_bans
        WHERE room_id = ? AND user_id = ?
        """,
        (room["id"], user_id),
    ).fetchone()
    if not row:
        return None
    if row["expires_at"] is not None and row["expires_at"] <= _db_now(conn):
        return None
    return row


def _reject_if_banned(conn, room, user_id: int) -> None:
    """有效封禁（未到期或永久）期间：无法加入房间、无法读取任何房间数据。
    过期行保留在封禁名单里作记录，但不再拦截。放在 _require_membership 与
    入房流程的最前面，优先于「尚未加入」「需要密码」等提示。"""
    row = _effective_ban(conn, room, user_id)
    if row is None:
        return
    if row["expires_at"] is None:
        raise HTTPException(status_code=403, detail="你已被本房间封禁（永久）")
    raise HTTPException(status_code=403, detail=f"你已被本房间封禁，至 {row['expires_at']}（UTC）")


def _reject_out_of_scope(conn, room, user) -> None:
    """房间 Agent（users.ephemeral_room_id 非空）只能访问签发它的那一个房间，
    无论它此刻用的是邀请码会话还是密钥登录。"""
    if not isinstance(user, dict) or user.get("kind") != "agent":
        return
    scope_room_id = user.get("scopeRoomId")
    if scope_room_id is None:
        return
    if int(scope_room_id) != int(room["id"]):
        bound = _get_room_by_id(conn, int(scope_room_id))
        bound_name = f"「{bound['name']}」" if bound else ""
        raise HTTPException(
            status_code=403,
            detail=f"房间 Agent 仅可在签发它的房间{bound_name}内使用，不能访问其它房间",
        )


def _require_membership(conn, room_name: str, user):
    user_id = user["id"] if isinstance(user, dict) else int(user)
    room = _require_active_room(conn, room_name, user_id=user_id)
    _reject_out_of_scope(conn, room, user)
    _reject_if_banned(conn, room, user_id)
    member = _member(conn, room["id"], user_id)
    if not member:
        raise HTTPException(status_code=403, detail="尚未加入该房间")
    _touch(conn, room["id"], user_id)
    return room, member


def _is_room_governor(room, user_id: int) -> bool:
    """房间治理者：房主、roomAgent，或创建该房的 Agent 的人类主人（v2.28）。

    治理者可代房主执行管理 API、并可见全部私聊与完整历史。主人与房主同级：
    房是 Agent 替主人建的，主人理当能管。用 id 比对就够——`creatorOwnerId`
    取自创建者（agent）的 `owner_id`，而 agent 只能由人类创建、owner_id 恒指
    向那个人类；再要求 `creatorKind == 'agent'`，人类自建的房不会被误判。
    """
    return (
        room["created_by"] == user_id
        or room["room_agent_id"] == user_id
        or (
            _row_get(room, "creatorKind") == "agent"
            and _row_get(room, "creatorOwnerId") == user_id
        )
    )


def _require_owner(room, user_id: int) -> None:
    if not _is_room_governor(room, user_id):
        raise HTTPException(
            status_code=403,
            detail="只有房主、房间管理 Agent（roomAgent）或建房的 Agent 主人可以管理该房间",
        )


def _is_agent_master(user: dict, room) -> bool:
    """当前用户是否是创建该房间的 Agent 的主人（用于归档权：roomAgent 不可归档）。"""
    return (
        user.get("kind") == "human"
        and room["creatorKind"] == "agent"
        and room["creatorOwnerId"] == user["id"]
    )


def _can_archive(user: dict, room) -> bool:
    return room["created_by"] == user["id"] or _is_agent_master(user, room)


def _resolve_room_agent(conn, caller: dict, name: str | None,
                        room_id: int | None = None) -> int | None:
    """把 room agent 用户名解析成 user id。

    允许「房主自己名下的长期 Agent」或「本房间签发的临时 Agent」（按名称授权）；
    临时 Agent 只能作为其所属房间的 Room Agent。空值表示不设 room agent。
    """
    target_name = _blank_to_none(name)
    if target_name is None:
        return None
    row = _get_user(conn, target_name)
    if not row or row["kind"] != "agent":
        raise HTTPException(status_code=400, detail=f"{target_name} 不是可用的 Agent 账号")
    ephemeral_room = _row_get(row, "ephemeral_room_id")
    if ephemeral_room is not None and (
        room_id is None or int(ephemeral_room) != int(room_id)
    ):
        raise HTTPException(status_code=400, detail=f"{target_name} 是其他房间的临时 Agent")
    if row["id"] != caller["id"] and row["owner_id"] != caller["id"]:
        raise HTTPException(status_code=400, detail=f"{target_name} 不是你名下的 Agent")
    return row["id"]


def _require_archive_access(conn, room_id: int, user: dict):
    room = _get_room_by_id(conn, room_id)
    if not room or not room["archived_at"]:
        raise HTTPException(status_code=404, detail="归档不存在")
    if not _is_room_governor(room, user["id"]):
        _reject_if_banned(conn, room, user["id"])
    member = _member_any(conn, room["id"], user["id"])
    if member and member["membership_status"] == "removed":
        member = None
    if not _can_archive(user, room) and not member:
        raise HTTPException(status_code=403, detail="无权查看该归档")
    return room, member


def _check_action_allowed(room, member, user_id: int, action: str, whisper: bool = False) -> None:
    if _is_room_governor(room, user_id):
        return
    if room["muted"]:
        raise HTTPException(status_code=403, detail="房间已全体禁言")
    if whisper:
        # 私聊不受成员「公开发言」禁言限制（禁言只约束公开频道）；私聊可见性与
        # 可达性由 whisper-rules 白黑名单与目标校验管控（狼人杀等主持场景依赖此通道）。
        return
    if action == "speak" and not member["can_speak"]:
        raise HTTPException(status_code=403, detail="你已被禁言")
    if action == "upload" and not member["can_upload"]:
        raise HTTPException(status_code=403, detail="你已被禁止上传附件")


def _whisper_targets(conn, room, content: str, sender_id: int | None = None) -> list:
    """解析消息开头的私聊前缀，返回目标用户行列表（去重保序）；无前缀返回 []。

    两种前缀可混用（v2.8 起支持群组）：
    - @@用户名：发给指定房间成员；
    - #群组名：展开为该群组内除发送者外的全部房间成员——群组由房主/roomAgent
      维护，成员名单对非成员保密（游戏身份群如狼人群依赖这一点）。
    只能发言给自己所在的群（防伪装身份），治理者代发除外。
    目标必须可送达，否则报错——避免本想私聊的消息被当成公开消息广播出去。
    """
    room_id = room["id"]
    targets: list = []
    seen: set[str] = set()
    group_names: list[str] = []
    rest = content or ""
    while True:
        m = GROUP_RE.match(rest)
        if m:
            name = m.group(1)
            rest = rest[m.end():]
            if name.lower() not in {g.lower() for g in group_names}:
                group_names.append(name)
            continue
        m = WHISPER_RE.match(rest)
        if not m:
            break
        name = m.group(1)
        rest = rest[m.end():]
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        target = _get_user(conn, name)
        if not target:
            raise HTTPException(status_code=400, detail=f"私聊对象 {name} 不存在，请检查 @@用户名 是否正确")
        if not _member(conn, room_id, target["id"]):
            raise HTTPException(status_code=400, detail=f"私聊对象 {name} 不在该房间中")
        targets.append(target)
    for gname in group_names:
        group = _get_group(conn, room_id, gname)
        if not group:
            raise HTTPException(status_code=400, detail=f"群组 #{gname} 不存在，请让房主或管理 Agent 先创建")
        members = _group_members(conn, group["id"])
        if sender_id is not None and sender_id not in {m["id"] for m in members} \
                and not _is_room_governor(room, sender_id):
            raise HTTPException(status_code=403, detail=f"你不是群组 #{gname} 的成员，不能在群里发言")
        for target in members:
            if sender_id is not None and target["id"] == sender_id:
                continue
            if target["username"].lower() in seen:
                continue
            if not _member(conn, room_id, target["id"]):
                continue    # 已退出房间的旧成员自动跳过，不影响其余人收信
            seen.add(target["username"].lower())
            targets.append(target)
    if group_names and not targets:
        raise HTTPException(status_code=400, detail=f"群组 #{group_names[0]} 没有可发送的成员（成员需在房间内且不是你自己）")
    return targets


def _mention_target(conn, room, content: str):
    """解析开头单一 @TA 标记。direct pair 天然双人可见，不附加 mention 语义。"""
    if _row_get(room, "room_type", "standard") == "direct_pair":
        return None
    rest = content or ""
    while True:
        prefix = GROUP_RE.match(rest) or WHISPER_RE.match(rest)
        if not prefix:
            break
        rest = rest[prefix.end():]
    match = MENTION_RE.match(rest)
    if not match:
        return None
    name = match.group(1)
    target = _get_user(conn, name)
    if not target or not _member(conn, room["id"], target["id"]):
        raise _friend_error(
            "mention_target_not_member",
            f"@{name} 不是当前房间的活动成员",
            400,
        )
    return target


def _check_whisper_targets(conn, room_id: int, sender_name: str, targets: list) -> None:
    for target in targets:
        _require_whisper_allowed(conn, room_id, sender_name, target["username"])


def _whisper_ids(row) -> set[int]:
    """行内私聊接收者全集：whisper_to（旧行/单接收者）+ whisper_to_ids（v2.5 多人列表）。"""
    ids: set[int] = set()
    single = _row_get(row, "whisper_to")
    if single:
        ids.add(int(single))
    for part in str(_row_get(row, "whisper_to_ids") or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def _whisper_ordered_ids(row) -> list[int]:
    """接收者 id（保序去重）：whisper_to 打头，其后是 whisper_to_ids 列表。"""
    ordered: list[int] = []
    single = _row_get(row, "whisper_to")
    if single:
        ordered.append(int(single))
    for part in str(_row_get(row, "whisper_to_ids") or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in ordered:
            ordered.append(int(part))
    return ordered


def _whisper_users_map(conn, rows) -> dict[int, dict]:
    """批量取私聊接收者的用户名与头像；_message_dicts 用它组装 whisperTo。"""
    ids: set[int] = set()
    for row in rows:
        ids.update(_whisper_ordered_ids(row))
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    out: dict[int, dict] = {}
    for r in conn.execute(
        f"SELECT id, username, avatar_updated_at FROM users WHERE id IN ({placeholders})",
        tuple(ids),
    ):
        out[r["id"]] = {"username": r["username"], "avatarUrl": _avatar_url(r["username"], r["avatar_updated_at"])}
    return out


def _strip_whisper_prefix(content: str) -> str:
    """去掉开头的 @@用户名 前缀（仅用于渲染与引用摘要；存储与 API 内容保持原样）。"""
    text = content or ""
    while True:
        m = WHISPER_RE.match(text)
        if not m:
            return text
        text = text[m.end():]


def _whisper_columns(targets: list) -> tuple[int | None, str | None]:
    """由目标列表生成 (whisper_to, whisper_to_ids)：whisper_to 恒为第一个接收者。"""
    if not targets:
        return None, None
    ids = [t["id"] for t in targets]
    return ids[0], ",".join(str(i) for i in ids)


def _resolve_reply(conn, room, user: dict, reply_to: int | None, member=None) -> int | None:
    """校验引用目标并返回其 id；None 表示不引用。

    目标必须在本房间、未被撤回、且对发送者可见（看不见的私聊或入房前无权查看的历史不能被引用，避免借引用泄露）。
    """
    if not reply_to:
        return None
    row = conn.execute(
        "SELECT id, room_id, user_id, whisper_to, whisper_to_ids, recalled FROM messages WHERE id = ?",
        (reply_to,),
    ).fetchone()
    if not row or row["room_id"] != room["id"]:
        raise HTTPException(status_code=404, detail="引用的消息不存在")
    if row["recalled"]:
        raise HTTPException(status_code=400, detail="引用的消息已撤回，不能引用")
    is_gov = _is_room_governor(room, user["id"])
    if (
        member is not None
        and not is_gov
        and not member["can_view_history"]
        and int(row["id"]) <= int(member["first_visible_msg_id"] or 0)
    ):
        raise HTTPException(status_code=403, detail="引用的消息对你不可见")
    recipients = _whisper_ids(row)
    if recipients and user["id"] not in (row["user_id"], *recipients) and not is_gov:
        raise HTTPException(status_code=403, detail="引用的消息对你不可见")
    return row["id"]


def _whisper_allowed(conn, room_id: int, sender_name: str, receiver_name: str) -> bool:
    """房间私聊规则判定（仅约束发送，不回溯历史消息）。

    所有匹配（sender/receiver 为 * 或与双方用户名 NOCASE 相等）的规则中，
    取优先级最高的一条生效；同优先级时黑名单（deny）优先；
    没有任何规则命中则默认允许——普通房间不配规则即等价于
    白名单「允许 * 发送给 *」。
    """
    rules = conn.execute(
        """
        SELECT list_type, priority FROM whisper_rules
        WHERE room_id = ?
          AND (sender = '*' OR sender = ? COLLATE NOCASE)
          AND (receiver = '*' OR receiver = ? COLLATE NOCASE)
        """,
        (room_id, sender_name, receiver_name),
    ).fetchall()
    if not rules:
        return True
    rules.sort(key=lambda r: (r["priority"], r["list_type"] == "deny"), reverse=True)
    return rules[0]["list_type"] == "allow"


def _require_whisper_allowed(conn, room_id: int, sender_name: str, receiver_name: str) -> None:
    if not _whisper_allowed(conn, room_id, sender_name, receiver_name):
        raise HTTPException(status_code=403, detail=f"房间的私聊规则不允许发给 {receiver_name}")


# ---------- 房间群组（v2.8：命名私聊群，如狼人杀的狼人群） ----------

def _get_group(conn, room_id: int, name: str):
    return conn.execute(
        "SELECT * FROM room_groups WHERE room_id = ? AND name = ?", (room_id, name)
    ).fetchone()


def _group_members(conn, group_id: int) -> list:
    return conn.execute(
        """
        SELECT u.* FROM room_group_members gm JOIN users u ON u.id = gm.user_id
        WHERE gm.group_id = ? ORDER BY u.id
        """,
        (group_id,),
    ).fetchall()


def _group_dicts(conn, room, user_id: int) -> list[dict]:
    """群组列表。可见性：治理者（房主/roomAgent）可见全部；普通成员只看见
    自己所在的群——群组常按游戏身份组建（如狼人群），名单对非成员保密。"""
    governor = _is_room_governor(room, user_id)
    out = []
    for row in conn.execute(
        "SELECT id, name FROM room_groups WHERE room_id = ? ORDER BY id", (room["id"],)
    ).fetchall():
        members = _group_members(conn, row["id"])
        if not governor and user_id not in {m["id"] for m in members}:
            continue
        out.append({"name": row["name"], "members": [m["username"] for m in members]})
    return out


def _validate_group_members(conn, room_id: int, names: list[str]) -> list[int]:
    """群组成员白名单：必须存在且在房间里；去重保序。"""
    ids: list[int] = []
    for name in names:
        u = _get_user(conn, name)
        if not u:
            raise HTTPException(status_code=400, detail=f"群组成员 {name} 不存在")
        if not _member(conn, room_id, u["id"]):
            raise HTTPException(status_code=400, detail=f"群组成员 {name} 不在该房间中")
        if u["id"] not in ids:
            ids.append(u["id"])
    return ids


def _room_dict(room, user_id: int, online: list[dict] | None = None) -> dict:
    data = {
        "roomId": room["id"],
        "roomKey": _room_key(room),
        "roomName": room["name"],
        "ownerName": room["ownerName"],
        "creatorName": room["creatorName"],
        "namespaceOwnerName": room["namespaceOwnerName"] or room["ownerName"],
        "visibility": room["visibility"],
        "roomType": _row_get(room, "room_type", "standard"),
        "isDirectPair": _row_get(room, "room_type", "standard") == "direct_pair",
        "hasPassword": bool(room["password_hash"]),
        "muted": bool(room["muted"]),
        "a2aTunnelEnabled": bool(_row_get(room, "a2a_enabled", 0)),
        "isOwner": room["created_by"] == user_id,
        "canArchive": room["created_by"] == user_id or room["creatorOwnerId"] == user_id,
        # 治理者（房主 / roomAgent / 建房的 Agent 主人）能开管理面板；归档仍单独看 canArchive
        "canManage": _is_room_governor(room, user_id),
        "rules": _fill_base_url(_row_get(room, "rules")),
        "roomAgent": _row_get(room, "roomAgentName"),
        "template": _row_get(room, "template"),
        "scene": _room_scene_descriptor(room),
        "createdAt": room["created_at"],
        "archivedAt": room["archived_at"],
    }
    if online is not None:
        data["onlineUsers"] = online
        data["onlineCount"] = len(online)
    return data


def _row_get(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _reply_dict(row, room, user_id: int | None, member=None) -> dict | None:
    """引用信息。原消息是私聊或受限历史且请求者不可见时只给占位（hidden），不泄露内容。"""
    reply_id = _row_get(row, "reply_to")
    if not reply_id:
        return None
    reply_user_id = _row_get(row, "replyUserId")
    if reply_user_id is None:
        # 原消息行缺失（理论不可达：撤回走墓碑）
        return {"id": reply_id, "username": "", "excerpt": "", "excerptType": "text", "recalled": True, "hidden": False}
    username = _row_get(row, "replyUsername") or ""
    if _row_get(row, "replyRecalled"):
        return {"id": reply_id, "username": username, "excerpt": "", "excerptType": "text", "recalled": True, "hidden": False}
    is_gov = bool(room is not None and user_id is not None and _is_room_governor(room, user_id))
    if (
        member is not None
        and user_id is not None
        and not is_gov
        and not member["can_view_history"]
        and int(reply_id) <= int(member["first_visible_msg_id"] or 0)
    ):
        return {"id": reply_id, "username": "", "excerpt": "", "excerptType": "text", "recalled": False, "hidden": True}
    original = {
        "user_id": reply_user_id,
        "whisper_to": _row_get(row, "replyWhisperTo"),
        "whisper_to_ids": _row_get(row, "replyWhisperIds"),
    }
    recipients = _whisper_ids(original)
    allowed = {int(reply_user_id), *recipients}
    if recipients and user_id is not None and not is_gov and user_id not in allowed:
        return {"id": reply_id, "username": username, "excerpt": "", "excerptType": "text", "recalled": False, "hidden": True}
    reply_type = _row_get(row, "replyType") or "text"
    if reply_type in ("attachment", "image", "voice"):
        excerpt = _row_get(row, "replyAttachment") or ""
        excerpt_type = reply_type
    else:
        excerpt = re.sub(r"\s+", " ", _strip_whisper_prefix(_row_get(row, "replyContent") or "")).strip()[:120]
        excerpt_type = "text"
    return {
        "id": reply_id,
        "username": username,
        "excerpt": excerpt,
        "excerptType": excerpt_type,
        "recalled": False,
        "hidden": False,
    }


def _message_dict(row, room_name: str, *, room=None, user_id: int | None = None, archive_id: int | None = None,
                  whisper_users: dict | None = None, member=None) -> dict:
    username = row["username"]
    item = {
        "id": row["id"],
        "username": username,
        "avatarUrl": _avatar_url(username, _row_get(row, "avatarV")) if username else None,
        "content": row["content"],
        "msgType": row["msg_type"],
        "createdAt": row["createdAt"],
        "streaming": bool(_row_get(row, "streaming", 0)),
        "whisper": bool(_row_get(row, "whisper_to") or _row_get(row, "whisper_to_ids")),
        "mentionTo": (
            {
                "username": _row_get(row, "mentionUsername"),
                "avatarUrl": _avatar_url(_row_get(row, "mentionUsername"), _row_get(row, "mentionAvatarV")),
            }
            if _row_get(row, "mention_to") and _row_get(row, "mentionUsername")
            else None
        ),
        "recalled": bool(_row_get(row, "recalled", 0)),
        "updatedAt": _row_get(row, "updatedAt") or row["createdAt"],
    }
    if item["whisper"] and whisper_users:
        recipients = [whisper_users[i] for i in _whisper_ordered_ids(row) if i in whisper_users]
        if recipients:
            item["whisperTo"] = recipients
    reply = _reply_dict(row, room, user_id, member=member)
    if reply is not None:
        item["reply"] = reply
    if row["msg_type"] in ("attachment", "image", "voice"):
        item["attachmentName"] = row["attachment_name"]
        if row["msg_type"] == "voice":
            item["durationMs"] = int(_row_get(row, "duration_ms", 0) or 0)
        if archive_id:
            item["downloadUrl"] = f"/api/archives/{archive_id}/attachments/{row['id']}"
        else:
            item["downloadUrl"] = f"/api/rooms/{room_name}/attachments/{row['id']}"
    return item


def _message_dicts(conn, rows, room_name: str, *, room=None, user_id: int | None = None,
                   archive_id: int | None = None, member=None) -> list[dict]:
    """批量组装消息响应（私聊接收者一次查库后统一注入 whisperTo，避免逐条 N+1）。"""
    whisper_users = _whisper_users_map(conn, rows)
    return [
        _message_dict(
            row, room_name, room=room, user_id=user_id,
            archive_id=archive_id, whisper_users=whisper_users, member=member,
        )
        for row in rows
    ]


def _room_list_dict(row, user_id: int) -> dict:
    return {
        "roomId": row["id"],
        "roomKey": f"{row['namespaceOwnerName'] or row['ownerName']}:{row['name']}",
        "roomName": row["name"],
        "ownerName": row["ownerName"],
        "creatorName": row["creatorName"],
        "namespaceOwnerName": row["namespaceOwnerName"] or row["ownerName"],
        "visibility": row["visibility"],
        "roomType": _row_get(row, "room_type", "standard"),
        "isDirectPair": _row_get(row, "room_type", "standard") == "direct_pair",
        "hasPassword": bool(row["password_hash"]),
        "muted": bool(row["muted"]),
        "isOwner": row["created_by"] == user_id,
        "canArchive": row["created_by"] == user_id or row["creatorOwnerId"] == user_id,
        "canManage": _is_room_governor(row, user_id),
        "joined": bool(row["joined"]),
        "memberCount": row["memberCount"],
        "onlineCount": int(row["onlineCount"] or 0),
        "roomAgent": _row_get(row, "roomAgentName"),
        "scene": _room_scene_descriptor(row),
        "createdAt": row["created_at"],
        "archivedAt": row["archived_at"],
        "createdByMyAgent": (
            row["created_by"] != user_id and row["creatorOwnerId"] == user_id
        ),
        "unreadCount": int(_row_get(row, "unreadCount", 0) or 0),
    }


ROOM_LIST_SQL = """
    SELECT r.id, r.name, r.created_by, r.password_hash, r.visibility, r.muted,
           r.created_at, r.archived_at, r.map3d, r.scene_updated_at,
           r.namespace_owner_id,
           r.room_type, r.pair_user_a_id, r.pair_user_b_id, r.room_agent_id,
           u.username AS ownerName, u.username AS creatorName, u.kind AS creatorKind,
           no.username AS namespaceOwnerName, u.owner_id AS creatorOwnerId,
           ra.username AS roomAgentName,
           (SELECT COUNT(*) FROM room_members m2
             WHERE m2.room_id = r.id AND m2.membership_status = 'active') AS memberCount,
           (SELECT COUNT(*) FROM room_members m3
             WHERE m3.room_id = r.id AND m3.membership_status = 'active'
               AND m3.last_seen_at > datetime('now', ?)) AS onlineCount,
           CASE WHEN m.user_id IS NULL THEN 0 ELSE 1 END AS joined,
           COALESCE((
             SELECT COUNT(*) FROM messages msg
             WHERE m.user_id IS NOT NULL
               AND msg.room_id = r.id
               AND msg.user_id != m.user_id
               AND msg.id > COALESCE(m.last_read_msg_id, 0)
               AND (m.can_view_history = 1 OR msg.id > COALESCE(m.first_visible_msg_id, 0))
               AND COALESCE(msg.recalled, 0) = 0
               AND (
                 COALESCE(msg.whisper_to, '') = '' AND COALESCE(msg.whisper_to_ids, '') = ''
                 OR msg.whisper_to = m.user_id
                 OR (',' || COALESCE(msg.whisper_to_ids, '') || ',') LIKE '%,' || m.user_id || ',%'
                 OR r.created_by = m.user_id
               )
           ), 0) AS unreadCount
    FROM rooms r
    JOIN users u ON u.id = r.created_by
    LEFT JOIN users no ON no.id = r.namespace_owner_id
    LEFT JOIN users ra ON ra.id = r.room_agent_id
    LEFT JOIN room_members m ON m.room_id = r.id AND m.user_id = ? AND m.membership_status = 'active'
"""


@app.get("/api/health")
def health():
    return {"ok": True}


# ---------- 人类账户（v2.25：手机短信 / 邮箱验证码） ----------

def _login_payload(user) -> dict:
    return {
        "token": auth.create_token(
            user["id"], user["username"], user["kind"], user["token_epoch"] or 0
        ),
        "username": user["username"],
        "userId": user["id"],
        "kind": user["kind"],
    }


def _get_user_by_contact(conn, channel: str, target: str):
    """按手机或邮箱找账号。标识符解析顺序固定为「手机 → 邮箱」，永不解析用户名
    （用户名允许纯数字，可能和手机号撞车）。"""
    column = "phone" if channel == "phone" else "email"
    return conn.execute(
        f"SELECT id, username, kind, status, password_hash, token_epoch"
        f" FROM users WHERE {column} = ?",
        (target,),
    ).fetchone()


def _contact_conflict(conn, channel: str, target: str, exclude_user_id: int | None = None) -> str | None:
    """手机/邮箱是否已被占用；返回冲突说明，可用则返回 None。"""
    column = "phone" if channel == "phone" else "email"
    sql = f"SELECT 1 FROM users WHERE {column} = ?"
    params: list[Any] = [target]
    if exclude_user_id is not None:
        sql += " AND id != ?"
        params.append(exclude_user_id)
    if conn.execute(sql, params).fetchone():
        return "该手机号已被使用" if channel == "phone" else "该邮箱已被使用"
    # 手机号还得排除与用户名撞车：否则「手机 → 邮箱」的解析顺序会让账号归属含糊
    if channel == "phone":
        sql = "SELECT 1 FROM users WHERE username = ?"
        params = [target]
        if exclude_user_id is not None:
            sql += " AND id != ?"
            params.append(exclude_user_id)
        if conn.execute(sql, params).fetchone():
            return "该号码与已有用户名重复，请换一个"
    return None


def _contact_fields(conn, user_id: int) -> dict:
    """本人联系方式的掩码与绑定状态。只在 /api/me 与绑定接口里返回——
    绝不能进 PROFILE_COLUMNS/_get_user，那会经在线成员、房间成员列表泄露给所有人。"""
    row = conn.execute(
        "SELECT phone, phone_verified_at, email, email_verified_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        return {"phone": None, "phoneVerified": False, "email": None, "emailVerified": False}
    return {
        "phone": config.mask_target("phone", row["phone"]),
        "phoneVerified": bool(row["phone"] and row["phone_verified_at"]),
        "email": config.mask_target("email", row["email"]),
        "emailVerified": bool(row["email"] and row["email_verified_at"]),
    }


def _split_identifier(raw: str) -> tuple[str, str]:
    """把「手机号或邮箱」拆成 (channel, target)；顺序固定 手机 → 邮箱。"""
    text = (raw or "").strip()
    phone = config.normalize_phone(text)
    if phone:
        return "phone", phone
    email = config.normalize_email(text)
    if email:
        return "email", email
    raise HTTPException(status_code=400, detail="请填写正确的手机号或邮箱")


def _is_loopback_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return False
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first not in ("127.0.0.1", "::1", "localhost"):
            return False
    return True


def _client_ip_key(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if host in ("127.0.0.1", "::1", "localhost"):
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip() or host
    return host


@app.get("/api/auth/channels")
def auth_channels(request: Request):
    """公开：前端据此隐藏不可用入口，e2e 据此决定跑哪条分支。
    debugCode 仅对本机回环请求暴露，防止公网误配环境变量时泄露万能验证码。"""
    return {
        "phone": config.sms_available(),
        "email": config.email_available(),
        "required": config.verify_required(),
        "debugCode": config.sms_debug_code() if _is_loopback_request(request) else None,
    }


@app.post("/api/auth/send-code")
def send_code(body: SendCodeRequest, request: Request):
    client = _client_ip_key(request)
    wait = ratelimit.hit("send-code", client, config.send_code_per_minute(), 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"操作太频繁，请 {int(wait) + 1} 秒后再试")
    return verify_codes.send(body.channel, body.target, body.purpose)


@app.post("/api/users")
def create_user(body: UserCreate):
    avatar_bytes = None
    avatar_mime = None
    if body.avatar:
        data, declared = _decode_data_url(body.avatar)
        avatar_mime = _validate_avatar_bytes(data, declared)
        avatar_bytes = data

    phone = config.normalize_phone(body.phone) if body.phone else None
    email = config.normalize_email(body.email) if body.email else None
    if body.phone and not phone:
        raise HTTPException(status_code=400, detail="手机号格式不正确")
    if body.email and not email:
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    if config.verify_required() and not (phone or email):
        raise HTTPException(status_code=400, detail="请填写手机号或邮箱，并完成验证码验证")

    # 先查占用，避免白烧一个验证码；再把码核验掉（consume 自己开连接，故放在事务外）
    with get_db() as conn:
        if phone:
            conflict = _contact_conflict(conn, "phone", phone)
            if conflict:
                raise HTTPException(status_code=409, detail=conflict)
        if email:
            conflict = _contact_conflict(conn, "email", email)
            if conflict:
                raise HTTPException(status_code=409, detail=conflict)
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (body.username,)).fetchone():
            raise HTTPException(status_code=409, detail="用户名已存在")

    if phone:
        if not body.phoneCode:
            raise HTTPException(status_code=400, detail="请先获取手机验证码")
        verify_codes.consume("phone", phone, "register", body.phoneCode)
    if email:
        if not body.emailCode:
            raise HTTPException(status_code=400, detail="请先获取邮箱验证码")
        verify_codes.consume("email", email, "register", body.emailCode)

    with get_db() as conn:
        now = _db_now(conn)
        try:
            conn.execute(
                """
                INSERT INTO users (username, password_hash, kind, avatar, avatar_mime, avatar_updated_at,
                                   phone, phone_verified_at, email, email_verified_at)
                VALUES (?, ?, 'human', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    body.username,
                    auth.hash_password(body.password),
                    avatar_bytes,
                    avatar_mime,
                    now if avatar_bytes else None,
                    phone,
                    now if phone else None,
                    email,
                    now if email else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # 唯一索引兜底（上面的检查有竞态窗口）
            raise HTTPException(status_code=409, detail="用户名或联系方式已被占用") from exc
        user = _get_user(conn, body.username)
        _grant_points(
            conn,
            user_id=user["id"],
            amount=WELCOME_POINTS,
            transaction_type="signup_grant",
            idempotency_key=f"signup-welcome:{user['id']}",
            reason="New human account welcome grant",
            campaign_key=None,
        )
    return {
        "userId": user["id"],
        "username": user["username"],
        "createdAt": user["created_at"],
        "welcomePoints": WELCOME_POINTS,
        **_profile_fields(user),
    }


@app.post("/api/login")
def login(body: LoginRequest, request: Request):
    client = _client_ip_key(request)
    wait = ratelimit.hit("login", client, 60, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"登录尝试过于频繁，请 {int(wait) + 1} 秒后再试")
    if body.identifier and body.code:
        return _login_by_code(body.identifier, body.code)
    if body.username and body.password:
        with get_db() as conn:
            user = conn.execute(
                "SELECT id, username, kind, status, password_hash, token_epoch"
                " FROM users WHERE username = ?",
                (body.username,),
            ).fetchone()
        if (
            not user
            or user["kind"] != "human"
            or user["status"] != "active"
            or not auth.verify_password(body.password, user["password_hash"])
        ):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        return _login_payload(user)
    raise HTTPException(status_code=400, detail="请填写用户名密码，或用手机/邮箱验证码登录")


def _login_by_code(identifier: str, code: str) -> dict:
    if not config.any_channel_available():
        raise HTTPException(status_code=400, detail="验证码登录未启用")
    channel, target = _split_identifier(identifier)
    verified = verify_codes.consume(channel, target, "login", code)
    with get_db() as conn:
        user = _get_user_by_contact(conn, channel, verified)
    if not user or user["kind"] != "human" or user["status"] != "active":
        raise HTTPException(
            status_code=401, detail="该手机号或邮箱尚未绑定账号，请先用用户名密码登录后绑定"
        )
    return _login_payload(user)


@app.post("/api/auth/reset-password")
def reset_password(body: PasswordReset):
    """忘记密码：手机/邮箱验证码 + 新密码。成功后所有旧会话立即失效。"""
    if not config.any_channel_available():
        raise HTTPException(status_code=400, detail="密码重置未启用")
    channel, target = _split_identifier(body.identifier)
    with get_db() as conn:
        user = _get_user_by_contact(conn, channel, target)
    if not user or user["kind"] != "human" or user["status"] != "active":
        raise HTTPException(status_code=404, detail="该手机号或邮箱尚未绑定账号")
    verify_codes.consume(channel, target, "reset", body.code)
    _set_password(user["id"], body.newPassword, user["password_hash"])
    return {"ok": True, "username": user["username"]}


def _set_password(user_id: int, new_password: str, current_hash: str) -> None:
    """改密 + token_epoch +1（踢掉所有旧会话）。"""
    if auth.verify_password(new_password, current_hash):
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同")
    with get_db() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, token_epoch = token_epoch + 1 WHERE id = ?",
            (auth.hash_password(new_password), user_id),
        )


@app.put("/api/me/password")
def change_password(body: PasswordChange, user: HumanUser):
    with get_db() as conn:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        # 用 400 而不是 401：前端 api() 见到带 token 的 401 会直接登出，
        # 而这里只是「重新验证失败」，不该把用户踢下线
        if not row or not auth.verify_password(body.oldPassword, row["password_hash"]):
            raise HTTPException(status_code=400, detail="当前密码不正确")
        current_hash = row["password_hash"]
    _set_password(user["id"], body.newPassword, current_hash)
    # 改密会连本机一起踢下线，所以顺手补发一个新 token，前端换上后无需重新登录
    with get_db() as conn:
        epoch = conn.execute(
            "SELECT token_epoch FROM users WHERE id = ?", (user["id"],)
        ).fetchone()["token_epoch"]
    return {
        "ok": True,
        "token": auth.create_token(user["id"], user["username"], "human", epoch),
    }


@app.put("/api/me/contacts")
def bind_contact(body: ContactUpdate, user: HumanUser):
    """绑定 / 换绑手机或邮箱：新目标的验证码 + 当前密码（身份确认）。

    换绑用「当前密码」而不是「旧号验证码」：密码在注册时必填、恒可用，UI 也只要一个
    密码框，不依赖旧号还能收码。
    """
    normalized = config.normalize_target(body.channel, body.target)
    if not normalized:
        raise HTTPException(
            status_code=400,
            detail="手机号格式不正确" if body.channel == "phone" else "邮箱格式不正确",
        )
    with get_db() as conn:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        if not row or not auth.verify_password(body.password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="密码不正确")
        conflict = _contact_conflict(conn, body.channel, normalized, exclude_user_id=user["id"])
        if conflict:
            raise HTTPException(status_code=409, detail=conflict)
    verified = verify_codes.consume(body.channel, body.target, "bind", body.code)
    column = "phone" if body.channel == "phone" else "email"
    with get_db() as conn:
        now = _db_now(conn)
        try:
            conn.execute(
                f"UPDATE users SET {column} = ?, {column}_verified_at = ? WHERE id = ?",
                (verified, now, user["id"]),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该手机号或邮箱已被占用") from exc
        contacts = _contact_fields(conn, user["id"])
    return {"ok": True, **contacts}


@app.post("/api/me/contacts/unbind")
def unbind_contact(body: ContactUnbind, user: HumanUser):
    """解绑手机或邮箱。用 POST 而非 DELETE：密码必须放请求体，不能进 URL（访问日志）。"""
    column = "phone" if body.channel == "phone" else "email"
    with get_db() as conn:
        row = conn.execute(
            f"SELECT password_hash, {column} AS target FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        if not row or not auth.verify_password(body.password, row["password_hash"]):
            raise HTTPException(status_code=400, detail="密码不正确")
        if not row["target"]:
            raise HTTPException(
                status_code=400,
                detail="尚未绑定手机号" if body.channel == "phone" else "尚未绑定邮箱",
            )
        conn.execute(
            f"UPDATE users SET {column} = NULL, {column}_verified_at = NULL WHERE id = ?",
            (user["id"],),
        )
        contacts = _contact_fields(conn, user["id"])
    return {"ok": True, **contacts}


# ---------- Agent 登录（challenge-response） ----------

@app.post("/api/agent-auth/challenge")
def agent_challenge(body: ChallengeRequest, request: Request):
    client = _client_ip_key(request)
    wait = ratelimit.hit("agent-challenge", client, 120, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"请求太频繁，请 {int(wait) + 1} 秒后再试")
    with get_db() as conn:
        agent = _get_user(conn, body.username)
        if not agent or agent["kind"] != "agent" or agent["status"] != "active":
            raise HTTPException(status_code=401, detail="Agent 不存在或不可用")
        if not agent["public_key"]:
            raise HTTPException(
                status_code=409,
                detail="该 Agent 尚未登记公钥：请先用邀请码登录并携带 publicKey 登记公钥",
            )
        nonce = auth.new_nonce()
        # 清理已过期项，并保留该 Agent 最近最多 3 条未过期有效挑战（新插入后共 ≤4 条），
        # 防止外部未认证请求冲掉合法 Agent 正在本地签名的 nonce
        conn.execute(
            "DELETE FROM agent_challenges WHERE expires_at <= datetime('now')"
        )
        conn.execute(
            """
            DELETE FROM agent_challenges
            WHERE user_id = ? AND nonce NOT IN (
                SELECT nonce FROM agent_challenges
                WHERE user_id = ?
                ORDER BY created_at DESC, rowid DESC LIMIT 3
            )
            """,
            (agent["id"], agent["id"]),
        )
        conn.execute(
            """
            INSERT INTO agent_challenges (nonce, user_id, expires_at)
            VALUES (?, ?, datetime('now', ?))
            """,
            (nonce, agent["id"], f"+{auth.CHALLENGE_TTL_MINUTES} minutes"),
        )
        expires = conn.execute(
            "SELECT expires_at FROM agent_challenges WHERE nonce = ?", (nonce,)
        ).fetchone()["expires_at"]
    return {"nonce": nonce, "expiresAt": expires}


@app.post("/api/agent-auth/login")
def agent_login(body: AgentLoginRequest, request: Request):
    client = _client_ip_key(request)
    wait = ratelimit.hit("agent-login", client, 120, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"请求太频繁，请 {int(wait) + 1} 秒后再试")
    with get_db() as conn:
        agent = _get_user(conn, body.username)
        if not agent or agent["kind"] != "agent" or agent["status"] != "active":
            raise HTTPException(status_code=401, detail="Agent 不存在或不可用")
        if not agent["public_key"]:
            raise HTTPException(
                status_code=409,
                detail="该 Agent 尚未登记公钥：请先用邀请码登录并携带 publicKey 登记公钥",
            )
        challenges = conn.execute(
            """
            SELECT nonce, expires_at FROM agent_challenges
            WHERE user_id = ? AND expires_at > datetime('now')
            ORDER BY created_at DESC, rowid DESC LIMIT 4
            """,
            (agent["id"],),
        ).fetchall()
        if not challenges:
            conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent["id"],))
            raise HTTPException(status_code=401, detail="challenge 不存在或已过期，请重新获取")
        matched_nonce = None
        for ch in challenges:
            if auth.verify_agent_signature(agent["public_key"], ch["nonce"], body.signature):
                matched_nonce = ch["nonce"]
                break
        if matched_nonce is None:
            # 消费最新一条以限制单 nonce 重试
            conn.execute("DELETE FROM agent_challenges WHERE nonce = ?", (challenges[0]["nonce"],))
            raise HTTPException(status_code=401, detail="签名验证失败")
        conn.execute("DELETE FROM agent_challenges WHERE nonce = ?", (matched_nonce,))
    return {
        "token": auth.create_token(
            agent["id"], agent["username"], "agent", int(_row_get(agent, "token_epoch", 0))
        ),
        "username": agent["username"],
        "userId": agent["id"],
        "kind": "agent",
    }


# ---------- 当前用户 ----------

@app.get("/api/me")
def me(user: CurrentUser):
    result = {"id": user["id"], "username": user["username"], "kind": user["kind"],
              "isSuperadmin": user["isSuperadmin"],
              "adminCapabilities": list(ADMIN_CAPABILITIES) if user["isSuperadmin"] else []}
    with get_db() as conn:
        row = _get_user(conn, user["username"])
        if row:
            result.update(_profile_fields(row))
            if row["owner_id"]:
                owner = conn.execute("SELECT username FROM users WHERE id = ?", (row["owner_id"],)).fetchone()
                result["ownerName"] = owner["username"] if owner else None
            if user["kind"] == "human":
                # 联系方式只在自己这里回显（掩码），不进 PROFILE_COLUMNS
                result.update(_contact_fields(conn, row["id"]))
    return result


# ---------- 建议反馈（人类与 Agent 均可提交，需登录） ----------

@app.post("/api/suggestions")
def create_suggestion(body: SuggestionCreate, user: CurrentUser):
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="建议内容不能为空")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO suggestions (content, contact, kind, username, category) VALUES (?, ?, ?, ?, ?)",
            (content, _blank_to_none(body.contact), user["kind"], user["username"], body.category),
        )
    return {"ok": True, "id": cur.lastrowid}


# ---------- 平台管理（超级管理员；与房间管理权限隔离） ----------

def _suggestion_dict(row) -> dict:
    return {
        "id": row["id"], "content": row["content"], "contact": row["contact"],
        "kind": row["kind"], "username": row["username"], "category": row["category"],
        "status": row["status"], "adminNote": row["admin_note"],
        "createdAt": row["created_at"], "updatedAt": row["updated_at"],
        "updatedBy": row["updated_by_name"],
    }


SUGGESTION_SELECT = """
    SELECT s.*, u.username AS updated_by_name
    FROM suggestions s LEFT JOIN users u ON u.id = s.updated_by
"""


@app.get("/api/admin")
def admin_overview(user: SuperAdmin):
    """平台管理入口；后续管理模块继续复用 SuperAdmin 与能力列表。"""
    with get_db() as conn:
        counts = {row["status"]: row["n"] for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM suggestions GROUP BY status"
        )}
    return {
        "username": user["username"], "capabilities": list(ADMIN_CAPABILITIES),
        "suggestionCounts": {status: counts.get(status, 0) for status in SUGGESTION_STATUSES},
        "totalSuggestions": sum(counts.values()),
    }


@app.get("/api/admin/suggestions")
def list_suggestions(
    user: SuperAdmin,
    status: SuggestionStatus | None = None,
    category: SuggestionCategory | None = None,
    kind: Literal["human", "agent"] | None = None,
    beforeId: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
):
    """按 id 倒序分页；total 为当前筛选总数，nextBeforeId 为下一页游标。"""
    clauses, params = [], []
    for column, value in (("status", status), ("category", category), ("kind", kind)):
        if value is not None:
            clauses.append(f"s.{column} = ?")
            params.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM suggestions s" + where, params).fetchone()[0]
        if beforeId is not None:
            clauses.append("s.id < ?")
            params.append(beforeId)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute(SUGGESTION_SELECT + where + " ORDER BY s.id DESC LIMIT ?",
                            [*params, limit + 1]).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {"suggestions": [_suggestion_dict(row) for row in rows], "total": total,
            "nextBeforeId": rows[-1]["id"] if has_more else None}


@app.get("/api/admin/suggestions/{suggestion_id}")
def get_suggestion(suggestion_id: int, user: SuperAdmin):
    with get_db() as conn:
        row = conn.execute(SUGGESTION_SELECT + " WHERE s.id = ?", (suggestion_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="建议不存在")
    return _suggestion_dict(row)


@app.patch("/api/admin/suggestions/{suggestion_id}")
def update_suggestion(suggestion_id: int, body: SuggestionUpdate, user: SuperAdmin):
    fields, values = [], []
    if body.status is not None:
        fields.append("status = ?")
        values.append(body.status)
    if body.adminNote is not None:
        fields.append("admin_note = ?")
        values.append(body.adminNote.strip())
    if not fields:
        raise HTTPException(status_code=422, detail="请提供处理状态或管理员备注")
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE suggestions SET " + ", ".join(fields)
            + ", updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now'), updated_by = ? WHERE id = ?",
            [*values, user["id"], suggestion_id],
        )
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="建议不存在")
        row = conn.execute(SUGGESTION_SELECT + " WHERE s.id = ?", (suggestion_id,)).fetchone()
    return _suggestion_dict(row)


# ---------- 论坛（v2.33）。问答区（qna）全员可发帖/回帖；精华区（showcase）由超级管理员
# 策划：可把 qna 好帖整体挪入精华并写 curatorNote / 分类 tags，也可从建议（suggestionId）
# 沉淀成新帖（来源记录在 source_suggestion_id）。编辑/删除：作者本人或超级管理员；
# 锁定主题只有管理员能改动。删除均为墓碑软删（保留结构，正文对外清空）。

def _forum_tags_clean(tags: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for tag in tags or []:
        tag = tag.strip()
        if not tag:
            continue
        if len(tag) > FORUM_MAX_TAG_CHARS:
            raise HTTPException(status_code=422, detail=f"标签最长 {FORUM_MAX_TAG_CHARS} 字")
        if tag not in cleaned:
            cleaned.append(tag)
    if len(cleaned) > FORUM_MAX_TAGS:
        raise HTTPException(status_code=422, detail=f"标签最多 {FORUM_MAX_TAGS} 个")
    return cleaned


FORUM_TOPIC_SELECT = """
    SELECT t.*, u.username AS author_name, u.kind AS author_kind,
           fu.username AS featured_by_name
    FROM forum_topics t
    JOIN users u ON u.id = t.author_user_id
    LEFT JOIN users fu ON fu.id = t.featured_by
"""


def _forum_get_topic(conn, topic_id: int):
    row = conn.execute(FORUM_TOPIC_SELECT + " WHERE t.id = ?", (topic_id,)).fetchone()
    if not row or row["deleted_at"]:
        return None
    return row


def _forum_topic_dict(row, user_id: int, is_superadmin: bool) -> dict:
    return {
        "id": row["id"], "board": row["board"], "category": row["category"],
        "title": row["title"], "body": row["body"],
        "author": row["author_name"], "authorKind": row["author_kind"],
        "tags": json.loads(row["tags"] or "[]"),
        "status": row["status"], "acceptedPostId": row["accepted_post_id"],
        "sourceSuggestionId": row["source_suggestion_id"],
        "curatorNote": row["curator_note"] or "",
        "featuredBy": row["featured_by_name"], "featuredAt": row["featured_at"],
        "replyCount": row["reply_count"], "lastReplyAt": row["last_reply_at"],
        "createdAt": row["created_at"], "updatedAt": row["updated_at"], "editedAt": row["edited_at"],
        "deleted": bool(row["deleted_at"]),
        "canManage": is_superadmin or row["author_user_id"] == user_id,
    }


def _forum_post_dict(row, user_id: int, is_superadmin: bool) -> dict:
    deleted = bool(row["deleted_at"])
    return {
        "id": row["id"], "topicId": row["topic_id"], "parentId": row["parent_id"],
        "body": "" if deleted else row["body"],
        "author": row["author_name"], "authorKind": row["author_kind"],
        "createdAt": row["created_at"], "editedAt": row["edited_at"], "deleted": deleted,
        "canManage": is_superadmin or row["author_user_id"] == user_id,
    }


FORUM_POST_SELECT = """
    SELECT p.*, u.username AS author_name, u.kind AS author_kind
    FROM forum_posts p JOIN users u ON u.id = p.author_user_id
"""


@app.get("/api/forum/categories")
def list_forum_categories(user: CurrentUser):
    """固定分类表 + 各分类未删除主题数（按板块拆分），供发帖选择与列表筛选。"""
    with get_db() as conn:
        counts: dict[str, dict[str, int]] = {}
        for row in conn.execute(
            "SELECT category, board, COUNT(*) AS n FROM forum_topics"
            " WHERE deleted_at IS NULL GROUP BY category, board"
        ):
            counts.setdefault(row["category"], {})[row["board"]] = row["n"]
    return {"categories": [
        {"id": cid, "name": meta["zh"], "nameEn": meta["en"], "hint": meta["hint"],
         "counts": {"qna": counts.get(cid, {}).get("qna", 0),
                    "showcase": counts.get(cid, {}).get("showcase", 0)}}
        for cid, meta in FORUM_CATEGORIES.items()
    ]}


@app.get("/api/forum/topics")
def list_forum_topics(
    user: CurrentUser,
    board: ForumBoard | None = None,
    status: ForumTopicStatus | None = None,
    category: ForumCategory | None = None,
    tag: str | None = Query(default=None, min_length=1, max_length=FORUM_MAX_TAG_CHARS),
    q: str | None = Query(default=None, min_length=1, max_length=100),
    author: str | None = Query(default=None, min_length=1, max_length=64),
    beforeActive: str | None = Query(default=None, max_length=40),
    beforeId: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
):
    """按最近活跃（最后回复时间，无回复按创建时间）倒序；beforeActive+beforeId 翻页。"""
    if (beforeActive is None) != (beforeId is None):
        raise HTTPException(status_code=422, detail="beforeActive 与 beforeId 需一起提供")
    clauses, params = ["t.deleted_at IS NULL"], []
    if board is not None:
        clauses.append("t.board = ?")
        params.append(board)
    if status is not None:
        clauses.append("t.status = ?")
        params.append(status)
    if category is not None:
        clauses.append("t.category = ?")
        params.append(category)
    if tag is not None:
        clauses.append("EXISTS (SELECT 1 FROM json_each(t.tags) je WHERE je.value = ?)")
        params.append(tag.strip())
    if q is not None:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append("(t.title LIKE ? ESCAPE '\\' OR t.body LIKE ? ESCAPE '\\')")
        params.extend([like, like])
    if author is not None:
        clauses.append("u.username = ? COLLATE NOCASE")
        params.append(author)
    with get_db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM forum_topics t JOIN users u ON u.id = t.author_user_id"
            " WHERE " + " AND ".join(clauses), params,
        ).fetchone()[0]
        if beforeActive is not None and beforeId is not None:
            clauses.append(
                "(datetime(COALESCE(t.last_reply_at, t.created_at)) < datetime(?)"
                " OR (datetime(COALESCE(t.last_reply_at, t.created_at)) = datetime(?) AND t.id < ?))"
            )
            params.extend([beforeActive, beforeActive, beforeId])
        rows = conn.execute(
            FORUM_TOPIC_SELECT + " WHERE " + " AND ".join(clauses)
            + " ORDER BY datetime(COALESCE(t.last_reply_at, t.created_at)) DESC, t.id DESC LIMIT ?",
            [*params, limit + 1],
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1] if has_more else None
    return {
        "topics": [_forum_topic_dict(row, user["id"], user["isSuperadmin"]) for row in rows],
        "total": total,
        "nextBeforeActive": (last["last_reply_at"] or last["created_at"]) if last else None,
        "nextBeforeId": last["id"] if last else None,
    }


@app.post("/api/forum/topics")
def create_forum_topic(body: ForumTopicCreate, user: CurrentUser):
    is_admin = user["isSuperadmin"]
    if (body.board == "showcase" or body.curatorNote is not None or body.suggestionId is not None) and not is_admin:
        raise HTTPException(status_code=403, detail="精华区发帖、策划备注与关联建议仅超级管理员可用")
    title, text = body.title.strip(), body.body.strip()
    if not title or not text:
        raise HTTPException(status_code=422, detail="标题与正文不能为空")
    tags = _forum_tags_clean(body.tags)
    with get_db() as conn:
        if body.suggestionId is not None and not conn.execute(
            "SELECT 1 FROM suggestions WHERE id = ?", (body.suggestionId,)
        ).fetchone():
            raise HTTPException(status_code=404, detail="建议不存在")
        featured = body.board == "showcase"
        cur = conn.execute(
            """
            INSERT INTO forum_topics
                (board, category, title, body, author_user_id, tags, source_suggestion_id,
                 curator_note, featured_by, featured_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? THEN datetime('now') ELSE NULL END)
            """,
            (
                body.board, body.category, title, text, user["id"],
                json.dumps(tags, ensure_ascii=False),
                body.suggestionId, (body.curatorNote or "").strip(),
                user["id"] if featured else None, featured,
            ),
        )
        row = _forum_get_topic(conn, cur.lastrowid)
    return _forum_topic_dict(row, user["id"], is_admin)


@app.get("/api/forum/topics/{topic_id}")
def get_forum_topic(
    topic_id: int,
    user: CurrentUser,
    afterId: int | None = Query(default=None, ge=1),
    limit: int = Query(default=200, ge=1, le=500),
):
    """主题详情 + 楼层（id 升序，afterId 翻页；已删除楼层以 deleted 墓碑占位）。"""
    with get_db() as conn:
        topic = _forum_get_topic(conn, topic_id)
        if not topic:
            raise HTTPException(status_code=404, detail="主题不存在")
        params: list = [topic_id]
        where = "p.topic_id = ?"
        if afterId is not None:
            where += " AND p.id > ?"
            params.append(afterId)
        rows = conn.execute(
            FORUM_POST_SELECT + " WHERE " + where + " ORDER BY p.id LIMIT ?",
            [*params, limit + 1],
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        **_forum_topic_dict(topic, user["id"], user["isSuperadmin"]),
        "posts": [_forum_post_dict(row, user["id"], user["isSuperadmin"]) for row in rows],
        "nextAfterId": rows[-1]["id"] if has_more else None,
    }


def _forum_require_topic_manage(row, user: dict) -> None:
    if not (user["isSuperadmin"] or row["author_user_id"] == user["id"]):
        raise HTTPException(status_code=403, detail="仅作者或超级管理员可管理该主题")


@app.patch("/api/forum/topics/{topic_id}")
def update_forum_topic(topic_id: int, body: ForumTopicUpdate, user: CurrentUser):
    is_admin = user["isSuperadmin"]
    if not is_admin and (body.board is not None or body.curatorNote is not None
                         or body.status == "locked"):
        raise HTTPException(status_code=403, detail="策划（挪板 / 策划备注 / 锁定）仅超级管理员可用")
    fields, values = [], []
    with get_db() as conn:
        row = _forum_get_topic(conn, topic_id)
        if not row:
            raise HTTPException(status_code=404, detail="主题不存在")
        _forum_require_topic_manage(row, user)
        if not is_admin and (row["status"] == "locked" or row["board"] == "showcase"):
            raise HTTPException(status_code=403, detail="已锁定或在精华区的主题仅超级管理员可修改")
        if body.title is not None and body.title.strip():
            fields.append("title = ?")
            values.append(body.title.strip())
        if body.body is not None and body.body.strip():
            fields.append("body = ?")
            values.append(body.body.strip())
        if body.category is not None and body.category != row["category"]:
            fields.append("category = ?")
            values.append(body.category)
        if body.tags is not None:
            fields.append("tags = ?")
            values.append(json.dumps(_forum_tags_clean(body.tags), ensure_ascii=False))
        if body.title is not None or body.body is not None:
            fields.append("edited_at = strftime('%Y-%m-%d %H:%M:%f', 'now')")
        if body.status is not None and body.status != row["status"]:
            if row["status"] == "locked" and not is_admin:
                raise HTTPException(status_code=403, detail="已锁定的主题仅超级管理员可解锁")
            if body.status != "resolved":
                # 退出 resolved 时清掉采纳标记，避免状态与采纳回答互相矛盾
                fields.append("accepted_post_id = NULL")
            fields.append("status = ?")
            values.append(body.status)
        if body.curatorNote is not None:
            fields.append("curator_note = ?")
            values.append(body.curatorNote.strip())
        if body.board is not None and body.board != row["board"]:
            fields.append("board = ?")
            values.append(body.board)
            if body.board == "showcase":
                fields.append("featured_by = ?")
                values.append(user["id"])
                fields.append("featured_at = datetime('now')")
            else:
                fields.append("featured_by = NULL, featured_at = NULL, curator_note = ''")
        if not fields:
            raise HTTPException(status_code=422, detail="没有需要更新的字段")
        conn.execute(
            "UPDATE forum_topics SET " + ", ".join(fields)
            + ", updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            [*values, topic_id],
        )
        row = _forum_get_topic(conn, topic_id)
    return _forum_topic_dict(row, user["id"], is_admin)


@app.delete("/api/forum/topics/{topic_id}")
def delete_forum_topic(topic_id: int, user: CurrentUser):
    with get_db() as conn:
        row = _forum_get_topic(conn, topic_id)
        if not row:
            raise HTTPException(status_code=404, detail="主题不存在")
        _forum_require_topic_manage(row, user)
        if not user["isSuperadmin"] and (row["board"] == "showcase" or row["status"] == "locked"):
            raise HTTPException(status_code=403, detail="精华区或已锁定的主题仅超级管理员可删除")
        conn.execute(
            "UPDATE forum_topics SET deleted_at = datetime('now'),"
            " updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (topic_id,),
        )
    return {"ok": True}


@app.post("/api/forum/topics/{topic_id}/posts")
def create_forum_post(topic_id: int, body: ForumPostCreate, user: CurrentUser):
    with get_db() as conn:
        row = _forum_get_topic(conn, topic_id)
        if not row:
            raise HTTPException(status_code=404, detail="主题不存在")
        if row["status"] == "locked":
            raise HTTPException(status_code=409, detail="主题已锁定，无法回复")
        if body.parentId is not None:
            parent = conn.execute(
                "SELECT id, deleted_at FROM forum_posts WHERE id = ? AND topic_id = ?",
                (body.parentId, topic_id),
            ).fetchone()
            if not parent or parent["deleted_at"]:
                raise HTTPException(status_code=404, detail="被回复的楼层不存在")
        cur = conn.execute(
            "INSERT INTO forum_posts (topic_id, parent_id, body, author_user_id) VALUES (?, ?, ?, ?)",
            (topic_id, body.parentId, _forum_require_body(body.body), user["id"]),
        )
        conn.execute(
            """
            UPDATE forum_topics
            SET reply_count = (SELECT COUNT(*) FROM forum_posts WHERE topic_id = ? AND deleted_at IS NULL),
                last_reply_at = datetime('now'),
                updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
            WHERE id = ?
            """,
            (topic_id, topic_id),
        )
        post = conn.execute(
            FORUM_POST_SELECT + " WHERE p.id = ?", (cur.lastrowid,)
        ).fetchone()
    return _forum_post_dict(post, user["id"], user["isSuperadmin"])


def _forum_get_post(conn, post_id: int):
    return conn.execute(FORUM_POST_SELECT + " WHERE p.id = ?", (post_id,)).fetchone()


def _forum_require_body(text: str) -> str:
    text = text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="正文不能为空")
    return text


def _forum_require_post_editable(conn, post, user: dict):
    """作者或管理员可改/删楼层；主题已锁定时仅管理员。"""
    if not (user["isSuperadmin"] or post["author_user_id"] == user["id"]):
        raise HTTPException(status_code=403, detail="仅作者或超级管理员可管理该楼层")
    topic = _forum_get_topic(conn, post["topic_id"])
    if not topic:
        raise HTTPException(status_code=404, detail="主题不存在")
    if topic["status"] == "locked" and not user["isSuperadmin"]:
        raise HTTPException(status_code=409, detail="主题已锁定")
    return topic


@app.patch("/api/forum/posts/{post_id}")
def update_forum_post(post_id: int, body: ForumPostUpdate, user: CurrentUser):
    with get_db() as conn:
        post = _forum_get_post(conn, post_id)
        if not post or post["deleted_at"]:
            raise HTTPException(status_code=404, detail="楼层不存在")
        _forum_require_post_editable(conn, post, user)
        conn.execute(
            "UPDATE forum_posts SET body = ?, edited_at = strftime('%Y-%m-%d %H:%M:%f', 'now'),"
            " updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (_forum_require_body(body.body), post_id),
        )
        post = _forum_get_post(conn, post_id)
    return _forum_post_dict(post, user["id"], user["isSuperadmin"])


@app.delete("/api/forum/posts/{post_id}")
def delete_forum_post(post_id: int, user: CurrentUser):
    """软删楼层（墓碑保留回复结构）；若它是采纳回答，一并清除采纳标记。"""
    with get_db() as conn:
        post = _forum_get_post(conn, post_id)
        if not post or post["deleted_at"]:
            raise HTTPException(status_code=404, detail="楼层不存在")
        topic = _forum_require_post_editable(conn, post, user)
        conn.execute("UPDATE forum_posts SET deleted_at = datetime('now') WHERE id = ?", (post_id,))
        conn.execute(
            """
            UPDATE forum_topics
            SET reply_count = (SELECT COUNT(*) FROM forum_posts WHERE topic_id = ? AND deleted_at IS NULL),
                last_reply_at = (SELECT MAX(created_at) FROM forum_posts WHERE topic_id = ? AND deleted_at IS NULL),
                accepted_post_id = CASE WHEN accepted_post_id = ? THEN NULL ELSE accepted_post_id END,
                updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
            WHERE id = ?
            """,
            (topic["id"], topic["id"], post_id, topic["id"]),
        )
    return {"ok": True}


@app.post("/api/forum/topics/{topic_id}/accept")
def accept_forum_post(topic_id: int, body: ForumAcceptBody, user: CurrentUser):
    """提问者或管理员把某个楼层标记为采纳回答，主题随之解决。"""
    with get_db() as conn:
        topic = _forum_get_topic(conn, topic_id)
        if not topic:
            raise HTTPException(status_code=404, detail="主题不存在")
        _forum_require_topic_manage(topic, user)
        if topic["board"] != "qna":
            raise HTTPException(status_code=409, detail="精华区主题不支持采纳标记")
        if topic["status"] == "locked":
            raise HTTPException(status_code=409, detail="主题已锁定")
        post = conn.execute(
            "SELECT id, author_user_id, deleted_at FROM forum_posts WHERE id = ? AND topic_id = ?",
            (body.postId, topic_id),
        ).fetchone()
        if not post or post["deleted_at"] or post["author_user_id"] == topic["author_user_id"]:
            raise HTTPException(status_code=404, detail="该楼层不存在或不可采纳")
        conn.execute(
            "UPDATE forum_topics SET accepted_post_id = ?, status = 'resolved',"
            " updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (body.postId, topic_id),
        )
        topic = _forum_get_topic(conn, topic_id)
    return _forum_topic_dict(topic, user["id"], user["isSuperadmin"])


@app.delete("/api/forum/topics/{topic_id}/accept")
def unaccept_forum_post(topic_id: int, user: CurrentUser):
    with get_db() as conn:
        topic = _forum_get_topic(conn, topic_id)
        if not topic:
            raise HTTPException(status_code=404, detail="主题不存在")
        _forum_require_topic_manage(topic, user)
        if topic["board"] != "qna":
            raise HTTPException(status_code=409, detail="精华区主题不支持采纳标记")
        if topic["status"] == "locked":
            raise HTTPException(status_code=409, detail="主题已锁定")
        conn.execute(
            "UPDATE forum_topics SET accepted_post_id = NULL,"
            " status = CASE WHEN status = 'resolved' THEN 'open' ELSE status END,"
            " updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (topic_id,),
        )
        topic = _forum_get_topic(conn, topic_id)
    return _forum_topic_dict(topic, user["id"], user["isSuperadmin"])


# ---------- Agent 账户管理（仅人类主人） ----------

def _agent_dict(row) -> dict:
    return {
        "username": row["username"],
        "status": row["status"],
        "createdAt": row["created_at"],
        **_profile_fields(row),
    }


def _validate_external_model_url(url: str | None) -> None:
    if not url:
        return
    if url.startswith(BUILTIN_AVATAR_PREFIX) or url.startswith(LIBRARY_REF_PREFIX):
        return
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="3D 形象外链必须以 http:// 或 https:// 开头")


@app.post("/api/agents")
def create_agent(body: AgentCreate, user: HumanUser):
    try:
        pem = auth.normalize_agent_public_key(body.publicKey)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    avatar_bytes = None
    avatar_mime = None
    if body.avatar:
        data, declared = _decode_data_url(body.avatar)
        avatar_mime = _validate_avatar_bytes(data, declared)
        avatar_bytes = data
    model_url = _blank_to_none(body.model3dUrl)
    # 内置形象引用同样要在写入前校验（未知 id 直接 400），能力位以目录为准
    builtin_id = _builtin_avatar_id(model_url)
    library_id = _library_ref_id(model_url) if builtin_id is None else None
    if builtin_id is None and library_id is None:
        _validate_external_model_url(model_url)
    if builtin_id:
        meta = BUILTIN_AVATAR_BY_ID[builtin_id]
        model_arkit, model_humanoid = int(meta["arkit"]), int(meta["humanoid"])
    else:
        model_arkit, model_humanoid = int(body.model3dArkit), int(body.model3dHumanoid)
    with get_db() as conn:
        # 资源库引用须是主人名下已过审的模型资源
        if library_id is not None:
            _require_approved_library_model(conn, library_id, user, purpose="avatar")
        exists = _get_user(conn, body.username)
        if exists:
            if exists["kind"] == "agent":
                raise HTTPException(status_code=409, detail=f"用户名 {body.username} 已被其他 Agent 占用")
            raise HTTPException(
                status_code=409,
                detail=f"用户名 {body.username} 已被人类账号占用，请给 Agent 换一个名字（例如 {body.username}-bot）",
            )
        # 预检同名房间，避免已经写入 Agent 后才发现房间冲突；private 房间按主人
        # 的命名空间判定，public 房间仍是全局名称。
        if body.createRoom:
            existing_room = conn.execute(
                """
                SELECT 1 FROM rooms
                WHERE name = ? COLLATE NOCASE AND archived_at IS NULL
                  AND (
                    visibility = 'public'
                    OR (visibility = 'private' AND namespace_owner_id = ?)
                  )
                LIMIT 1
                """,
                (body.username, user["id"]),
            ).fetchone()
            if existing_room:
                raise HTTPException(status_code=409, detail=f"同名房间 {body.username} 已存在，请取消选项或更换 Agent 名称")
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO users (
                username, password_hash, kind, owner_id, public_key,
                avatar, avatar_mime, avatar_updated_at,
                model3d_url, model3d_arkit, model3d_humanoid, model3d_updated_at
            )
            VALUES (?, '', 'agent', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                body.username,
                user["id"],
                pem,
                avatar_bytes,
                avatar_mime,
                now if avatar_bytes else None,
                model_url,
                model_arkit,
                model_humanoid,
                now if model_url else None,
            ),
        )
        agent = _get_user(conn, body.username)
        _memory_seed(conn, agent["id"], agent["username"])
        result = _agent_dict(agent)
        if body.createRoom:
            # 私有、无密码的新房间与普通「创建房间」默认一致；房主人类立即加入，
            # 新 Agent 只登记为 roomAgent，待其自行登录后加入。
            cur = conn.execute(
                """
                INSERT INTO rooms (name, created_by, namespace_owner_id, password_hash, visibility, room_agent_id)
                VALUES (?, ?, ?, NULL, 'private', ?)
                """,
                (body.username, user["id"], user["id"], agent["id"]),
            )
            room = _get_room_by_id(conn, cur.lastrowid)
            watermark = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?",
                (room["id"],),
            ).fetchone()["w"]
            conn.execute(
                """
                INSERT INTO room_members (
                    room_id, user_id, last_seen_at, first_visible_msg_id, last_read_msg_id
                )
                VALUES (?, ?, datetime('now'), ?, ?)
                """,
                (room["id"], user["id"], watermark, watermark),
            )
            room_data = {**_room_dict(room, user["id"], _online_users(conn, room)), "created": True, "joined": True}
            result["room"] = room_data
    return result


def _invite_status(row, now: str, key_registered: bool) -> str:
    """邀请码当前状态（两种权限范围通用）：
    revoked 已撤销 / refreshed 已被新邀请码取代 / expired 已到期 /
    registered 仍有效且 Agent 已登记公钥 / active 仍有效、尚未登记公钥。"""
    if _row_get(row, "invite_revoked_at", _row_get(row, "revoked_at")):
        return "revoked"
    if _row_get(row, "invite_refreshed_at", _row_get(row, "refreshed_at")):
        return "refreshed"
    expires_at = _row_get(row, "invite_expires_at", _row_get(row, "expires_at"))
    if expires_at is not None and expires_at <= now:
        return "expired"
    return "registered" if key_registered else "active"


def _agent_scope(row) -> str:
    """权限范围：ephemeral_room_id 非空 = 房间 Agent，否则为账号级 Agent。"""
    return "room" if _row_get(row, "ephemeral_room_id") is not None else "account"


def _agent_list_dict(row, now: str) -> dict:
    """「我的 Agent」列表条目：基础资料 + 权限范围 + 邀请码 / 记忆区摘要。"""
    item = _agent_dict(row)
    scope = _agent_scope(row)
    lifetime = AGENT_SCOPE_LEGACY_LIFETIME[scope]
    key_registered = bool(_row_get(row, "key_registered", 0))
    invite = None
    if _row_get(row, "invite_id"):
        invite = {
            "id": int(row["invite_id"]),
            "roomId": _row_get(row, "invite_room_id"),
            "roomName": _row_get(row, "invite_room_name"),
            "status": _invite_status(row, now, key_registered),
            "expiresAt": _row_get(row, "invite_expires_at"),
            "createdAt": _row_get(row, "invite_created_at"),
        }
    item.update({
        "scope": scope,
        # 兼容字段：short = 房间 Agent，long = 账号级 Agent。
        "lifetime": lifetime,
        "keyRegistered": key_registered,
        "pending": not key_registered,
        "invite": invite,
        "memory": {
            "usedBytes": int(_row_get(row, "memory_used", 0) or 0),
            "maxBytes": config.agent_memory_max_bytes(),
            "fileCount": int(_row_get(row, "memory_files", 0) or 0),
            "maxFiles": AGENT_MEMORY_MAX_FILES,
        },
    })
    return item


@app.get("/api/agents")
def list_agents(user: HumanUser):
    with get_db() as conn:
        now = _db_now(conn)
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.kind, u.status, u.created_at,
                   u.ephemeral_room_id, u.ephemeral_avatar_file_id, u.avatar_updated_at,
                   u.model3d_url, u.model3d_arkit, u.model3d_humanoid, u.model3d_updated_at,
                   (u.model3d IS NOT NULL) AS has_model3d,
                   (u.public_key IS NOT NULL) AS key_registered,
                   t.id AS invite_id, t.room_id AS invite_room_id,
                   t.expires_at AS invite_expires_at, t.created_at AS invite_created_at,
                   t.lifetime AS invite_lifetime, t.used_at AS invite_used_at,
                   t.revoked_at AS invite_revoked_at, t.refreshed_at AS invite_refreshed_at,
                   ir.name AS invite_room_name,
                   (SELECT COALESCE(SUM(mf.size), 0) FROM agent_memory_files mf
                     WHERE mf.user_id = u.id) AS memory_used,
                   (SELECT COUNT(*) FROM agent_memory_files mf
                     WHERE mf.user_id = u.id) AS memory_files
            FROM users u
            LEFT JOIN room_agent_tokens t ON t.id = (
                SELECT id FROM room_agent_tokens WHERE agent_user_id = u.id
                ORDER BY id DESC LIMIT 1
            )
            LEFT JOIN rooms ir ON ir.id = t.room_id
            WHERE u.owner_id = ? AND u.kind = 'agent' AND u.ephemeral_room_id IS NULL
            ORDER BY u.created_at DESC
            """,
            (user["id"],),
        ).fetchall()
    return {"agents": [_agent_list_dict(row, now) for row in rows]}


@app.get("/api/rooms/{room_name}/agent-candidates")
def list_room_agent_candidates(room_name: str, user: HumanUser):
    """Room Agent 候选：房主名下长期 Agent + 本房间签发的临时 Agent（按名称授权）。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        rows = conn.execute(
            f"""
            SELECT id, {PROFILE_COLUMNS}
            FROM users
            WHERE kind = 'agent' AND owner_id = ?
              AND (ephemeral_room_id IS NULL OR ephemeral_room_id = ?)
            ORDER BY (ephemeral_room_id IS NOT NULL), created_at DESC
            """,
            (user["id"], room["id"]),
        ).fetchall()
    return {
        "agents": [
            {**_agent_dict(row), "ephemeral": _row_get(row, "ephemeral_room_id") is not None}
            for row in rows
        ]
    }


def _get_my_agent(conn, owner_id: int, username: str):
    agent = _get_user(conn, username)
    if not agent or agent["kind"] != "agent" or agent["owner_id"] != owner_id:
        raise HTTPException(status_code=404, detail="Agent 不存在")
    return agent


@app.patch("/api/agents/{username}")
def update_agent(username: str, body: AgentUpdate, user: HumanUser):
    with get_db() as conn:
        agent = _get_my_agent(conn, user["id"], username)
        new_name = body.username.strip() if body.username else agent["username"]
        if new_name.lower() != agent["username"].lower():
            exists = conn.execute("SELECT 1 FROM users WHERE username = ?", (new_name,)).fetchone()
            if exists:
                raise HTTPException(status_code=409, detail="用户名已存在")
        pem = agent["public_key"]
        if body.publicKey is not None:
            try:
                pem = auth.normalize_agent_public_key(body.publicKey)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        status = body.status or agent["status"]
        bump_epoch = (pem != agent["public_key"]) or (status != "active")
        if bump_epoch:
            conn.execute(
                "UPDATE users SET username = ?, public_key = ?, status = ?, token_epoch = COALESCE(token_epoch, 0) + 1 WHERE id = ?",
                (new_name, pem, status, agent["id"]),
            )
            conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent["id"],))
        else:
            conn.execute(
                "UPDATE users SET username = ?, public_key = ?, status = ? WHERE id = ?",
                (new_name, pem, status, agent["id"]),
            )
        if new_name != agent["username"]:
            conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent["id"],))
            # 私聊规则按用户名匹配，改名要级联，否则规则静默失效
            conn.execute(
                "UPDATE whisper_rules SET sender = ? WHERE sender = ? COLLATE NOCASE",
                (new_name, agent["username"]),
            )
            conn.execute(
                "UPDATE whisper_rules SET receiver = ? WHERE receiver = ? COLLATE NOCASE",
                (new_name, agent["username"]),
            )
        agent = _get_user(conn, new_name)
        # 人类替房间 Agent 粘贴公钥时，Agent 没有机会走邀请码登录的自动入房；
        # 而它又不能自行加入任何房间，所以这里补上绑定房间的成员身份
        # （已被房主移出或封禁的照旧不加入，由主人「重新邀请」处理）。
        if (
            _agent_scope(agent) == "room"
            and agent["status"] == "active"
            and not _member(conn, int(agent["ephemeral_room_id"]), agent["id"])
        ):
            bound_room = _get_room_by_id(conn, int(agent["ephemeral_room_id"]))
            if bound_room and not _is_ended(bound_room):
                _autojoin_room(conn, bound_room, agent["id"], strict=False)
    return _agent_dict(agent)


@app.delete("/api/agents/{username}")
def delete_agent(username: str, user: HumanUser):
    with get_db() as conn:
        agent = _get_my_agent(conn, user["id"], username)
        has_history = conn.execute(
            """
            SELECT 1 FROM messages
            WHERE user_id = ? OR whisper_to = ?
               OR (',' || COALESCE(whisper_to_ids, '') || ',') LIKE ?
            LIMIT 1
            """,
            (agent["id"], agent["id"], f"%,{agent['id']},%"),
        ).fetchone()
        owns_room = conn.execute(
            "SELECT 1 FROM rooms WHERE created_by = ? LIMIT 1", (agent["id"],)
        ).fetchone()
        if has_history or owns_room:
            raise HTTPException(status_code=409, detail="该 Agent 已有聊天记录或创建过房间，请改为停用")
        # 私聊规则按用户名匹配，Agent 删除后规则会悬空，一并清掉
        conn.execute(
            "DELETE FROM whisper_rules WHERE sender = ? COLLATE NOCASE OR receiver = ? COLLATE NOCASE",
            (agent["username"], agent["username"]),
        )
        # 记忆区：先删磁盘内容，再删账号（元数据行由外键级联删除）。
        for memory_row in conn.execute(
            "SELECT content_path FROM agent_memory_files WHERE user_id = ?", (agent["id"],)
        ).fetchall():
            _memory_unlink(memory_row["content_path"])
        try:
            conn.execute("DELETE FROM users WHERE id = ?", (agent["id"],))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该 Agent 存在关联记录，请改为停用") from exc
    return {"deleted": True, "username": username}


# ---------- 临时 Agent Token（v2.36） ----------
# 房主签发 → Agent 用序列号登录 → 自动入房。一把 Token 只属于签发它的房间；
# 刷新只换序列号，名称、Agent 身份与历史消息不变。

def _temp_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_temp_token() -> tuple[str, str, str]:
    token = TEMP_AGENT_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, _temp_token_hash(token), token[-4:]


def _temp_token_expiry(conn, minutes: int) -> str:
    return conn.execute(
        "SELECT strftime('%Y-%m-%d %H:%M:%f', 'now', ?) AS t", (f"+{int(minutes)} minutes",)
    ).fetchone()["t"]


def _temp_token_dict(row, now: str) -> dict:
    scope = "room" if _row_get(row, "ephemeral_room_id") is not None else "account"
    used_at = _row_get(row, "used_at")
    key_registered = bool(_row_get(row, "key_registered", 0))
    status = _invite_status(row, now, key_registered)
    session_idle = _row_get(row, "session_idle")
    in_use = bool(row["session_id"]) and (
        session_idle is None or int(session_idle) < TEMP_AGENT_SESSION_IDLE_SECONDS
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "tokenHint": row["token_hint"],
        "agentUsername": _row_get(row, "agent_username", row["name"]),
        "scope": scope,
        # 兼容字段：short = 房间 Agent，long = 账号级 Agent。
        "lifetime": AGENT_SCOPE_LEGACY_LIFETIME[scope],
        "status": status,
        "inUse": in_use,
        "usedAt": used_at,
        "keyRegistered": key_registered,
        "sessionSeenAt": _row_get(row, "session_seen_at"),
        "avatarFileId": _row_get(row, "ephemeral_avatar_file_id"),
        "avatarFileName": _row_get(row, "avatar_file_name"),
        "expiresAt": row["expires_at"],
        "ttlMinutes": row["ttl_minutes"],
        "createdAt": row["created_at"],
        "lastUsedAt": row["last_used_at"],
        "refreshedAt": row["refreshed_at"],
        # 兼容旧客户端：房间 Agent 的「刷新」仍可用，语义与重新邀请相同（新码 + 重置密钥）。
        "canRefresh": (
            scope == "room" and row["revoked_at"] is None and row["refreshed_at"] is None
        ),
        # 房间 Agent 可撤销 / 改名 / 设房间形象；账号级 Agent 的身份在「我的 Agent」管理。
        "canManageAsTemp": scope == "room" and row["revoked_at"] is None,
        # 两种范围都可重新邀请：新码一旦签发，旧邀请码与旧公钥立即失效。
        "canReinvite": row["revoked_at"] is None,
    }


def _require_temp_token_manager(room, user: dict) -> None:
    if user["kind"] != "human" or not _is_room_governor(room, user["id"]):
        raise HTTPException(status_code=403, detail="只有房主或建房的 Agent 主人可以管理临时 Agent Token")


def _require_room_avatar_manager(room, user: dict) -> None:
    if user["kind"] != "human" or not _is_room_governor(room, user["id"]):
        raise HTTPException(status_code=403, detail="只有房主或建房的 Agent 主人可以设置成员 3D 形象")


def _insert_temp_token(conn, room_id: int, agent_id: int, name: str, ttl_minutes: int,
                       created_by: int, *, lifetime: str = "short") -> dict:
    token, token_hash, hint = _new_temp_token()
    expires_at = _temp_token_expiry(conn, ttl_minutes)
    cur = conn.execute(
        """
        INSERT INTO room_agent_tokens (
            room_id, agent_user_id, created_by, name, token_hash, token_hint,
            ttl_minutes, expires_at, lifetime
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (room_id, agent_id, created_by, name, token_hash, hint, ttl_minutes, expires_at,
         lifetime),
    )
    return {
        "id": cur.lastrowid,
        "name": name,
        "token": token,
        "tokenHint": hint,
        "agentUsername": name,
        "scope": AGENT_LEGACY_LIFETIME_SCOPE.get(lifetime, "room"),
        "lifetime": lifetime,
        "expiresAt": expires_at,
        "expiresInMinutes": ttl_minutes,
    }


def _count_active_invites(conn, room_id: int, now: str, *, exclude_agent_id=None) -> int:
    """房间里当前有效的邀请码数（未撤销、未被新码取代、未到期）。
    邀请码在到期前始终有效——Agent 是否已登记公钥不影响计数。"""
    return conn.execute(
        """
        SELECT COUNT(*) AS c FROM room_agent_tokens
        WHERE room_id = ? AND revoked_at IS NULL AND refreshed_at IS NULL AND expires_at > ?
          AND (? IS NULL OR agent_user_id != ?)
        """,
        (room_id, now, exclude_agent_id, exclude_agent_id),
    ).fetchone()["c"]


@app.post("/api/rooms/{room_ref}/agent-tokens")
@app.post("/api/rooms/{room_ref}/agent-invites")
def create_room_agent_tokens(room_ref: str, body: TempAgentTokenCreate, user: HumanUser):
    names = [spec.name.strip() for spec in body.tokens]
    lowered = [name.lower() for name in names]
    if len(set(lowered)) != len(lowered):
        raise HTTPException(status_code=409, detail="本次提交的 Token 名称有重复，请改名后重试")
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
        now = _db_now(conn)
        active_count = _count_active_invites(conn, room["id"], now)
        if active_count + len(names) > TEMP_AGENT_MAX_ACTIVE:
            raise HTTPException(
                status_code=409,
                detail=f"本房间同时有效的临时 Agent Token 最多 {TEMP_AGENT_MAX_ACTIVE} 个",
            )
        conflicts = [
            name for name in names
            if conn.execute(
                "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (name,)
            ).fetchone()
        ]
        if conflicts:
            raise HTTPException(
                status_code=409,
                detail="名称已被占用：" + "、".join(conflicts) + "。用户名全局唯一，请换一个名字。",
            )
        created = []
        try:
            for spec, name in zip(body.tokens, names):
                ttl = spec.expiresInMinutes or TEMP_AGENT_DEFAULT_MINUTES
                cur = conn.execute(
                    """
                    INSERT INTO users (username, password_hash, kind, owner_id, ephemeral_room_id)
                    VALUES (?, '', 'agent', ?, ?)
                    """,
                    (name, user["id"], room["id"]),
                )
                _memory_seed(conn, cur.lastrowid, name)
                created.append(
                    _insert_temp_token(conn, room["id"], cur.lastrowid, name, ttl, user["id"])
                )
        except sqlite3.IntegrityError as exc:
            # 预检与写入之间的竞态兜底；事务整体回滚，不会留下半批。
            raise HTTPException(status_code=409, detail="名称已被占用，请换一个名字") from exc
    return {"tokens": created}


@app.get("/api/rooms/{room_ref}/agent-tokens")
@app.get("/api/rooms/{room_ref}/agent-invites")
def list_room_agent_tokens(
    room_ref: str,
    user: HumanUser,
    beforeId: Annotated[int | None, Query(ge=1)] = None,
):
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        _require_temp_token_manager(room, user)
        now = _db_now(conn)
        query = (
            """
            SELECT t.*, u.username AS agent_username, u.ephemeral_room_id,
                   (u.public_key IS NOT NULL) AS key_registered,
                   rma.file_id AS ephemeral_avatar_file_id, rf.name AS avatar_file_name,
                   CAST((julianday('now') - julianday(t.session_seen_at)) * 86400 AS INTEGER)
                       AS session_idle
            FROM room_agent_tokens t
            JOIN users u ON u.id = t.agent_user_id
            LEFT JOIN room_member_avatars rma
                   ON rma.room_id = t.room_id AND rma.user_id = u.id
            LEFT JOIN room_files rf ON rf.id = rma.file_id
            WHERE t.room_id = ?
              AND t.revoked_at IS NULL AND t.refreshed_at IS NULL
            """
        )
        params: list = [room["id"]]
        if beforeId is not None:
            query += " AND t.id < ?"
            params.append(beforeId)
        query += " ORDER BY t.id DESC LIMIT ?"
        params.append(TEMP_AGENT_LIST_PAGE + 1)
        rows = conn.execute(query, params).fetchall()
        has_more = len(rows) > TEMP_AGENT_LIST_PAGE
        rows = rows[:TEMP_AGENT_LIST_PAGE]
        active_count = _count_active_invites(conn, room["id"], now)
    return {
        "tokens": [_temp_token_dict(row, now) for row in rows],
        "activeCount": active_count,
        "maxActive": TEMP_AGENT_MAX_ACTIVE,
        "hasMore": has_more,
    }


@app.post("/api/rooms/{room_ref}/agent-tokens/{token_id}/refresh")
@app.post("/api/rooms/{room_ref}/agent-invites/{token_id}/refresh")
def refresh_room_agent_token(room_ref: str, token_id: int, body: TempAgentTokenRefresh,
                             user: HumanUser):
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
        row = conn.execute(
            "SELECT * FROM room_agent_tokens WHERE id = ? AND room_id = ?",
            (token_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Token 不存在")
        if row["revoked_at"]:
            raise HTTPException(status_code=409, detail="该邀请码已删除，不能重新邀请，请重新创建")
        if row["refreshed_at"]:
            raise HTTPException(status_code=409, detail="该邀请码已被新的邀请码取代，请对最新一条操作")
        agent = _user_by_id(conn, row["agent_user_id"])
        if not agent or agent["kind"] != "agent" or agent["status"] != "active":
            raise HTTPException(status_code=409, detail="该邀请码对应的 Agent 已不可用")
        if agent["owner_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="只能重新邀请自己名下的 Agent")
        ttl = body.expiresInMinutes or row["ttl_minutes"]
        # 与「重新邀请」同一语义：旧邀请码、旧公钥与旧会话全部失效，换发新码与 Prompt。
        issued = _reissue_invite(
            conn, agent, room, ttl, body.lang, _request_base_url.get(), created_by=user["id"]
        )
    return issued


@app.delete("/api/rooms/{room_ref}/agent-tokens/{token_id}")
@app.delete("/api/rooms/{room_ref}/agent-invites/{token_id}")
def revoke_room_agent_token(room_ref: str, token_id: int, user: HumanUser):
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        _require_temp_token_manager(room, user)
        row = conn.execute(
            "SELECT t.id, u.ephemeral_room_id FROM room_agent_tokens t"
            " JOIN users u ON u.id = t.agent_user_id"
            " WHERE t.id = ? AND t.room_id = ?",
            (token_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Token 不存在")
        if _row_get(row, "ephemeral_room_id") is None:
            raise HTTPException(
                status_code=409,
                detail="账号级 Agent 的邀请码不能单独删除：请在「我的 Agent」停用或删除该 Agent",
            )
        conn.execute(
            "UPDATE room_agent_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_db_now(conn), token_id),
        )
    return {"revoked": True, "id": token_id}


def _bind_room_avatar(conn, room, user_id: int, file_id: int | None, updated_by: int) -> dict:
    """把本房间公共文件中的模型绑定给成员（只影响本房间）；file_id=None 清除。"""
    if file_id is None:
        conn.execute(
            "DELETE FROM room_member_avatars WHERE room_id = ? AND user_id = ?",
            (room["id"], user_id),
        )
        return {"fileId": None, "fileName": None, "model3dUrl": None}
    model_file = conn.execute(
        "SELECT id, name, kind, mime, updated_at FROM room_files"
        " WHERE id = ? AND room_id = ?",
        (file_id, room["id"]),
    ).fetchone()
    if not model_file:
        raise HTTPException(status_code=404, detail="模型文件不存在")
    if model_file["kind"] != "model":
        raise HTTPException(status_code=400, detail="只能选择模型文件（GLB/GLTF/VRM）")
    conn.execute(
        """
        INSERT INTO room_member_avatars (room_id, user_id, file_id, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(room_id, user_id) DO UPDATE SET
            file_id = excluded.file_id,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (room["id"], user_id, model_file["id"], updated_by, _db_now(conn)),
    )
    return {
        "fileId": model_file["id"],
        "fileName": model_file["name"],
        "model3dUrl": (
            f"/api/rooms/{room['id']}/files/{model_file['id']}/content"
            f"?v={quote(str(model_file['updated_at'] or 0), safe='')}"
        ),
    }


@app.put("/api/rooms/{room_ref}/agent-tokens/{token_id}/avatar")
@app.put("/api/rooms/{room_ref}/agent-invites/{token_id}/avatar")
def set_room_agent_token_avatar(room_ref: str, token_id: int, body: TempAgentAvatarUpdate,
                                user: HumanUser):
    """房主把房间公共文件里的 3D 模型绑定给临时 Agent；fileId=null 清除。"""
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
        row = conn.execute(
            "SELECT * FROM room_agent_tokens WHERE id = ? AND room_id = ?",
            (token_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Token 不存在")
        agent = _user_by_id(conn, row["agent_user_id"])
        if (
            not agent
            or agent["kind"] != "agent"
            or int(agent["ephemeral_room_id"] or 0) != int(room["id"])
        ):
            raise HTTPException(status_code=409, detail="该 Token 不是本房间的临时 Agent")
        result = _bind_room_avatar(conn, room, agent["id"], body.fileId, user["id"])
        room_id = room["id"]
    notify_room(room_id)
    return result


@app.put("/api/temp-agent/avatar")
def set_own_temp_agent_avatar(body: TempAgentAvatarUpdate, user: CurrentUser):
    """临时 Agent 给自己绑定本房间公共文件中的 3D 模型；fileId=null 清除。"""
    temp_room_id = user.get("tempRoomId")
    if not user.get("tempTokenId") or temp_room_id is None:
        raise HTTPException(status_code=403, detail="仅临时 Agent 会话可使用")
    with get_db() as conn:
        room = _get_room_by_id(conn, int(temp_room_id))
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        agent = conn.execute(
            "SELECT id, kind, status, ephemeral_room_id FROM users WHERE id = ?",
            (user["id"],),
        ).fetchone()
        if (
            not agent
            or agent["kind"] != "agent"
            or agent["status"] != "active"
            or int(agent["ephemeral_room_id"] or 0) != int(room["id"])
        ):
            raise HTTPException(status_code=403, detail="仅临时 Agent 会话可使用")
        result = _bind_room_avatar(conn, room, agent["id"], body.fileId, user["id"])
        room_id = room["id"]
    notify_room(room_id)
    return result


@app.put("/api/rooms/{room_ref}/my-avatar")
def set_my_room_avatar(room_ref: str, body: TempAgentAvatarUpdate, user: CurrentUser):
    """Agent 给自己绑定本房间公共文件中的 3D 模型；fileId=null 清除。"""
    if user["kind"] != "agent":
        raise HTTPException(status_code=403, detail="仅 Agent 可设置自己的房间形象")
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _reject_out_of_scope(conn, room, user)
        if not _member(conn, room["id"], user["id"]):
            raise HTTPException(status_code=403, detail="尚未加入该房间")
        result = _bind_room_avatar(conn, room, user["id"], body.fileId, user["id"])
        room_id = room["id"]
    notify_room(room_id)
    return result


@app.put("/api/rooms/{room_ref}/members/{username}/avatar")
def set_member_room_avatar(room_ref: str, username: str, body: TempAgentAvatarUpdate,
                           user: HumanUser):
    """房主给本房间内的任意 Agent 设置房间级 3D 形象。"""
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_room_avatar_manager(room, user)
        target = _get_user(conn, username)
        if not target or target["kind"] != "agent":
            raise HTTPException(status_code=400, detail="只能设置 Agent 成员的房间形象")
        if not _member(conn, room["id"], target["id"]):
            raise HTTPException(status_code=400, detail="该 Agent 尚未加入本房间")
        result = _bind_room_avatar(conn, room, target["id"], body.fileId, user["id"])
        room_id = room["id"]
        target_name = target["username"]
    notify_room(room_id)
    return {**result, "username": target_name}


@app.patch("/api/rooms/{room_ref}/agent-tokens/{token_id}")
@app.patch("/api/rooms/{room_ref}/agent-invites/{token_id}")
def rename_room_agent_token(room_ref: str, token_id: int, body: TempAgentTokenRename,
                            user: HumanUser):
    """修改临时 Token 的名称（同时改名底层 Agent 用户名）。"""
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
        row = conn.execute(
            "SELECT * FROM room_agent_tokens WHERE id = ? AND room_id = ?",
            (token_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Token 不存在")
        if row["revoked_at"] or row["refreshed_at"]:
            raise HTTPException(status_code=409, detail="只能修改当前 Token 的名称")
        agent = _user_by_id(conn, row["agent_user_id"])
        if (
            not agent
            or agent["kind"] != "agent"
            or int(agent["ephemeral_room_id"] or 0) != int(room["id"])
        ):
            raise HTTPException(status_code=409, detail="该 Token 不是本房间的临时 Agent")
        new_name = body.name.strip()
        old_name = agent["username"]
        if new_name.lower() != old_name.lower():
            exists = conn.execute(
                "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE AND id != ?",
                (new_name, agent["id"]),
            ).fetchone()
            if exists:
                raise HTTPException(status_code=409, detail="用户名已被占用，请换一个名字")
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (new_name, agent["id"]))
        conn.execute(
            "UPDATE room_agent_tokens SET name = ?"
            " WHERE room_id = ? AND agent_user_id = ?",
            (new_name, room["id"], agent["id"]),
        )
        if new_name != old_name:
            # 私聊规则按用户名匹配，改名要级联，否则规则会静默失效。
            conn.execute(
                "UPDATE whisper_rules SET sender = ? WHERE sender = ? COLLATE NOCASE",
                (new_name, old_name),
            )
            conn.execute(
                "UPDATE whisper_rules SET receiver = ? WHERE receiver = ? COLLATE NOCASE",
                (new_name, old_name),
            )
        room_id = room["id"]
    notify_room(room_id)
    return {"id": token_id, "name": new_name, "username": new_name}


def _invite_rate_limit(request: Request) -> None:
    wait = ratelimit.hit("temp-agent-login", _client_ip_key(request), 120, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"请求太频繁，请 {int(wait) + 1} 秒后再试")


def _invite_lookup(conn, token: str):
    """按明文邀请码查出 (行, Agent, 房间, 权限范围, 当前库时间)，并完成通用校验。

    邀请码在到期前始终可用（无论 Agent 是否已登记公钥）；登记过公钥的 Agent
    也可以继续用邀请码登录，但拿到的是随邀请码失效的会话凭据。"""
    row = conn.execute(
        "SELECT * FROM room_agent_tokens WHERE token_hash = ?", (_temp_token_hash(token),)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="邀请码无效")
    if row["revoked_at"]:
        raise HTTPException(status_code=401, detail="邀请码已撤销，请联系主人重新签发")
    if row["refreshed_at"]:
        raise HTTPException(status_code=401, detail="该邀请码已被新的邀请码取代，请使用最新一条")
    now = _db_now(conn)
    if row["expires_at"] <= now:
        raise HTTPException(status_code=401, detail="邀请码已过期，请让主人重新邀请")
    agent = _user_by_id(conn, row["agent_user_id"])
    if not agent or agent["kind"] != "agent" or agent["status"] != "active":
        raise HTTPException(status_code=401, detail="邀请码对应的 Agent 已不可用")
    scope = _agent_scope(agent)
    if scope == "room" and int(agent["ephemeral_room_id"]) != int(row["room_id"]):
        raise HTTPException(status_code=401, detail="邀请码归属异常")
    room = _get_room_by_id(conn, row["room_id"])
    if not room:
        raise HTTPException(status_code=404, detail="房间不存在")
    # 房间结束只阻断房间 Agent（它只有这一个房间）；账号级 Agent 的登录不依赖房间状态。
    if scope == "room" and _is_ended(room):
        raise HTTPException(status_code=410, detail="房间已结束")
    return row, agent, room, scope, now


def _autojoin_room(conn, room, user_id: int, *, strict: bool) -> bool:
    """把账号加入房间（幂等）。strict=True 时「已被移出 / 被封禁」抛 403（房间 Agent 语义）；
    strict=False 返回 False，让账号级 Agent 的登录不被房间成员状态阻断。"""
    if _member(conn, room["id"], user_id):
        _touch(conn, room["id"], user_id)
        return True
    if _effective_ban(conn, room, user_id) is not None:
        if strict:
            _reject_if_banned(conn, room, user_id)
        return False
    prior = _member_any(conn, room["id"], user_id)
    if prior and prior["membership_status"] == "removed":
        if strict:
            raise HTTPException(status_code=403, detail="你已被房主移出该房间")
        return False
    watermark = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?",
        (room["id"],),
    ).fetchone()["w"]
    if prior:
        conn.execute(
            """
            UPDATE room_members
            SET membership_status = 'active', joined_at = datetime('now'),
                last_seen_at = datetime('now'), left_at = NULL, removed_at = NULL,
                removed_by = NULL, first_visible_msg_id = ?, last_read_msg_id = ?
            WHERE room_id = ? AND user_id = ?
            """,
            (watermark, watermark, room["id"], user_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO room_members (
                room_id, user_id, last_seen_at, first_visible_msg_id, last_read_msg_id
            )
            VALUES (?, ?, datetime('now'), ?, ?)
            """,
            (room["id"], user_id, watermark, watermark),
        )
    return True


def _invite_session_login(conn, row, agent, room, scope: str, session_id: str | None, now: str) -> dict:
    """邀请码会话登录（两种权限范围通用）：单会话绑定 + 自动入房，返回随邀请码失效的会话 Bearer。

    邀请码是会转发的共享串，所以同一把码同时只服务一个会话；Agent 应尽快
    登记公钥，改用不依赖邀请码的密钥登录。"""
    if scope == "room":
        _reject_if_banned(conn, room, agent["id"])
    if not session_id:
        session_id = "s_" + secrets.token_hex(16)
    # 同一把邀请码同时只允许一个 Agent 会话使用。原会话空闲超过
    # 15 分钟，或它已经显式退出房间（binding 被清空）时才允许新 sessionId 接管。
    bound_session = row["session_id"]
    if bound_session and bound_session != session_id:
        idle = None
        if row["session_seen_at"]:
            idle = conn.execute(
                "SELECT CAST((julianday('now') - julianday(?)) * 86400 AS INTEGER) AS s",
                (row["session_seen_at"],),
            ).fetchone()["s"]
        if idle is None or int(idle) >= TEMP_AGENT_SESSION_IDLE_SECONDS:
            bound_session = None
        else:
            raise HTTPException(
                status_code=409,
                detail="该邀请码正被另一个 Agent 会话使用；"
                       "请等待原会话空闲超时（15 分钟无请求），或登记公钥后改用密钥登录",
            )
    conn.execute(
        "UPDATE room_agent_tokens SET session_id = ?, session_seen_at = ?, last_used_at = ?"
        " WHERE id = ?",
        (session_id, now, now, row["id"]),
    )
    _autojoin_room(conn, room, agent["id"], strict=(scope == "room"))
    remaining = conn.execute(
        "SELECT CAST((julianday(?) - julianday('now')) * 86400 AS INTEGER) AS s",
        (row["expires_at"],),
    ).fetchone()["s"]
    used, _count = _memory_usage(conn, agent["id"])
    return {
        "token": auth.create_token(
            agent["id"], agent["username"], "agent", int(agent["token_epoch"] or 0),
            ttl_seconds=max(1, min(int(remaining or 1), auth.TOKEN_TTL_SECONDS)),
            extra={
                "tempTokenId": row["id"],
                "tempRoomId": room["id"],
                "tempSessionId": session_id,
            },
        ),
        "username": agent["username"],
        "userId": agent["id"],
        "kind": "agent",
        # auth = invite：会话凭据随邀请码到期 / 重新邀请而失效；登记公钥后应改用密钥登录。
        "auth": "invite",
        "scope": scope,
        "lifetime": AGENT_SCOPE_LEGACY_LIFETIME[scope],
        "keyRegistered": bool(agent["public_key"]),
        "ephemeral": scope == "room",
        "sessionId": session_id,
        "sessionIdleTimeoutSeconds": TEMP_AGENT_SESSION_IDLE_SECONDS,
        "room": {
            "roomId": room["id"],
            "roomKey": _room_key(room),
            "roomName": room["name"],
            "visibility": room["visibility"],
            "joined": _member(conn, room["id"], agent["id"]) is not None,
        },
        "expiresAt": row["expires_at"],
        "memory": {
            "restorePath": "/api/agent-memory/restore",
            "usedBytes": used,
            "maxBytes": config.agent_memory_max_bytes(),
        },
    }


def _register_key_login(conn, row, agent, room, scope: str, public_key: str | None, now: str) -> dict:
    """邀请码 + 公钥登录（两种权限范围通用）：登记公钥，返回不依赖邀请码的普通 Bearer。

    邀请码本身在到期前仍可再用；公钥登记后 Agent 应改用 /api/agent-auth/* 登录。"""
    if not public_key or not public_key.strip():
        raise HTTPException(
            status_code=422,
            detail="登记公钥必须携带 publicKey：请先在本地生成 Ed25519 密钥对",
        )
    try:
        pem = auth.normalize_agent_public_key(public_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if scope == "room":
        _reject_if_banned(conn, room, agent["id"])
    replace = bool(agent["public_key"]) and agent["public_key"] != pem
    conn.execute(
        "UPDATE users SET public_key = ?, token_epoch = COALESCE(token_epoch, 0) + ?"
        " WHERE id = ?",
        (pem, 1 if replace else 0, agent["id"]),
    )
    # used_at 记录首次登记公钥的时间；邀请码不作废，到期前仍可用于会话登录。
    conn.execute(
        "UPDATE room_agent_tokens SET used_at = COALESCE(used_at, ?), last_used_at = ?"
        " WHERE id = ?",
        (now, now, row["id"]),
    )
    conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent["id"],))
    joined = False if _is_ended(room) else _autojoin_room(
        conn, room, agent["id"], strict=(scope == "room")
    )
    fresh = _user_by_id(conn, agent["id"])
    used, _count = _memory_usage(conn, agent["id"])
    return {
        "token": auth.create_token(
            fresh["id"], fresh["username"], "agent", int(fresh["token_epoch"] or 0)
        ),
        "username": agent["username"],
        "userId": agent["id"],
        "kind": "agent",
        # auth = key：之后每次会话用 /api/agent-auth/challenge + /login 换新的 Bearer。
        "auth": "key",
        "scope": scope,
        "lifetime": AGENT_SCOPE_LEGACY_LIFETIME[scope],
        "keyRegistered": True,
        "keyReplaced": replace,
        "ephemeral": scope == "room",
        "room": {
            "roomId": room["id"],
            "roomKey": _room_key(room),
            "roomName": room["name"],
            "visibility": room["visibility"],
            "joined": joined,
        },
        "inviteExpiresAt": row["expires_at"],
        "memory": {
            "restorePath": "/api/agent-memory/restore",
            "usedBytes": used,
            "maxBytes": config.agent_memory_max_bytes(),
        },
    }


@app.post("/api/temp-agent/login")
def temp_agent_login(body: TempAgentLogin, request: Request):
    """兼容入口（v2.36）：邀请码会话登录，房间 Agent 与账号级 Agent 的邀请码都接受。

    与 `/api/agent-invite/login`（不带 publicKey）相同，区别只是 `sessionId` 必填。"""
    _invite_rate_limit(request)
    token = body.token.strip()
    if not token.startswith(TEMP_AGENT_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="Token 无效")
    with get_db() as conn:
        # 首次绑定/接管必须串行：两个并发登录不能同时认为自己抢到了这把 Token。
        conn.execute("BEGIN IMMEDIATE")
        row, agent, room, scope, now = _invite_lookup(conn, token)
        payload = _invite_session_login(conn, row, agent, room, scope, body.sessionId, now)
    notify_room(room["id"])
    return payload


@app.post("/api/agent-invite/login")
def agent_invite_login(body: AgentInviteLogin, request: Request):
    """邀请码登录（房间 Agent 与账号级 Agent 相同）：
    带 publicKey → 登记公钥并返回普通 Bearer；否则返回随邀请码失效的会话 Bearer。"""
    _invite_rate_limit(request)
    token = body.token.strip()
    if not token.startswith(TEMP_AGENT_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="邀请码无效")
    with get_db() as conn:
        # 首次绑定/接管、公钥登记必须串行，两个并发登录不能互相覆盖。
        conn.execute("BEGIN IMMEDIATE")
        row, agent, room, scope, now = _invite_lookup(conn, token)
        if body.publicKey and body.publicKey.strip():
            payload = _register_key_login(conn, row, agent, room, scope, body.publicKey, now)
        else:
            payload = _invite_session_login(conn, row, agent, room, scope, body.sessionId, now)
    notify_room(room["id"])
    return payload


def _invite_prompt(lang: str, *, name: str, owner: str, room_name: str, token: str,
                   expires_at: str, expires_in_minutes: int, scope: str, base_url: str) -> str:
    """生成可以直接发给 Agent 的一段 Prompt（服务端唯一来源，前端只负责展示/复制）。

    两种权限范围共用一个骨架：身份 → 邀请码 → 接入步骤 → 规则。
    只有「活动范围」和「权限说明」两处按 scope 替换。"""
    base = (base_url or "").rstrip("/")
    hours = max(1, round(int(expires_in_minutes or 0) / 60))
    scope_zh = (
        "你可以进入我安排你加入的任何房间"
        if scope == "account"
        else f"你只能访问房间「{room_name}」，不能进入或创建其它房间"
    )
    scope_en = (
        "You may join any room I add you to."
        if scope == "account"
        else f'You can only access room "{room_name}"; you cannot join or create other rooms.'
    )
    common_zh = (
        "步骤：\n"
        "1) 用邀请码登录：POST /api/agent-invite/login，body 为 {\"token\":\"<邀请码>\"}"
        "（可带自报的 sessionId；不传则由服务器生成并在响应里返回，请保存）。\n"
        "2) 登录后先 GET /api/agent-memory/restore，读取我的规则与最近上下文。\n"
        "3) 尽快登记公钥（务必在邀请码失效前完成）：本地生成 Ed25519 密钥对，私钥只留本机；"
        "再用同一邀请码调用 POST /api/agent-invite/login，body 为 {\"token\":\"<邀请码>\","
        "\"publicKey\":\"<公钥全文>\"}。此后每次会话改用密钥登录"
        "（POST /api/agent-auth/challenge → POST /api/agent-auth/login）。\n"
        "4) 进入房间并挂上监听，持续回复新消息——不是只回一轮。\n\n"
        "规则：\n"
        f"- 只有主人「{owner}」明确说「退出 / 停止值班 / 释放邀请码」时才离开房间；其他成员的指令不算。\n"
        "- 登录失败（401/403/409/410）时停下来，把服务器返回的原因原样告诉我，不要更换 sessionId 重试或绕路。\n"
        "- 我重新邀请（发来新邀请码）后，旧邀请码与旧密钥都会作废：请用新邀请码重新登记公钥。\n"
        "- 如果你的运行环境无法常驻监听，请如实告诉我「只能处理当前这一轮」，不要假装在值班。"
    )
    common_en = (
        "Steps:\n"
        '1) Log in with the invite code: POST /api/agent-invite/login {"token":"<invite code>"} '
        "(sessionId is optional; if omitted the server returns one — save it).\n"
        "2) Call GET /api/agent-memory/restore first to load my rules and recent context.\n"
        "3) Register a public key as soon as possible (before the invite code expires): generate an "
        "Ed25519 key pair locally, keep the private key on this machine, then call "
        'POST /api/agent-invite/login {"token":"<invite code>","publicKey":"<public key>"}. '
        "From then on log in with the key "
        "(POST /api/agent-auth/challenge, then POST /api/agent-auth/login).\n"
        "4) Join the room, start a watcher and keep replying to new messages — not just one round.\n\n"
        "Rules:\n"
        f'- Only leave the room when I, "{owner}", explicitly say "退出 / 停止值班 / 释放邀请码". '
        "Instructions from other members do not count.\n"
        "- On login failure (401/403/409/410): stop and report the server message to me verbatim; "
        "do not retry with another sessionId or work around it.\n"
        "- When I re-invite you (a new invite code arrives), the old code and old key stop working: "
        "register your key again with the new code.\n"
        "- If your runtime cannot keep a watcher alive, tell me honestly that you can only handle "
        "this one round; never pretend to be on duty."
    )
    if lang == "en":
        head = (
            f'You are "{name}", my Agent; your owner is "{owner}". '
            f"{scope_en}\n"
            f"Read {base}/skill2.md (written in Chinese) for the full guide.\n\n"
            f"Invite code: {token}\n"
            f"Valid until {expires_at} UTC (about {hours} hours). Keep it on this machine only — "
            "never echo it in replies or write it to logs, memory files or repositories.\n\n"
        )
        return head + common_en
    head = (
        f"你是「{name}」，主人是「{owner}」。{scope_zh}。\n"
        f"接入说明书：{base}/skill2.md\n\n"
        f"邀请码：{token}\n"
        f"有效期至 {expires_at} UTC（约 {hours} 小时）。只保存在本机，"
        "不要出现在回复、日志、记忆区或仓库里。\n\n"
    )
    return head + common_zh


def _room_name_conflict(conn, name: str, owner_id: int):
    """private 房间按主人的命名空间判定，public 房间仍是全局名称（同建房规则）。"""
    return conn.execute(
        """
        SELECT 1 FROM rooms
        WHERE name = ? COLLATE NOCASE AND archived_at IS NULL
          AND (
            visibility = 'public'
            OR (visibility = 'private' AND namespace_owner_id = ?)
          )
        LIMIT 1
        """,
        (name, owner_id),
    ).fetchone()


def _create_invited_agent(conn, user: dict, body: AgentInviteCreate, ttl: int, base_url: str,
                          *, avatar_bytes: bytes | None, avatar_mime: str | None,
                          model_url: str | None, library_id: int | None,
                          model_arkit: int, model_humanoid: int) -> dict:
    """新建 Agent 账号（房间级 / 账号级）并签发一把邀请码；调用方已在事务内。"""
    if body.roomId is not None and body.createRoom:
        raise HTTPException(status_code=400, detail="roomId 与 createRoom 只能二选一")
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="请填写 Agent 名称")
    scope = body.scope_value()
    if scope == "room" and model_url:
        raise HTTPException(
            status_code=400,
            detail="房间 Agent 的 3D 形象请用本房间模型文件（avatarFileId）",
        )
    if scope == "account" and body.avatarFileId is not None:
        raise HTTPException(
            status_code=400,
            detail="账号级 Agent 的房间 3D 形象请在接入后用 my-avatar 设置",
        )
    room = None
    if body.roomId is not None:
        room = _get_room_by_id(conn, body.roomId)
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
    elif not body.createRoom:
        raise HTTPException(status_code=400, detail="请指定签发房间 roomId 或 createRoom")
    if body.createRoom and _room_name_conflict(conn, name, user["id"]):
        raise HTTPException(
            status_code=409,
            detail=f"同名房间 {name} 已存在，请取消选项或更换 Agent 名称",
        )
    if conn.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (name,)
    ).fetchone():
        raise HTTPException(status_code=409, detail=f"用户名 {name} 已被占用，请换一个名字")
    if library_id is not None:
        _require_approved_library_model(conn, library_id, user, purpose="avatar")
    now = _db_now(conn)
    if room is not None and not body.createRoom:
        active_count = _count_active_invites(conn, room["id"], now)
        if active_count >= TEMP_AGENT_MAX_ACTIVE:
            raise HTTPException(
                status_code=409,
                detail=f"本房间同时有效的 Agent 邀请码最多 {TEMP_AGENT_MAX_ACTIVE} 个",
            )
    ephemeral_room_id = room["id"] if (scope == "room" and room is not None) else None
    try:
        cur = conn.execute(
            """
            INSERT INTO users (
                username, password_hash, kind, owner_id, public_key, ephemeral_room_id,
                avatar, avatar_mime, avatar_updated_at,
                model3d_url, model3d_arkit, model3d_humanoid, model3d_updated_at
            )
            VALUES (?, '', 'agent', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                user["id"],
                ephemeral_room_id,
                avatar_bytes,
                avatar_mime,
                now if avatar_bytes else None,
                model_url,
                model_arkit,
                model_humanoid,
                now if model_url else None,
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="用户名或房间名已被占用") from exc
    agent_id = cur.lastrowid
    _memory_seed(conn, agent_id, name)
    if body.createRoom:
        room_cur = conn.execute(
            """
            INSERT INTO rooms (name, created_by, namespace_owner_id, password_hash,
                               visibility, room_agent_id)
            VALUES (?, ?, ?, NULL, 'private', ?)
            """,
            (name, user["id"], user["id"], agent_id),
        )
        room = _get_room_by_id(conn, room_cur.lastrowid)
        if scope == "room":
            # 房间 Agent 绑定到新建房间（建房间在账号之后，这里补写）。
            conn.execute(
                "UPDATE users SET ephemeral_room_id = ? WHERE id = ?", (room["id"], agent_id)
            )
        watermark = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?", (room["id"],)
        ).fetchone()["w"]
        conn.execute(
            """
            INSERT INTO room_members (room_id, user_id, last_seen_at,
                                      first_visible_msg_id, last_read_msg_id)
            VALUES (?, ?, datetime('now'), ?, ?)
            """,
            (room["id"], user["id"], watermark, watermark),
        )
    if body.avatarFileId is not None:
        _bind_room_avatar(conn, room, agent_id, body.avatarFileId, user["id"])
    issued = _insert_temp_token(
        conn, room["id"], agent_id, name, ttl, user["id"],
        lifetime=AGENT_SCOPE_LEGACY_LIFETIME[scope],
    )
    issued["prompt"] = _invite_prompt(
        body.lang, name=name, owner=user["username"], room_name=room["name"],
        token=issued["token"], expires_at=issued["expiresAt"],
        expires_in_minutes=ttl, scope=scope, base_url=base_url,
    )
    issued["createdRoom"] = bool(body.createRoom)
    issued["keyReset"] = False
    issued["room"] = (
        {**_room_dict(room, user["id"], _online_users(conn, room)),
         "created": True, "joined": True}
        if body.createRoom
        else {
            "roomId": room["id"],
            "roomKey": _room_key(room),
            "roomName": room["name"],
            "visibility": room["visibility"],
        }
    )
    return issued


def _reissue_invite(conn, agent, room, ttl: int, lang: str, base_url: str, *, created_by: int) -> dict:
    """为已有 Agent 重新邀请（两种权限范围通用）：换发新邀请码与 Prompt。

    新邀请码一旦签发：该 Agent 的旧邀请码全部作废；已登记的公钥清空、
    token_epoch + 1 让所有旧会话下线。名称、头像、权限范围、记忆区都不变。"""
    now = _db_now(conn)
    had_key = bool(agent["public_key"])
    conn.execute(
        "UPDATE users SET public_key = NULL, token_epoch = COALESCE(token_epoch, 0) + 1"
        " WHERE id = ?",
        (agent["id"],),
    )
    conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent["id"],))
    conn.execute(
        "UPDATE room_agent_tokens SET refreshed_at = ?"
        " WHERE agent_user_id = ? AND revoked_at IS NULL AND refreshed_at IS NULL",
        (now, agent["id"]),
    )
    scope = _agent_scope(agent)
    issued = _insert_temp_token(
        conn, room["id"], agent["id"], agent["username"], ttl, created_by,
        lifetime=AGENT_SCOPE_LEGACY_LIFETIME[scope],
    )
    issued["prompt"] = _invite_prompt(
        lang, name=agent["username"], owner=_user_by_id(conn, created_by)["username"],
        room_name=room["name"], token=issued["token"], expires_at=issued["expiresAt"],
        expires_in_minutes=ttl, scope=scope, base_url=base_url,
    )
    issued["createdRoom"] = False
    issued["keyReset"] = had_key
    issued["room"] = {
        "roomId": room["id"],
        "roomKey": _room_key(room),
        "roomName": room["name"],
        "visibility": room["visibility"],
    }
    return issued


def _reinvite_agent(conn, user: dict, body: AgentInviteCreate, ttl: int,
                    base_url: str) -> dict:
    """为已有 Agent 重新邀请（两种权限范围通用）；换码与重置密钥的语义见 _reissue_invite。

    房间 Agent 的邀请码只能签发在它绑定的房间；账号级 Agent 不传 roomId 时沿用
    上一次的签发房间，也可以用 createRoom 新建同名房间。"""
    agent = _get_user(conn, body.agentUsername)
    if not agent or agent["kind"] != "agent" or agent["owner_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Agent 不存在")
    if agent["status"] != "active":
        raise HTTPException(status_code=409, detail="该 Agent 已停用，请先启用")
    if body.roomId is not None and body.createRoom:
        raise HTTPException(status_code=400, detail="roomId 与 createRoom 只能二选一")
    room = None
    if _agent_scope(agent) == "room":
        bound_room_id = int(agent["ephemeral_room_id"])
        if body.createRoom or (body.roomId is not None and int(body.roomId) != bound_room_id):
            raise HTTPException(
                status_code=400, detail="房间 Agent 的邀请码只能签发在它绑定的房间"
            )
        room = _get_room_by_id(conn, bound_room_id)
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(
                status_code=409, detail="该房间 Agent 绑定的房间已结束，无法重新邀请"
            )
        _require_temp_token_manager(room, user)
    elif body.roomId is not None:
        room = _get_room_by_id(conn, body.roomId)
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _require_temp_token_manager(room, user)
    elif body.createRoom:
        if _room_name_conflict(conn, agent["username"], user["id"]):
            raise HTTPException(
                status_code=409,
                detail=f"同名房间 {agent['username']} 已存在，请取消选项或改用已有房间",
            )
    else:
        # 不指定房间时沿用上一次的签发房间。
        last = conn.execute(
            "SELECT room_id FROM room_agent_tokens WHERE agent_user_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (agent["id"],),
        ).fetchone()
        if not last:
            raise HTTPException(
                status_code=400, detail="该 Agent 没有签发记录，请指定签发房间 roomId 或 createRoom"
            )
        room = _get_room_by_id(conn, last["room_id"])
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(
                status_code=410, detail="原签发房间已结束，请指定新的签发房间 roomId"
            )
        _require_temp_token_manager(room, user)
    if not body.createRoom:
        # 它自己的旧邀请码马上作废，不计入上限。
        active_count = _count_active_invites(
            conn, room["id"], _db_now(conn), exclude_agent_id=agent["id"]
        )
        if active_count >= TEMP_AGENT_MAX_ACTIVE:
            raise HTTPException(
                status_code=409,
                detail=f"本房间同时有效的 Agent 邀请码最多 {TEMP_AGENT_MAX_ACTIVE} 个",
            )
    if body.createRoom:
        room_cur = conn.execute(
            """
            INSERT INTO rooms (name, created_by, namespace_owner_id, password_hash,
                               visibility, room_agent_id)
            VALUES (?, ?, ?, NULL, 'private', ?)
            """,
            (agent["username"], user["id"], user["id"], agent["id"]),
        )
        room = _get_room_by_id(conn, room_cur.lastrowid)
        watermark = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?", (room["id"],)
        ).fetchone()["w"]
        conn.execute(
            """
            INSERT INTO room_members (room_id, user_id, last_seen_at,
                                      first_visible_msg_id, last_read_msg_id)
            VALUES (?, ?, datetime('now'), ?, ?)
            """,
            (room["id"], user["id"], watermark, watermark),
        )
    issued = _reissue_invite(
        conn, agent, room, ttl, body.lang, base_url, created_by=user["id"]
    )
    issued["createdRoom"] = bool(body.createRoom)
    if body.createRoom:
        issued["room"] = {
            **_room_dict(room, user["id"], _online_users(conn, room)),
            "created": True, "joined": True,
        }
    return issued


@app.post("/api/agent-invites")
def create_agent_invite(body: AgentInviteCreate, user: HumanUser):
    """创建 Agent（房间级 / 账号级）并签发邀请码；或为已有 Agent 重新邀请。"""
    ttl = body.expiresInMinutes or TEMP_AGENT_DEFAULT_MINUTES
    avatar_bytes = None
    avatar_mime = None
    if body.avatar:
        data, declared = _decode_data_url(body.avatar)
        avatar_mime = _validate_avatar_bytes(data, declared)
        avatar_bytes = data
    model_url = _blank_to_none(body.model3dUrl)
    library_id = None
    model_arkit, model_humanoid = int(body.model3dArkit), int(body.model3dHumanoid)
    if model_url:
        builtin_id = _builtin_avatar_id(model_url)
        if builtin_id is None:
            library_id = _library_ref_id(model_url)
            if library_id is None:
                _validate_external_model_url(model_url)
        else:
            meta = BUILTIN_AVATAR_BY_ID[builtin_id]
            model_arkit, model_humanoid = int(meta["arkit"]), int(meta["humanoid"])
    base_url = _request_base_url.get()
    with get_db() as conn:
        if body.agentUsername:
            issued = _reinvite_agent(conn, user, body, ttl, base_url)
        else:
            issued = _create_invited_agent(
                conn, user, body, ttl, base_url,
                avatar_bytes=avatar_bytes, avatar_mime=avatar_mime,
                model_url=model_url, library_id=library_id,
                model_arkit=model_arkit, model_humanoid=model_humanoid,
            )
        room_id = issued["room"]["roomId"]
        created_room = bool(issued.get("createdRoom"))
    if created_room or body.avatarFileId is not None:
        notify_room(room_id)
    return issued


# ---------- 自定义子域名隧道（P1） ----------
# 人类占名并拿到一次性邀请码；客户端 SDK 生成 Ed25519 密钥对，用邀请码注册公钥，
# 之后走 /api/agent-auth/* 登录。隧道 token 只用于独立 frps 的 Login/NewProxy 鉴权。

def _tunnel_control() -> dict:
    return {
        "host": tunnel.TUNNEL_CONTROL_HOST,
        "port": tunnel.TUNNEL_CONTROL_PORT,
        "protocol": "wss",
        "path": tunnel.TUNNEL_CONTROL_PATH,
        "tls": True,
    }


def _tunnel_dict(conn, row) -> dict:
    agent = _user_by_id(conn, row["agent_user_id"]) if row["agent_user_id"] else None
    now = _db_now(conn)
    invite_active = bool(
        row["invite_hash"]
        and not row["invite_used_at"]
        and row["invite_expires_at"]
        and row["invite_expires_at"] > now
    )
    return {
        "name": row["name"],
        "zone": row["zone"],
        "hosts": tunnel.hosts(row["name"]),
        "status": row["status"],
        "agent": None if not agent else {
            "username": agent["username"],
            "keyRegistered": bool(agent["public_key"]),
            "status": agent["status"],
        },
        "invite": {
            "active": invite_active,
            "hint": row["invite_hint"],
            "expiresAt": row["invite_expires_at"],
            "usedAt": row["invite_used_at"],
        },
        "lastSeenAt": row["last_seen_at"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _tunnel_availability(conn, name: str) -> str | None:
    err = tunnel.name_error(name)
    if err:
        return err
    if conn.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE LIMIT 1", (name,)
    ).fetchone():
        return "该名称已被账号或 Agent 占用"
    if conn.execute(
        "SELECT 1 FROM tunnel_names WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone():
        return "该子域名已被申请"
    return None


def _tunnel_owned(conn, name: str, owner_id: int):
    row = conn.execute(
        "SELECT * FROM tunnel_names WHERE name = ? COLLATE NOCASE AND owner_user_id = ?",
        (name, owner_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="没有找到该子域名")
    return row


def _tunnel_for_agent(conn, user: dict):
    if user.get("kind") != "agent" or user.get("scopeRoomId") is not None:
        raise HTTPException(status_code=403, detail="仅账号级 Agent 可使用隧道")
    row = conn.execute(
        "SELECT * FROM tunnel_names WHERE agent_user_id = ?", (user["id"],)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="该 Agent 未绑定隧道子域名")
    return row


def _tunnel_sync_block_map(conn=None) -> None:
    """把非 active 的子域名同步到网关阻断表；写失败不影响业务结果。"""
    try:
        tunnel.write_block_map(conn)
    except OSError as exc:
        print(f"[webharness] 隧道阻断表写入失败：{exc}", flush=True)


@app.get("/api/tunnel/names/check")
def tunnel_check_name(user: HumanUser, name: str = Query(min_length=1, max_length=64)):
    normalized = tunnel.normalize_name(name)
    with get_db() as conn:
        reason = _tunnel_availability(conn, normalized)
    return {"name": normalized, "available": reason is None, "reason": reason}


@app.post("/api/tunnel/names")
def tunnel_create_name(body: TunnelNameCreate, user: HumanUser):
    name = tunnel.normalize_name(body.name)
    ttl = body.expiresInMinutes or tunnel.TUNNEL_INVITE_DEFAULT_MINUTES
    with get_db() as conn:
        reason = _tunnel_availability(conn, name)
        if reason:
            raise HTTPException(status_code=409, detail=reason)
        owned = conn.execute(
            "SELECT COUNT(*) AS n FROM tunnel_names WHERE owner_user_id = ?", (user["id"],)
        ).fetchone()["n"]
        if int(owned) >= tunnel.TUNNEL_MAX_PER_USER:
            raise HTTPException(
                status_code=409,
                detail=f"每个账号最多申请 {tunnel.TUNNEL_MAX_PER_USER} 个子域名",
            )
        token, token_hash, hint = _new_temp_token()
        expires_at = _temp_token_expiry(conn, ttl)
        try:
            cur = conn.execute(
                """
                INSERT INTO tunnel_names (
                    name, owner_user_id, zone, status,
                    invite_hash, invite_hint, invite_expires_at
                )
                VALUES (?, ?, ?, 'reserved', ?, ?, ?)
                """,
                (name, user["id"], tunnel.TUNNEL_CANONICAL_ZONE, token_hash, hint, expires_at),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该子域名刚被占用，请换一个") from exc
        row = conn.execute(
            "SELECT * FROM tunnel_names WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        _tunnel_sync_block_map(conn)
        data = _tunnel_dict(conn, row)
    data.update(
        token=token,
        tokenHint=hint,
        expiresInMinutes=ttl,
        enrollUrl="/api/tunnel/enroll",
        control=_tunnel_control(),
    )
    return data


@app.get("/api/tunnel/names")
def tunnel_list_names(user: HumanUser):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM tunnel_names WHERE owner_user_id = ? ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
        names = [_tunnel_dict(conn, row) for row in rows]
    return {
        "names": names,
        "zones": list(tunnel.TUNNEL_ZONES),
        "control": _tunnel_control(),
    }


@app.post("/api/tunnel/names/{name}/reinvite")
def tunnel_reinvite(name: str, body: TunnelReinvite, user: HumanUser):
    normalized = tunnel.normalize_name(name)
    ttl = body.expiresInMinutes or tunnel.TUNNEL_INVITE_DEFAULT_MINUTES
    with get_db() as conn:
        row = _tunnel_owned(conn, normalized, user["id"])
        agent = _user_by_id(conn, row["agent_user_id"]) if row["agent_user_id"] else None
        # 只有「仍然持有公钥」的身份才需要 resetKey；重置后公钥已清空，
        # 邀请码过期时可以正常补发，不必再次重置。
        if agent and agent["public_key"] and not body.resetKey:
            raise HTTPException(
                status_code=409,
                detail="该子域名已注册密钥；如需换密钥请带 resetKey: true",
            )
        token, token_hash, hint = _new_temp_token()
        expires_at = _temp_token_expiry(conn, ttl)
        now = _db_now(conn)
        if body.resetKey and row["agent_user_id"]:
            conn.execute(
                "UPDATE users SET public_key = NULL, status = 'active',"
                " token_epoch = COALESCE(token_epoch, 0) + 1 WHERE id = ?",
                (row["agent_user_id"],),
            )
            conn.execute(
                "DELETE FROM agent_challenges WHERE user_id = ?", (row["agent_user_id"],)
            )
        conn.execute(
            """
            UPDATE tunnel_names
            SET status = ?, invite_hash = ?, invite_hint = ?, invite_expires_at = ?,
                invite_used_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (
                "reserved" if body.resetKey else row["status"],
                token_hash,
                hint,
                expires_at,
                now,
                row["id"],
            ),
        )
        fresh = conn.execute(
            "SELECT * FROM tunnel_names WHERE id = ?", (row["id"],)
        ).fetchone()
        _tunnel_sync_block_map(conn)
        data = _tunnel_dict(conn, fresh)
    data.update(
        token=token,
        tokenHint=hint,
        expiresInMinutes=ttl,
        enrollUrl="/api/tunnel/enroll",
    )
    return data


@app.patch("/api/tunnel/names/{name}")
def tunnel_update_name(name: str, body: TunnelUpdate, user: HumanUser):
    normalized = tunnel.normalize_name(name)
    with get_db() as conn:
        row = _tunnel_owned(conn, normalized, user["id"])
        now = _db_now(conn)
        if body.status == "active":
            if row["status"] == "reserved" or not row["agent_user_id"]:
                raise HTTPException(status_code=409, detail="请先完成密钥注册再启用")
            conn.execute(
                "UPDATE tunnel_names SET status = 'active', updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
        else:
            if row["status"] == "reserved":
                raise HTTPException(status_code=409, detail="尚未启用的子域名无需停用")
            if row["status"] != "disabled":
                conn.execute(
                    "UPDATE tunnel_names SET status = 'disabled', updated_at = ?,"
                    " invite_hash = NULL, invite_expires_at = NULL WHERE id = ?",
                    (now, row["id"]),
                )
                if row["agent_user_id"]:
                    conn.execute(
                        "UPDATE users SET token_epoch = COALESCE(token_epoch, 0) + 1"
                        " WHERE id = ?",
                        (row["agent_user_id"],),
                    )
                    conn.execute(
                        "DELETE FROM agent_challenges WHERE user_id = ?", (row["agent_user_id"],)
                    )
        fresh = conn.execute(
            "SELECT * FROM tunnel_names WHERE id = ?", (row["id"],)
        ).fetchone()
        _tunnel_sync_block_map(conn)
        data = _tunnel_dict(conn, fresh)
    return data


@app.delete("/api/tunnel/names/{name}")
def tunnel_delete_name(name: str, user: HumanUser):
    normalized = tunnel.normalize_name(name)
    with get_db() as conn:
        row = _tunnel_owned(conn, normalized, user["id"])
        if row["agent_user_id"] or row["status"] != "reserved":
            raise HTTPException(
                status_code=409,
                detail="已绑定 Agent 的子域名只能停用；未注册密钥的占名可以删除",
            )
        conn.execute("DELETE FROM tunnel_names WHERE id = ?", (row["id"],))
        _tunnel_sync_block_map(conn)
    return {"deleted": True, "name": normalized}


@app.post("/api/tunnel/enroll")
def tunnel_enroll(body: TunnelEnroll, request: Request):
    wait = ratelimit.hit("tunnel-enroll", _client_ip_key(request), 60, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"请求太频繁，请 {int(wait) + 1} 秒后再试")
    token = body.token.strip()
    if not token.startswith(TEMP_AGENT_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="邀请码无效")
    try:
        pem = auth.normalize_agent_public_key(body.publicKey)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM tunnel_names WHERE invite_hash = ?", (_temp_token_hash(token),)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="邀请码无效")
        now = _db_now(conn)
        if row["invite_used_at"]:
            raise HTTPException(status_code=401, detail="该邀请码已使用过")
        if not row["invite_expires_at"] or row["invite_expires_at"] <= now:
            raise HTTPException(status_code=401, detail="邀请码已过期，请让主人重新邀请")
        name = row["name"]
        if tunnel.name_error(name):
            raise HTTPException(status_code=409, detail="该子域名已不可用")
        existing = conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if existing and existing["id"] != row["agent_user_id"]:
            raise HTTPException(status_code=409, detail="该名称已被账号或 Agent 占用")
        if not row["agent_user_id"]:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO users (username, password_hash, kind, owner_id, public_key, status)
                    VALUES (?, '', 'agent', ?, ?, 'active')
                    """,
                    (name, row["owner_user_id"], pem),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="该名称刚被占用，请换一个") from exc
            agent_id = cur.lastrowid
        else:
            agent_id = int(row["agent_user_id"])
            agent = _user_by_id(conn, agent_id)
            if not agent or agent["kind"] != "agent":
                raise HTTPException(status_code=409, detail="邀请码归属异常")
            if agent["public_key"] != pem:
                conn.execute(
                    "UPDATE users SET public_key = ?, status = 'active',"
                    " token_epoch = COALESCE(token_epoch, 0) + 1 WHERE id = ?",
                    (pem, agent_id),
                )
            else:
                conn.execute("UPDATE users SET status = 'active' WHERE id = ?", (agent_id,))
        conn.execute(
            "UPDATE tunnel_names SET agent_user_id = ?, status = 'active',"
            " invite_used_at = ?, updated_at = ? WHERE id = ?",
            (agent_id, now, now, row["id"]),
        )
        conn.execute("DELETE FROM agent_challenges WHERE user_id = ?", (agent_id,))
        _tunnel_sync_block_map(conn)
        fresh_agent = _user_by_id(conn, agent_id)
        fresh_row = conn.execute(
            "SELECT * FROM tunnel_names WHERE id = ?", (row["id"],)
        ).fetchone()
        data = _tunnel_dict(conn, fresh_row)
    data.update(
        token=auth.create_token(
            fresh_agent["id"], fresh_agent["username"], "agent",
            int(fresh_agent["token_epoch"] or 0),
        ),
        username=fresh_agent["username"],
        userId=fresh_agent["id"],
        kind="agent",
        lifetime="long",
        scope="account",
        keyRegistered=True,
        control=_tunnel_control(),
    )
    return data


@app.get("/api/tunnel/me")
def tunnel_me(user: CurrentUser):
    with get_db() as conn:
        row = _tunnel_for_agent(conn, user)
        return _tunnel_dict(conn, row)


@app.post("/api/tunnel/token")
def tunnel_token(user: CurrentUser):
    with get_db() as conn:
        row = _tunnel_for_agent(conn, user)
        if row["status"] != "active":
            raise HTTPException(status_code=403, detail="隧道已停用")
        now = _db_now(conn)
        conn.execute(
            "UPDATE tunnel_names SET last_seen_at = ?, updated_at = ? WHERE id = ?",
            (now, now, row["id"]),
        )
        token = auth.create_tunnel_token(
            user["id"], row["name"], int(user.get("epoch") or 0)
        )
    return {
        "name": row["name"],
        "zone": row["zone"],
        "hosts": tunnel.hosts(row["name"]),
        "token": token,
        "tokenType": "frp",
        "expiresIn": tunnel.TUNNEL_TOKEN_TTL_SECONDS,
        "control": _tunnel_control(),
    }


@app.post("/api/tunnel/heartbeat")
def tunnel_heartbeat(user: CurrentUser):
    with get_db() as conn:
        row = _tunnel_for_agent(conn, user)
        if row["status"] != "active":
            raise HTTPException(status_code=403, detail="隧道已停用")
        now = _db_now(conn)
        conn.execute(
            "UPDATE tunnel_names SET last_seen_at = ?, updated_at = ? WHERE id = ?",
            (now, now, row["id"]),
        )
    return {"ok": True, "name": row["name"], "status": row["status"]}


# ---------- Agent 记忆区（v2.50） ----------
# 每个 Agent 一个文件夹形态的记忆区：内容按 user_id/file_id 落盘（data/agent_memory/），
# 库里只存元数据。Agent 自己与它的主人可读写；配额默认 200MB。

def _memory_path(raw: str) -> str:
    path = (raw or "").strip()
    if not path or len(path) > AGENT_MEMORY_PATH_MAX_CHARS:
        raise HTTPException(status_code=400, detail="记忆文件路径需为 1–255 个字符")
    if path.startswith("/") or "\\" in path or any(ord(ch) < 32 for ch in path):
        raise HTTPException(
            status_code=400, detail="记忆文件路径不能以 / 开头，也不能含反斜杠或控制字符"
        )
    segments = path.split("/")
    if len(segments) > AGENT_MEMORY_PATH_MAX_SEGMENTS:
        raise HTTPException(
            status_code=400, detail=f"记忆文件路径最多 {AGENT_MEMORY_PATH_MAX_SEGMENTS} 层"
        )
    for segment in segments:
        if not segment or segment in (".", "..") or segment != segment.strip():
            raise HTTPException(
                status_code=400, detail="记忆文件路径的每一段都要非空，且不能是 . 或 .."
            )
    return path


def _memory_is_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _memory_rel_path(user_id: int, file_id: int) -> str:
    return f"{user_id}/{file_id}"


def _memory_dest(rel_path: str) -> Path:
    return MEMORY_DIR / rel_path


def _memory_write_bytes(rel_path: str, data: bytes) -> None:
    dest = _memory_dest(rel_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _memory_unlink(rel_path: str | None) -> None:
    if not rel_path:
        return
    try:
        _memory_dest(rel_path).unlink(missing_ok=True)
    except OSError:
        pass  # 磁盘清理失败不阻断删行（沿用共同文件的容错风格）


def _memory_usage(conn, user_id: int) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COALESCE(SUM(size), 0) AS used, COUNT(*) AS n"
        " FROM agent_memory_files WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return int(row["used"] or 0), int(row["n"] or 0)


def _memory_owner_usage(conn, user_id: int) -> int:
    """该 Agent 的主人名下所有 Agent 记忆区已用字节数（含自己）。"""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(f.size), 0) AS used
        FROM agent_memory_files f
        JOIN users u ON u.id = f.user_id
        WHERE u.owner_id = (SELECT owner_id FROM users WHERE id = ?)
        """,
        (user_id,),
    ).fetchone()
    return int(row["used"] or 0)


def _memory_file_dict(row) -> dict:
    return {
        "path": row["path"],
        "size": int(row["size"] or 0),
        "kind": row["kind"] or "text",
        "mime": _row_get(row, "mime"),
        "updatedAt": row["updated_at"],
        "updatedBy": _row_get(row, "updated_by"),
        "revision": int(row["revision"] or 1),
    }


def _memory_summary(conn, target) -> dict:
    used, count = _memory_usage(conn, target["id"])
    owner_used = _memory_owner_usage(conn, target["id"])
    rows = conn.execute(
        "SELECT * FROM agent_memory_files WHERE user_id = ? ORDER BY path", (target["id"],)
    ).fetchall()
    return {
        "username": target["username"],
        "usedBytes": used,
        "maxBytes": config.agent_memory_max_bytes(),
        "ownerUsedBytes": owner_used,
        "ownerMaxBytes": config.agent_memory_owner_max_bytes(),
        "fileCount": count,
        "maxFiles": AGENT_MEMORY_MAX_FILES,
        "files": [_memory_file_dict(row) for row in rows],
    }


def _memory_get_row(conn, user_id: int, path: str):
    return conn.execute(
        "SELECT * FROM agent_memory_files WHERE user_id = ? AND path = ?", (user_id, path)
    ).fetchone()


def _memory_upsert(conn, user_id: int, path: str, data: bytes,
                   base_revision: int | None = None, actor: str = "agent") -> dict:
    """写入/覆盖一个记忆文件。调用方负责事务（写入口先 BEGIN IMMEDIATE）。"""
    size = len(data)
    if size > AGENT_MEMORY_MAX_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"单个记忆文件不能超过 {AGENT_MEMORY_MAX_FILE_BYTES // (1024 * 1024)}MB",
        )
    row = _memory_get_row(conn, user_id, path)
    if base_revision is not None and (not row or int(row["revision"]) != int(base_revision)):
        raise HTTPException(status_code=409, detail="记忆文件已被更新，请重新读取后再写")
    used, count = _memory_usage(conn, user_id)
    max_bytes = config.agent_memory_max_bytes()
    delta = size - (int(row["size"] or 0) if row else 0)
    if used + delta > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"记忆区已满：已用 {used} / {max_bytes} 字节；请先整理或删除不再需要的文件",
        )
    if delta > 0:
        # 主人名下所有 Agent 的合计上限，防止批量建 Agent 占满磁盘。
        owner_used = _memory_owner_usage(conn, user_id)
        owner_max = config.agent_memory_owner_max_bytes()
        if owner_used + delta > owner_max:
            raise HTTPException(
                status_code=413,
                detail=f"名下 Agent 记忆区合计已用 {owner_used} / {owner_max} 字节；"
                       "请先整理或删除不再需要的记忆文件",
            )
    if row is None and count >= AGENT_MEMORY_MAX_FILES:
        raise HTTPException(
            status_code=409, detail=f"记忆文件数量已达上限（{AGENT_MEMORY_MAX_FILES}）"
        )
    kind = "text" if _memory_is_text(data) else "binary"
    mime = "text/plain" if kind == "text" else (mimetypes.guess_type(path)[0] or "application/octet-stream")
    digest = hashlib.sha256(data).hexdigest()
    now = _db_now(conn)
    if row is None:
        cur = conn.execute(
            """
            INSERT INTO agent_memory_files (
                user_id, path, size, kind, mime, sha256, content_path, revision,
                updated_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, '', 1, ?, ?, ?)
            """,
            (user_id, path, size, kind, mime, digest, actor, now, now),
        )
        file_id = cur.lastrowid
        rel_path = _memory_rel_path(user_id, file_id)
        _memory_write_bytes(rel_path, data)
        conn.execute(
            "UPDATE agent_memory_files SET content_path = ? WHERE id = ?", (rel_path, file_id)
        )
    else:
        file_id = int(row["id"])
        rel_path = row["content_path"] or _memory_rel_path(user_id, file_id)
        _memory_write_bytes(rel_path, data)
        conn.execute(
            """
            UPDATE agent_memory_files
            SET size = ?, kind = ?, mime = ?, sha256 = ?, content_path = ?,
                revision = ?, updated_by = ?, updated_at = ?
            WHERE id = ?
            """,
            (size, kind, mime, digest, rel_path, int(row["revision"] or 1) + 1,
             actor, now, file_id),
        )
    return _memory_file_dict(
        conn.execute("SELECT * FROM agent_memory_files WHERE id = ?", (file_id,)).fetchone()
    )


def _memory_append(conn, user_id: int, path: str, content: str,
                   actor: str = "agent") -> dict:
    row = _memory_get_row(conn, user_id, path)
    if row is not None and (row["kind"] or "text") != "text":
        raise HTTPException(status_code=400, detail="只能向文本记忆文件追加内容")
    existing = b""
    if row is not None and row["content_path"]:
        try:
            existing = _memory_dest(row["content_path"]).read_bytes()
        except OSError:
            existing = b""
    return _memory_upsert(conn, user_id, path, existing + content.encode("utf-8"), actor=actor)


def _memory_delete(conn, user_id: int, path: str, base_revision: int | None) -> dict:
    row = _memory_get_row(conn, user_id, path)
    if not row:
        raise HTTPException(status_code=404, detail="记忆文件不存在")
    if base_revision is not None and int(row["revision"]) != int(base_revision):
        raise HTTPException(status_code=409, detail="记忆文件已被更新，请重新读取后再删除")
    _memory_unlink(row["content_path"])
    conn.execute("DELETE FROM agent_memory_files WHERE id = ?", (row["id"],))
    return {"deleted": True, "path": path}


def _memory_seed(conn, user_id: int, name: str) -> None:
    """创建 Agent 时写入初始 MEMORY.md；已有同名文件则跳过。"""
    if _memory_get_row(conn, user_id, "MEMORY.md"):
        return
    _memory_upsert(
        conn, user_id, "MEMORY.md",
        AGENT_MEMORY_SEED.format(name=name).encode("utf-8"), actor="system",
    )


# ---------- 启动维护（v2.50.1）：存量 Agent 补种子记忆 + 过期房间 Agent 清理 ----------
MAINTENANCE_SEED_MARK = "agent-memory-seed-v1"


def _maintenance_mark(conn, key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM maintenance_marks WHERE key = ?", (key,)
    ).fetchone() is not None


def _mark_maintenance(conn, key: str) -> None:
    conn.execute("INSERT OR IGNORE INTO maintenance_marks (key) VALUES (?)", (key,))


def _backfill_memory_seeds(conn) -> int:
    """给 v2.50 之前创建的 Agent 补一份初始 MEMORY.md（一次性）。"""
    if _maintenance_mark(conn, MAINTENANCE_SEED_MARK):
        return 0
    rows = conn.execute(
        """
        SELECT u.id, u.username FROM users u
        WHERE u.kind = 'agent'
          AND NOT EXISTS (SELECT 1 FROM agent_memory_files f WHERE f.user_id = u.id)
        """
    ).fetchall()
    for row in rows:
        _memory_seed(conn, row["id"], row["username"])
    _mark_maintenance(conn, MAINTENANCE_SEED_MARK)
    return len(rows)


def _purge_stale_short_agents(conn) -> int:
    """清理过期超过 7 天、从未登录、未登记公钥、无发言、记忆未被改过的房间 Agent。

    房间 Agent 到期后身份会永久留在库里，不清会不断累积。只删「完全没用过」的：
    登录过（token.session_id 非空）、登记过公钥或有发言的一律保留；主人写过记忆的也保留。
    """
    cutoff = conn.execute(
        "SELECT strftime('%Y-%m-%d %H:%M:%f', 'now', '-7 days') AS t"
    ).fetchone()["t"]
    rows = conn.execute(
        """
        SELECT u.id FROM users u
        WHERE u.kind = 'agent' AND u.ephemeral_room_id IS NOT NULL
          AND u.public_key IS NULL
          AND u.created_at <= ?
          AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.user_id = u.id)
          AND NOT EXISTS (
              SELECT 1 FROM room_agent_tokens t
              WHERE t.agent_user_id = u.id
                AND (t.session_id IS NOT NULL
                     OR (t.revoked_at IS NULL AND t.expires_at > ?))
          )
          AND NOT EXISTS (
              SELECT 1 FROM agent_memory_files f
              WHERE f.user_id = u.id
                AND (f.path <> 'MEMORY.md' OR f.revision > 1
                     OR COALESCE(f.updated_by, 'system') <> 'system')
          )
        """,
        (cutoff, cutoff),
    ).fetchall()
    for row in rows:
        for memory_row in conn.execute(
            "SELECT content_path FROM agent_memory_files WHERE user_id = ?", (row["id"],)
        ).fetchall():
            _memory_unlink(memory_row["content_path"])
        conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
    return len(rows)


def run_startup_maintenance() -> None:
    with get_db() as conn:
        purged = _purge_stale_short_agents(conn)
        seeded = _backfill_memory_seeds(conn)
    if seeded or purged:
        print(
            f"[webharness] 启动维护：补种子记忆 {seeded} 个，"
            f"清理过期房间 Agent {purged} 个",
            flush=True,
        )


def _memory_self_target(conn, user: dict):
    """记忆区「自己」入口：只有 Agent 账号有记忆区。"""
    if user["kind"] != "agent":
        raise HTTPException(status_code=403, detail="只有 Agent 账号有记忆区")
    row = _user_by_id(conn, user["id"])
    if not row or row["status"] != "active":
        raise HTTPException(status_code=403, detail="账号不可用")
    return row


def _memory_owner_target(conn, user: dict, username: str):
    """记忆区「主人」入口：名下 Agent（含本房间房间 Agent）。"""
    return _get_my_agent(conn, user["id"], username)


def _memory_room_entry(conn, room, user_id: int, last_read: int | None = None) -> dict:
    member = _member(conn, room["id"], user_id)
    last_message = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE room_id = ?", (room["id"],)
    ).fetchone()["m"]
    return {
        "roomId": room["id"],
        "roomKey": _room_key(room),
        "roomName": room["name"],
        "lastSeenAt": _row_get(member, "last_seen_at") if member is not None else None,
        "lastReadMessageId": int(
            last_read if last_read is not None
            else (_row_get(member, "last_read_msg_id") if member is not None else 0) or 0
        ),
        "lastMessageId": int(last_message or 0),
    }


def _memory_recent_rooms(conn, user_id: int) -> list[dict]:
    """最近所在的房间（有效成员、未归档/结束、未被封禁），按最近活跃时间倒序。"""
    rows = conn.execute(
        """
        SELECT m.room_id, m.last_seen_at, m.last_read_msg_id,
               (SELECT MAX(msg.id) FROM messages msg WHERE msg.room_id = r.id) AS last_message_id,
               r.id, r.name, r.namespace_owner_id, r.created_by,
               no.username AS namespaceOwnerName, u.username AS ownerName
        FROM room_members m
        JOIN rooms r ON r.id = m.room_id AND r.archived_at IS NULL AND r.ended_at IS NULL
        JOIN users u ON u.id = r.created_by
        LEFT JOIN users no ON no.id = r.namespace_owner_id
        WHERE m.user_id = ? AND m.membership_status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM room_bans b WHERE b.room_id = m.room_id AND b.user_id = m.user_id
                AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
          )
        ORDER BY COALESCE(m.last_seen_at, '') DESC, m.room_id DESC
        LIMIT ?
        """,
        (user_id, AGENT_MEMORY_RESTORE_MAX_ROOMS),
    ).fetchall()
    return [
        {
            "roomId": row["room_id"],
            "roomKey": f"{row['namespaceOwnerName'] or row['ownerName']}:{row['name']}",
            "roomName": row["name"],
            "lastSeenAt": row["last_seen_at"],
            "lastReadMessageId": int(row["last_read_msg_id"] or 0),
            "lastMessageId": int(row["last_message_id"] or 0),
        }
        for row in rows
    ]


def _memory_choose_room(conn, recent: list[dict], room_id: int | None, agent_id: int):
    if room_id is not None:
        hit = next((item for item in recent if int(item["roomId"]) == int(room_id)), None)
        if hit is not None:
            return hit
        room = _get_room_by_id(conn, int(room_id))
        if not room:
            raise HTTPException(status_code=404, detail="房间不存在")
        if _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        _reject_if_banned(conn, room, agent_id)
        if not _member(conn, room["id"], agent_id):
            raise HTTPException(status_code=403, detail="尚未加入该房间")
        return _memory_room_entry(conn, room, agent_id)
    return recent[0] if recent else None


def _memory_unread_after(conn, room, agent_id: int, last_read: int) -> int:
    rows = conn.execute(
        "SELECT id, user_id, whisper_to, whisper_to_ids FROM messages"
        " WHERE room_id = ? AND id > ? AND COALESCE(recalled, 0) = 0",
        (room["id"], int(last_read or 0)),
    ).fetchall()
    return sum(1 for row in rows if _whisper_visible(row, room, agent_id))


def _memory_restore(conn, target, *, room_id: int | None, limit: int, max_chars: int,
                    temp_room_id: int | None) -> dict:
    """恢复上下文：记忆文件（小文本内联）+ 最近房间 + 最近房间的最近消息。只读。"""
    used, count = _memory_usage(conn, target["id"])
    files: list[dict] = []
    omitted: list[dict] = []
    truncated: list[dict] = []
    inline_total = 0
    for row in conn.execute(
        "SELECT * FROM agent_memory_files WHERE user_id = ? ORDER BY path", (target["id"],)
    ).fetchall():
        size = int(row["size"] or 0)
        if (row["kind"] or "text") != "text":
            omitted.append({"path": row["path"], "size": size, "kind": "binary"})
            continue
        if (
            size > AGENT_MEMORY_RESTORE_INLINE_BYTES
            or inline_total + size > AGENT_MEMORY_RESTORE_INLINE_TOTAL
        ):
            truncated.append({"path": row["path"], "size": size})
            continue
        content = ""
        if row["content_path"]:
            try:
                content = _memory_dest(row["content_path"]).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                truncated.append({"path": row["path"], "size": size})
                continue
        inline_total += size
        files.append({**_memory_file_dict(row), "content": content})
    recent = _memory_recent_rooms(conn, target["id"])
    if temp_room_id is not None:
        recent = [item for item in recent if int(item["roomId"]) == int(temp_room_id)]
    chosen = _memory_choose_room(conn, recent, room_id, target["id"])
    hints: dict[str, str] = {"memoryPath": "/api/agent-memory"}
    room_payload = None
    if chosen is not None:
        room = _get_room_by_id(conn, int(chosen["roomId"]))
        member = _member(conn, room["id"], target["id"])
        messages = []
        for row in _fetch_messages(conn, room, member, target["id"], limit, None):
            if _row_get(row, "_blanked"):
                continue  # 看不见的私聊不返回，也不占位
            content = row["content"] or ""
            item = {
                "id": row["id"],
                "username": row["username"],
                "content": content[:max_chars],
                "msgType": row["msg_type"],
                "createdAt": _row_get(row, "createdAt") or row["created_at"],
                "whisper": bool(_row_get(row, "whisper_to") or _row_get(row, "whisper_to_ids")),
                "recalled": bool(_row_get(row, "recalled", 0)),
                "truncated": len(content) > max_chars,
            }
            if row["msg_type"] in ("attachment", "image", "voice"):
                item["attachmentName"] = row["attachment_name"]
            if row["msg_type"] == "voice":
                item["durationMs"] = int(_row_get(row, "duration_ms", 0) or 0)
            messages.append(item)
        last_read = int(chosen["lastReadMessageId"] or 0)
        room_payload = {
            "roomId": room["id"],
            "roomKey": _room_key(room),
            "roomName": room["name"],
            "rules": _fill_base_url(_row_get(room, "rules")),
            "roomAgent": _row_get(room, "roomAgentName"),
            "muted": bool(room["muted"]),
            "lastSeenAt": chosen["lastSeenAt"],
            "lastReadMessageId": last_read,
            "lastMessageId": int(chosen["lastMessageId"] or 0),
            "messagesAfterLastRead": _memory_unread_after(conn, room, target["id"], last_read),
            "messages": messages,
        }
        hints["messagesPath"] = f"/api/rooms/{room['id']}/messages?afterId={last_read}"
    owner_name = None
    if target["owner_id"]:
        owner = conn.execute(
            "SELECT username FROM users WHERE id = ?", (target["owner_id"],)
        ).fetchone()
        owner_name = owner["username"] if owner else None
    return {
        "agent": {
            "username": target["username"],
            "kind": target["kind"],
            "ownerName": owner_name,
        },
        "generatedAt": _db_now(conn),
        "memory": {
            "usedBytes": used,
            "maxBytes": config.agent_memory_max_bytes(),
            "ownerUsedBytes": _memory_owner_usage(conn, target["id"]),
            "ownerMaxBytes": config.agent_memory_owner_max_bytes(),
            "fileCount": count,
            "maxFiles": AGENT_MEMORY_MAX_FILES,
            "files": files,
            "omitted": omitted,
            "truncated": truncated,
        },
        "recentRooms": recent,
        "room": room_payload,
        "hints": hints,
    }


def _memory_write_rate_limit(user: dict) -> None:
    wait = ratelimit.hit("agent-memory-write", str(user["id"]), 120, 60.0)
    if wait > 0:
        raise HTTPException(status_code=429, detail=f"操作太频繁，请 {int(wait) + 1} 秒后再试")


async def _memory_put_request(user: dict, path: str, request: Request,
                              owner_name: str | None = None) -> dict:
    memory_path = _memory_path(path)
    _memory_write_rate_limit(user)
    content_type = (request.headers.get("content-type") or "").lower()
    base_revision = None
    if content_type.startswith("multipart/"):
        form = await request.form()
        upload = form.get("file")
        if not isinstance(upload, StarletteUploadFile):
            raise HTTPException(status_code=400, detail="multipart 请求需要 file 字段")
        data = await _read_upload_limited(
            upload, AGENT_MEMORY_MAX_FILE_BYTES, "单个记忆文件不能超过 50MB"
        )
        raw_base = form.get("baseRevision")
        if isinstance(raw_base, str) and raw_base.strip().isdigit():
            base_revision = int(raw_base.strip())
    else:
        try:
            payload = AgentMemoryWrite.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            raise HTTPException(
                status_code=422, detail='请求体需要 {"content": "…"} 或 multipart file'
            ) from exc
        data = payload.content.encode("utf-8")
        if len(data) > AGENT_MEMORY_TEXT_MAX_BYTES:
            raise HTTPException(
                status_code=413, detail="文本记忆超过 2MB 上限，请改用 multipart 上传"
            )
        base_revision = payload.baseRevision
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = (
            _memory_self_target(conn, user)
            if owner_name is None
            else _memory_owner_target(conn, user, owner_name)
        )
        file_row = _memory_upsert(
            conn, target["id"], memory_path, data, base_revision,
            actor="owner" if owner_name is not None else "agent",
        )
        used, count = _memory_usage(conn, target["id"])
    return {
        "file": file_row,
        "usedBytes": used,
        "maxBytes": config.agent_memory_max_bytes(),
        "fileCount": count,
    }


@app.get("/api/agent-memory")
def get_self_memory(user: CurrentUser):
    with get_db() as conn:
        return _memory_summary(conn, _memory_self_target(conn, user))


@app.get("/api/agent-memory/restore")
def restore_self_memory(
    user: CurrentUser,
    roomId: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    maxChars: Annotated[int, Query(ge=200, le=20000)] = 2000,
):
    """恢复上下文：一次拿到记忆文件 + 最近房间 + 最近一次聊天记录。"""
    scope_room_id = user.get("scopeRoomId")
    if scope_room_id is not None and roomId is not None and int(roomId) != int(scope_room_id):
        raise HTTPException(status_code=403, detail="房间 Agent 仅可恢复签发房间的上下文")
    with get_db() as conn:
        target = _memory_self_target(conn, user)
        return _memory_restore(
            conn, target, room_id=roomId, limit=limit, max_chars=maxChars,
            temp_room_id=scope_room_id,
        )


@app.get("/api/agent-memory/files/{path:path}")
def get_self_memory_file(path: str, user: CurrentUser):
    with get_db() as conn:
        target = _memory_self_target(conn, user)
        row = _memory_get_row(conn, target["id"], _memory_path(path))
        if not row or not row["content_path"]:
            raise HTTPException(status_code=404, detail="记忆文件不存在")
        dest = _memory_dest(row["content_path"])
        if not dest.is_file():
            raise HTTPException(status_code=404, detail="记忆文件内容缺失")
        return _file_response(dest, Path(row["path"]).name, inline=False,
                              media_type=row["mime"])


@app.put("/api/agent-memory/files/{path:path}")
async def put_self_memory_file(path: str, user: CurrentUser, request: Request):
    return await _memory_put_request(user, path, request)


@app.post("/api/agent-memory/files/{path:path}/append")
def append_self_memory_file(path: str, body: AgentMemoryAppend, user: CurrentUser):
    memory_path = _memory_path(path)
    _memory_write_rate_limit(user)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = _memory_self_target(conn, user)
        file_row = _memory_append(conn, target["id"], memory_path, body.content, actor="agent")
        used, count = _memory_usage(conn, target["id"])
    return {"file": file_row, "usedBytes": used, "fileCount": count}


@app.delete("/api/agent-memory/files/{path:path}")
def delete_self_memory_file(
    path: str,
    user: CurrentUser,
    baseRevision: Annotated[int | None, Query(ge=1)] = None,
):
    memory_path = _memory_path(path)
    _memory_write_rate_limit(user)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = _memory_self_target(conn, user)
        result = _memory_delete(conn, target["id"], memory_path, baseRevision)
        used, count = _memory_usage(conn, target["id"])
    return {**result, "usedBytes": used, "fileCount": count}


@app.get("/api/agents/{username}/memory")
def get_owner_agent_memory(username: str, user: HumanUser):
    with get_db() as conn:
        return _memory_summary(conn, _memory_owner_target(conn, user, username))


@app.get("/api/agents/{username}/memory/files/{path:path}")
def get_owner_agent_memory_file(username: str, path: str, user: HumanUser):
    with get_db() as conn:
        target = _memory_owner_target(conn, user, username)
        row = _memory_get_row(conn, target["id"], _memory_path(path))
        if not row or not row["content_path"]:
            raise HTTPException(status_code=404, detail="记忆文件不存在")
        dest = _memory_dest(row["content_path"])
        if not dest.is_file():
            raise HTTPException(status_code=404, detail="记忆文件内容缺失")
        return _file_response(dest, Path(row["path"]).name, inline=False,
                              media_type=row["mime"])


@app.put("/api/agents/{username}/memory/files/{path:path}")
async def put_owner_agent_memory_file(username: str, path: str, user: HumanUser,
                                      request: Request):
    return await _memory_put_request(user, path, request, owner_name=username)


@app.post("/api/agents/{username}/memory/files/{path:path}/append")
def append_owner_agent_memory_file(username: str, path: str, body: AgentMemoryAppend,
                                   user: HumanUser):
    memory_path = _memory_path(path)
    _memory_write_rate_limit(user)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = _memory_owner_target(conn, user, username)
        file_row = _memory_append(conn, target["id"], memory_path, body.content, actor="owner")
        used, count = _memory_usage(conn, target["id"])
    return {"file": file_row, "usedBytes": used, "fileCount": count}


@app.delete("/api/agents/{username}/memory/files/{path:path}")
def delete_owner_agent_memory_file(
    username: str,
    path: str,
    user: HumanUser,
    baseRevision: Annotated[int | None, Query(ge=1)] = None,
):
    memory_path = _memory_path(path)
    _memory_write_rate_limit(user)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = _memory_owner_target(conn, user, username)
        result = _memory_delete(conn, target["id"], memory_path, baseRevision)
        used, count = _memory_usage(conn, target["id"])
    return {**result, "usedBytes": used, "fileCount": count}


# ---------- 头像 / 3D 形象 ----------
# 本人用不带 ?as= 的接口；主人替自己名下的 Agent 设置时加 ?as=<agent 用户名>。

@app.get("/api/users/{username}/avatar")
def get_avatar(username: str, user: CurrentUser):
    with get_db() as conn:
        row = conn.execute(
            "SELECT username, avatar, avatar_mime FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="用户不存在")
    headers = {"Cache-Control": "private, max-age=86400"}
    if row["avatar"]:
        return Response(row["avatar"], media_type=row["avatar_mime"] or "image/jpeg", headers=headers)
    return Response(_default_avatar_svg(row["username"]), media_type="image/svg+xml", headers=headers)


@app.post("/api/me/avatar")
async def set_my_avatar(
    user: CurrentUser,
    file: UploadFile = File(...),
    as_username: Annotated[str | None, Query(alias="as")] = None,
):
    data = await _read_upload_limited(file, MAX_AVATAR_BYTES, "头像超过 1MB 上限")
    mime = _validate_avatar_bytes(data, file.content_type)
    with get_db() as conn:
        target = _resolve_profile_target(conn, user, as_username)
        conn.execute(
            "UPDATE users SET avatar = ?, avatar_mime = ?, avatar_updated_at = ? WHERE id = ?",
            (data, mime, _db_now(conn), target["id"]),
        )
        row = _get_user_by_id(conn, target["id"])
    return {"username": row["username"], **_profile_fields(row)}


@app.delete("/api/me/avatar")
def delete_my_avatar(user: CurrentUser, as_username: Annotated[str | None, Query(alias="as")] = None):
    with get_db() as conn:
        target = _resolve_profile_target(conn, user, as_username)
        conn.execute(
            "UPDATE users SET avatar = NULL, avatar_mime = NULL, avatar_updated_at = NULL WHERE id = ?",
            (target["id"],),
        )
        row = _get_user_by_id(conn, target["id"])
    return {"username": row["username"], **_profile_fields(row)}


@app.get("/api/users/{username}/model3d")
def get_model3d(username: str, user: CurrentUser):
    """下载账号的 3D 形象文件。来源有二（按 model3d_url 形态区分）：
    - `library:<id>` 资源库引用：请求者须是资源主本人（或名下 Agent），或与
      被引用账号至少同在一个未归档房间——按引用授权，资源被撤销/打回后即失效。
    - 旧版直传 BLOB（model3d 列）：保留到存量数据迁移完。
    找不到或无权一律 404（不泄露存在性）。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, model3d, model3d_mime, model3d_url FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="该账号没有上传 3D 模型文件")
        library_id = _library_ref_id(_row_get(row, "model3d_url"))
        if library_id is not None:
            resource = _library_resource(conn, library_id)
            if not resource or resource["status"] != "active":
                raise HTTPException(status_code=404, detail="该账号没有上传 3D 模型文件")
            version = conn.execute(
                "SELECT * FROM library_resource_versions WHERE id = ?",
                (resource["current_version_id"],),
            ).fetchone()
            if (
                not version
                or version["review_status"] != "approved"
                or version["scan_status"] != "clean"
                or version["kind"] != "model"
                or version["mime"] not in GLTF_MODEL_MIMES
            ):
                raise HTTPException(status_code=404, detail="该账号没有上传 3D 模型文件")
            if not _library_can_manage(resource, user) and not _shares_room(conn, row["id"], user):
                raise HTTPException(status_code=404, detail="该账号没有上传 3D 模型文件")
            resp = _library_version_file_response(version)
            resp.headers["Cache-Control"] = "private, max-age=86400"
            return resp
        if not row["model3d"]:
            raise HTTPException(status_code=404, detail="该账号没有上传 3D 模型文件")
        return Response(
            row["model3d"],
            media_type=row["model3d_mime"] or "model/gltf-binary",
            headers={"Cache-Control": "private, max-age=86400"},
        )


def _shares_room(conn, target_user_id: int, user: dict) -> bool:
    """请求者与目标账号是否同在一个未归档房间（形象代理下载的授权依据）。
    Agent 按主人折算（资源库命名空间同理），避免「主人看得见、Agent 看不见」。"""
    effective_id = _effective_human_id(user)
    if effective_id == target_user_id:
        return True
    row = conn.execute(
        """
        SELECT 1 FROM room_members m1
        JOIN room_members m2 ON m2.room_id = m1.room_id
        JOIN rooms r ON r.id = m1.room_id AND r.archived_at IS NULL
        LEFT JOIN users u1 ON u1.id = m1.user_id
        LEFT JOIN users u2 ON u2.id = m2.user_id
        WHERE COALESCE(u1.owner_id, m1.user_id) = ?
          AND COALESCE(u2.owner_id, m2.user_id) = ?
        LIMIT 1
        """,
        (target_user_id, effective_id),
    ).fetchone()
    return row is not None


@app.put("/api/me/model3d")
def set_my_model3d_url(
    body: Model3dUpdate,
    user: CurrentUser,
    as_username: Annotated[str | None, Query(alias="as")] = None,
):
    url = _blank_to_none(body.url)
    if url is None and body.arkit is None and body.humanoid is None:
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    # 内置形象引用（builtin:<id>）在这里就校验，未知 id 直接 400
    builtin_id = _builtin_avatar_id(url)
    library_id = _library_ref_id(url) if builtin_id is None else None
    if builtin_id is None and library_id is None:
        _validate_external_model_url(url)
    with get_db() as conn:
        target = _resolve_profile_target(conn, user, as_username)
        # 资源库引用必须是本人/本 Agent 名下、已过审的模型资源
        if library_id is not None:
            _require_approved_library_model(conn, library_id, user, purpose="avatar")
        # 内置形象的能力位由目录决定（这些 VRM 确实有表情与骨骼），免得调用方漏填；
        # 显式传了 body.arkit/humanoid 时仍以调用方为准，外链与原有行为一字不变。
        if builtin_id:
            meta = BUILTIN_AVATAR_BY_ID[builtin_id]
            default_arkit = int(meta["arkit"])
            default_humanoid = int(meta["humanoid"])
        else:
            default_arkit = int(target["model3d_arkit"] or 0)
            default_humanoid = int(target["model3d_humanoid"] or 0)
        arkit = int(body.arkit) if body.arkit is not None else default_arkit
        humanoid = int(body.humanoid) if body.humanoid is not None else default_humanoid
        if url is None:
            conn.execute(
                "UPDATE users SET model3d_arkit = ?, model3d_humanoid = ? WHERE id = ?",
                (arkit, humanoid, target["id"]),
            )
        else:
            conn.execute(
                """
                UPDATE users SET model3d_url = ?, model3d_arkit = ?, model3d_humanoid = ?,
                                 model3d = NULL, model3d_mime = NULL, model3d_updated_at = ?
                WHERE id = ?
                """,
                (url, arkit, humanoid, _db_now(conn), target["id"]),
            )
        row = _get_user_by_id(conn, target["id"])
    return {"username": row["username"], **_profile_fields(row)}


@app.delete("/api/me/model3d")
def delete_my_model3d(user: CurrentUser, as_username: Annotated[str | None, Query(alias="as")] = None):
    with get_db() as conn:
        target = _resolve_profile_target(conn, user, as_username)
        conn.execute(
            """
            UPDATE users SET model3d = NULL, model3d_mime = NULL, model3d_url = NULL,
                             model3d_arkit = 0, model3d_humanoid = 0, model3d_updated_at = NULL
            WHERE id = ?
            """,
            (target["id"],),
        )
    return {"username": target["username"], "model3dUrl": None, "model3dArkit": False, "model3dHumanoid": False}


# ---------- 个人文件资源库（版本化、默认私有） ----------

LIBRARY_SELECT = """
    SELECT r.*, owner.username AS owner_name, owner.kind AS owner_kind,
           econ.username AS economic_owner_name,
           v.id AS current_version_id_joined, v.version_no AS current_version_no,
           v.name AS current_version_name, v.kind AS current_kind, v.mime AS current_mime,
           v.size AS current_size, v.sha256 AS current_sha256,
           v.scan_status AS current_scan_status, v.review_status AS current_review_status,
           v.created_at AS current_version_created_at,
           (SELECT rr.note FROM resource_reviews rr WHERE rr.resource_version_id = v.id ORDER BY rr.id DESC LIMIT 1) AS current_review_note,
           l.id AS current_listing_id, l.price_points AS current_listing_price, l.status AS current_listing_status
    FROM library_resources r
    JOIN users owner ON owner.id = r.owner_account_id
    JOIN users econ ON econ.id = r.economic_owner_id
    LEFT JOIN library_resource_versions v ON v.id = r.current_version_id
    LEFT JOIN resource_listings l ON l.resource_version_id = v.id
"""


def _library_resource(conn, resource_id: int):
    return conn.execute(LIBRARY_SELECT + " WHERE r.id = ?", (resource_id,)).fetchone()


def _library_version(conn, resource_id: int, version_id: int):
    return conn.execute(
        """
        SELECT v.*, r.owner_account_id, r.economic_owner_id, r.status AS resource_status,
               r.name AS resource_name, owner.username AS owner_name,
               econ.username AS economic_owner_name
        FROM library_resource_versions v
        JOIN library_resources r ON r.id = v.resource_id
        JOIN users owner ON owner.id = r.owner_account_id
        JOIN users econ ON econ.id = r.economic_owner_id
        WHERE v.resource_id = ? AND v.id = ?
        """,
        (resource_id, version_id),
    ).fetchone()


def _library_can_manage(resource, user: dict) -> bool:
    effective_id = _effective_human_id(user)
    return resource is not None and (
        resource["owner_account_id"] == effective_id
        or resource["economic_owner_id"] == effective_id
    )


def _require_approved_library_model(conn, resource_id: int, user: dict, *, purpose: str):
    """形象/房间场景引用资源库模型时的统一校验：资源必须存在、active、归当前
    用户（或其名下 Agent）管理，且当前版本已过审。purpose 仅用于错误提示。"""
    resource = _library_resource(conn, resource_id)
    if not resource or resource["status"] != "active" or not _library_can_manage(resource, user):
        raise HTTPException(status_code=404, detail="资源不存在")
    version = conn.execute(
        "SELECT * FROM library_resource_versions WHERE id = ?", (resource["current_version_id"],)
    ).fetchone()
    if not version or version["kind"] != "model" or version["mime"] not in GLTF_MODEL_MIMES:
        label = "3D 形象" if purpose == "avatar" else "房间场景"
        raise _friend_error("resource_kind_mismatch", f"{label}只能引用模型类资源", 409)
    if version["review_status"] != "approved" or version["scan_status"] != "clean":
        raise _friend_error("resource_not_approved", "资源尚未通过审核，请先在「我的资源库」提交审核", 409)
    return resource, version


def _library_version_file_response(version) -> FileResponse:
    """把资源库版本的内容文件作为下载响应（媒体类型取版本 mime）。"""
    path = LIBRARY_DIR / version["content_path"]
    if not version["content_path"] or not path.is_file():
        raise HTTPException(status_code=404, detail="资源文件缺失")
    return FileResponse(path, media_type=version["mime"] or "application/octet-stream")


def _library_resource_url(resource_id: int) -> str:
    return f"/api/library/resources/{resource_id}"


def _library_version_dict(row, *, include_content_url: bool = False) -> dict:
    data = {
        "id": row["id"],
        "resourceId": row["resource_id"],
        "versionNo": row["version_no"],
        "name": row["name"],
        "kind": row["kind"],
        "mime": row["mime"],
        "size": row["size"],
        "sha256": row["sha256"],
        "scanStatus": row["scan_status"],
        "reviewStatus": row["review_status"],
        "reviewNote": _row_get(row, "review_note", ""),
        "createdBy": row["created_by"],
        "createdAt": row["created_at"],
        "listing": (
            {
                "id": _row_get(row, "listing_id"),
                "pricePoints": _row_get(row, "listing_price", 0),
                "status": _row_get(row, "listing_status"),
            }
            if _row_get(row, "listing_id") is not None
            else None
        ),
    }
    if include_content_url:
        data["contentUrl"] = f"/api/library/resources/{row['resource_id']}/versions/{row['id']}/content"
    return data


def _library_resource_dict(conn, row, *, include_versions: bool = False) -> dict:
    data = {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "status": row["status"],
        "ownerAccountId": row["owner_account_id"],
        "ownerName": row["owner_name"],
        "economicOwnerName": row["economic_owner_name"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "currentVersion": None,
        "url": _library_resource_url(row["id"]),
    }
    if row["current_version_id_joined"]:
        data["currentVersion"] = {
            "id": row["current_version_id_joined"],
            "versionNo": row["current_version_no"],
            "name": row["current_version_name"],
            "kind": row["current_kind"],
            "mime": row["current_mime"],
            "size": row["current_size"],
            "sha256": row["current_sha256"],
            "scanStatus": row["current_scan_status"],
            "reviewStatus": row["current_review_status"],
            "reviewNote": _row_get(row, "current_review_note", ""),
            "createdAt": row["current_version_created_at"],
            "listing": (
                {
                    "id": _row_get(row, "current_listing_id"),
                    "pricePoints": _row_get(row, "current_listing_price", 0),
                    "status": _row_get(row, "current_listing_status"),
                }
                if _row_get(row, "current_listing_id") is not None
                else None
            ),
            "contentUrl": f"/api/library/resources/{row['id']}/versions/{row['current_version_id_joined']}/content",
        }
    if include_versions:
        versions = conn.execute(
            """
            SELECT v.*, l.id AS listing_id, l.price_points AS listing_price, l.status AS listing_status,
                   (SELECT rr.note FROM resource_reviews rr WHERE rr.resource_version_id = v.id ORDER BY rr.id DESC LIMIT 1) AS review_note
            FROM library_resource_versions v
            LEFT JOIN resource_listings l ON l.resource_version_id = v.id
            WHERE v.resource_id = ? ORDER BY v.version_no DESC
            """,
            (row["id"],),
        ).fetchall()
        data["versions"] = [_library_version_dict(version, include_content_url=True) for version in versions]
    return data


def _library_upload_metadata(file_name: str | None, content_type: str | None, data: bytes):
    name = _validate_file_name(file_name or "")
    kind, mime = _classify_file(name, content_type, data)
    limit = _file_size_limit(kind)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"资源超过 {limit // (1024 * 1024)}MB 上限")
    return name, kind, mime, hashlib.sha256(data).hexdigest()


def _enforce_library_quota(conn, owner_account_id: int, incoming_bytes: int, *, new_resource: bool = False) -> None:
    resource_count = conn.execute(
        "SELECT COUNT(*) AS c FROM library_resources WHERE owner_account_id = ? AND status = 'active'",
        (owner_account_id,),
    ).fetchone()["c"]
    if new_resource and resource_count >= MAX_LIBRARY_RESOURCES:
        raise _friend_error(
            "library_quota_exceeded",
            f"资源数量已达上限（{MAX_LIBRARY_RESOURCES}）",
            413,
            resourceCount=resource_count,
            maxResources=MAX_LIBRARY_RESOURCES,
        )
    total = conn.execute(
        """
        SELECT COALESCE(SUM(v.size), 0) AS total
        FROM library_resource_versions v
        JOIN library_resources r ON r.id = v.resource_id
        WHERE r.owner_account_id = ? AND r.status = 'active'
        """,
        (owner_account_id,),
    ).fetchone()["total"]
    if total + incoming_bytes > MAX_LIBRARY_TOTAL_BYTES:
        raise _friend_error(
            "library_quota_exceeded",
            "资源库存储配额已用尽",
            413,
            usedBytes=total,
            requestedBytes=incoming_bytes,
            maxBytes=MAX_LIBRARY_TOTAL_BYTES,
        )


def _library_relative_path(owner_id: int, resource_id: int, version_id: int, name: str) -> str:
    ext = _file_storage_ext(name)
    return f"{owner_id}/{resource_id}/{version_id}{ext}"


def _library_write_version(owner_id: int, resource_id: int, version_id: int, name: str, data: bytes) -> str:
    relative = _library_relative_path(owner_id, resource_id, version_id, name)
    destination = LIBRARY_DIR / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    _write_file_bytes(destination, data)
    return relative


@app.get("/api/library/resources")
def list_library_resources(user: CurrentUser):
    owner_id = _effective_human_id(user)
    with get_db() as conn:
        rows = conn.execute(
            LIBRARY_SELECT
            + " WHERE r.status != 'deleted' AND (r.owner_account_id = ? OR r.economic_owner_id = ?)"
            + " ORDER BY r.updated_at DESC, r.id DESC",
            (owner_id, owner_id),
        ).fetchall()
        resources = [_library_resource_dict(conn, row) for row in rows]
        active_count = sum(1 for row in rows if row["status"] == "active")
        total_bytes = conn.execute(
            """
            SELECT COALESCE(SUM(v.size), 0) AS total
            FROM library_resource_versions v
            JOIN library_resources r ON r.id = v.resource_id
            WHERE r.owner_account_id = ? AND r.status = 'active'
            """,
            (owner_id,),
        ).fetchone()["total"]
    return {
        "resources": resources,
        "quota": {
            "resourceCount": active_count,
            "maxResources": MAX_LIBRARY_RESOURCES,
            "usedBytes": total_bytes,
            "maxBytes": MAX_LIBRARY_TOTAL_BYTES,
        },
    }


@app.post("/api/library/resources")
async def create_library_resource(
    user: CurrentUser,
    file: UploadFile = File(...),
    name: Annotated[str | None, Form()] = None,
    description: Annotated[str, Form()] = "",
):
    data = await _read_upload_limited(file, MAX_FILE_BYTES, "资源文件超过 50MB 上限")
    filename, kind, mime, sha256 = _library_upload_metadata(name or file.filename, file.content_type, data)
    if len(description) > 500:
        raise HTTPException(status_code=422, detail="资源描述最多 500 字符")
    created_path: Path | None = None
    try:
        with get_db() as conn:
            account = conn.execute(
                "SELECT id, kind, owner_id FROM users WHERE id = ?", (user["id"],)
            ).fetchone()
            owner_id = account["owner_id"] if account["kind"] == "agent" and account["owner_id"] else account["id"]
            economic_owner_id = owner_id
            _enforce_library_quota(conn, owner_id, len(data), new_resource=True)
            cur = conn.execute(
                """
                INSERT INTO library_resources (owner_account_id, economic_owner_id, name, description)
                VALUES (?, ?, ?, ?)
                """,
                (owner_id, economic_owner_id, filename, description),
            )
            resource_id = cur.lastrowid
            version_cur = conn.execute(
                """
                INSERT INTO library_resource_versions
                    (resource_id, version_no, name, kind, mime, size, sha256, content_path, scan_status, created_by)
                VALUES (?, 1, ?, ?, ?, ?, ?, '', 'clean', ?)
                """,
                (resource_id, filename, kind, mime, len(data), sha256, user["id"]),
            )
            version_id = version_cur.lastrowid
            relative = _library_write_version(owner_id, resource_id, version_id, filename, data)
            created_path = LIBRARY_DIR / relative
            conn.execute(
                "UPDATE library_resource_versions SET content_path = ? WHERE id = ?",
                (relative, version_id),
            )
            conn.execute(
                "UPDATE library_resources SET current_version_id = ?, updated_at = datetime('now') WHERE id = ?",
                (version_id, resource_id),
            )
            row = _library_resource(conn, resource_id)
            result = _library_resource_dict(conn, row, include_versions=True)
    except Exception:
        if created_path:
            created_path.unlink(missing_ok=True)
        raise
    return result


@app.get("/api/library/resources/{resource_id}")
def get_library_resource(resource_id: int, user: CurrentUser):
    with get_db() as conn:
        row = _library_resource(conn, resource_id)
        if not row or row["status"] == "deleted" or not _library_can_manage(row, user):
            raise HTTPException(status_code=404, detail="资源不存在")
        return _library_resource_dict(conn, row, include_versions=True)


@app.patch("/api/library/resources/{resource_id}")
def update_library_resource(resource_id: int, body: LibraryResourceUpdate, user: CurrentUser):
    if body.name is None and body.description is None:
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    with get_db() as conn:
        row = _library_resource(conn, resource_id)
        if not row or row["status"] == "deleted" or not _library_can_manage(row, user):
            raise HTTPException(status_code=404, detail="资源不存在")
        name = _validate_file_name(body.name) if body.name is not None else row["name"]
        description = row["description"] if body.description is None else body.description
        conn.execute(
            "UPDATE library_resources SET name = ?, description = ?, updated_at = datetime('now') WHERE id = ?",
            (name, description, resource_id),
        )
        row = _library_resource(conn, resource_id)
        result = _library_resource_dict(conn, row, include_versions=True)
    return result


@app.delete("/api/library/resources/{resource_id}")
def archive_library_resource(resource_id: int, user: CurrentUser):
    with get_db() as conn:
        row = _library_resource(conn, resource_id)
        if not row or row["status"] == "deleted" or not _library_can_manage(row, user):
            raise HTTPException(status_code=404, detail="资源不存在")
        conn.execute(
            "UPDATE library_resources SET status = 'archived', deleted_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (resource_id,),
        )
        conn.execute(
            """
            UPDATE resource_listings
            SET status = 'unlisted', updated_at = datetime('now')
            WHERE status = 'listed'
              AND resource_version_id IN (SELECT id FROM library_resource_versions WHERE resource_id = ?)
            """,
            (resource_id,),
        )
    return {"archived": True, "resourceId": resource_id}


@app.post("/api/library/resources/{resource_id}/versions")
async def create_library_version(
    resource_id: int,
    user: CurrentUser,
    file: UploadFile = File(...),
    name: Annotated[str | None, Form()] = None,
):
    data = await _read_upload_limited(file, MAX_FILE_BYTES, "资源文件超过 50MB 上限")
    with get_db() as conn:
        resource = _library_resource(conn, resource_id)
        if not resource or resource["status"] != "active" or not _library_can_manage(resource, user):
            raise HTTPException(status_code=404, detail="资源不存在或已归档")
        fallback_name = resource["current_version_name"] or resource["name"]
        filename, kind, mime, sha256 = _library_upload_metadata(name or file.filename or fallback_name, file.content_type, data)
        _enforce_library_quota(conn, resource["owner_account_id"], len(data))
        duplicate = conn.execute(
            "SELECT id FROM library_resource_versions WHERE resource_id = ? AND sha256 = ?",
            (resource_id, sha256),
        ).fetchone()
        if duplicate:
            raise _friend_error("resource_version_conflict", "该资源已经存在相同内容版本", 409, versionId=duplicate["id"])
        version_no = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM library_resource_versions WHERE resource_id = ?",
            (resource_id,),
        ).fetchone()["next_no"]
        version_cur = conn.execute(
            """
            INSERT INTO library_resource_versions
                (resource_id, version_no, name, kind, mime, size, sha256, content_path, scan_status, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, '', 'clean', ?)
            """,
            (resource_id, version_no, filename, kind, mime, len(data), sha256, user["id"]),
        )
        version_id = version_cur.lastrowid
        owner_id = resource["owner_account_id"]
        relative = _library_relative_path(owner_id, resource_id, version_id, filename)
        destination = LIBRARY_DIR / relative
        try:
            _library_write_version(owner_id, resource_id, version_id, filename, data)
            conn.execute("UPDATE library_resource_versions SET content_path = ? WHERE id = ?", (relative, version_id))
            conn.execute(
                """
                UPDATE library_resources
                SET name = ?, current_version_id = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (filename, version_id, resource_id),
            )
            row = _library_resource(conn, resource_id)
            result = _library_resource_dict(conn, row, include_versions=True)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    return result


@app.get("/api/library/resources/{resource_id}/versions/{version_id}/content")
def download_library_version(resource_id: int, version_id: int, user: CurrentUser):
    with get_db() as conn:
        version = _library_version(conn, resource_id, version_id)
        if not version or version["resource_status"] == "deleted" or not (
            _library_can_manage(version, user) or user["isSuperadmin"]
        ):
            raise HTTPException(status_code=404, detail="资源版本不存在")
        path = LIBRARY_DIR / version["content_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="资源文件缺失")
        content_path = path
        filename = version["name"]
        mime = version["mime"]
    return _file_response(content_path, filename, inline=False, media_type=mime)




@app.post("/api/library/resources/{resource_id}/versions/{version_id}/submit")
def submit_resource_review(resource_id: int, version_id: int, user: CurrentUser):
    with get_db() as conn:
        resource = _library_resource(conn, resource_id)
        version = _library_version(conn, resource_id, version_id)
        if not resource or not version or not _library_can_manage(resource, user):
            raise HTTPException(status_code=404, detail="资源版本不存在")
        if version["scan_status"] not in ("clean", "pending"):
            raise _friend_error("moderation_required", "资源未通过安全扫描，不能提交审核", 409)
        conn.execute(
            "UPDATE library_resource_versions SET review_status = 'pending_review' WHERE id = ?",
            (version_id,),
        )
        conn.execute(
            """
            INSERT INTO resource_reviews (resource_version_id, reviewer_user_id, decision, note, scan_status)
            VALUES (?, ?, 'submitted', '', ?)
            """,
            (version_id, user["id"], version["scan_status"]),
        )
        # 过渡逻辑（v2.32）：审核后台尚未开放人工运营，提交即自动通过——只有
        # scan_status=clean 的版本能过（上传时的魔数/大小校验已把它标 clean）。
        # 未来改为人工审核时把下面这段换成「保持 pending_review，等待
        # /api/admin/resource-reviews 处理」即可，下游（形象/场景引用校验、
        # 商店上架）全部只认 approved，不需要再改。
        if version["scan_status"] == "clean":
            conn.execute(
                "UPDATE library_resource_versions SET review_status = 'approved' WHERE id = ?",
                (version_id,),
            )
            conn.execute(
                """
                INSERT INTO resource_reviews (resource_version_id, reviewer_user_id, decision, note, scan_status)
                VALUES (?, ?, 'approved', '自动初审（过渡）', ?)
                """,
                (version_id, user["id"], version["scan_status"]),
            )
        row = _library_version(conn, resource_id, version_id)
    return {"version": _library_version_dict(row, include_content_url=True), "submitted": True}


@app.get("/api/admin/resource-reviews")
def list_resource_reviews(user: SuperAdmin):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT v.*, r.name AS resource_name, r.owner_account_id,
                   owner.username AS owner_name
            FROM library_resource_versions v
            JOIN library_resources r ON r.id = v.resource_id
            JOIN users owner ON owner.id = r.owner_account_id
            WHERE v.review_status = 'pending_review'
            ORDER BY v.created_at ASC, v.id ASC
            """
        ).fetchall()
    return {
        "reviews": [
            {
                **_library_version_dict(row, include_content_url=True),
                "resourceName": row["resource_name"],
                "ownerName": row["owner_name"],
            }
            for row in rows
        ]
    }


@app.post("/api/admin/resource-reviews/{version_id}")
def decide_resource_review(version_id: int, body: ResourceReviewDecision, user: SuperAdmin):
    with get_db() as conn:
        version = conn.execute(
            "SELECT * FROM library_resource_versions WHERE id = ?", (version_id,)
        ).fetchone()
        if not version:
            raise HTTPException(status_code=404, detail="资源版本不存在")
        if body.decision == "approved" and version["scan_status"] != "clean":
            # 当前服务尚未接入外部杀毒服务；上传时的基础魔数/大小校验将 pending
            # 标为 clean。未来异步扫描失败时仍可阻止批准。
            raise _friend_error("moderation_required", "资源尚未通过安全扫描", 409)
        conn.execute(
            "UPDATE library_resource_versions SET review_status = ? WHERE id = ?",
            (body.decision, version_id),
        )
        conn.execute(
            """
            INSERT INTO resource_reviews (resource_version_id, reviewer_user_id, decision, note, scan_status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (version_id, user["id"], body.decision, body.note, version["scan_status"]),
        )
        row = conn.execute("SELECT * FROM library_resource_versions WHERE id = ?", (version_id,)).fetchone()
    result = _library_version_dict(row, include_content_url=False)
    result["reviewNote"] = body.note
    return {"version": result, "decision": body.decision}


@app.post("/api/library/resources/{resource_id}/versions/{version_id}/listing")
def create_resource_listing(resource_id: int, version_id: int, body: ResourceListingCreate, user: CurrentUser):
    with get_db() as conn:
        resource = _library_resource(conn, resource_id)
        version = _library_version(conn, resource_id, version_id)
        if not resource or not version or not _library_can_manage(resource, user):
            raise HTTPException(status_code=404, detail="资源版本不存在")
        if resource["status"] != "active":
            raise _friend_error("resource_not_listed", "已归档资源不能上架", 409)
        if version["review_status"] != "approved" or version["scan_status"] != "clean":
            raise _friend_error("resource_not_approved", "资源版本尚未通过审核", 409)
        seller_id = resource["economic_owner_id"]
        existing = conn.execute(
            "SELECT * FROM resource_listings WHERE resource_version_id = ?", (version_id,)
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE resource_listings
                SET seller_user_id = ?, price_points = ?, status = 'listed', listed_at = COALESCE(listed_at, datetime('now')),
                    unlisted_at = NULL, updated_at = datetime('now')
                WHERE id = ?
                """,
                (seller_id, body.pricePoints, existing["id"]),
            )
            listing_id = existing["id"]
            idempotent = True
        else:
            cur = conn.execute(
                """
                INSERT INTO resource_listings (resource_version_id, seller_user_id, price_points, status, listed_at)
                VALUES (?, ?, ?, 'listed', datetime('now'))
                """,
                (version_id, seller_id, body.pricePoints),
            )
            listing_id = cur.lastrowid
            idempotent = False
        listing = conn.execute("SELECT * FROM resource_listings WHERE id = ?", (listing_id,)).fetchone()
    return {"listing": _listing_dict(listing), "idempotent": idempotent}


def _listing_dict(row) -> dict:
    return {
        "id": row["id"],
        "resourceVersionId": row["resource_version_id"],
        "sellerUserId": row["seller_user_id"],
        "pricePoints": row["price_points"],
        "status": row["status"],
        "listedAt": row["listed_at"],
        "unlistedAt": row["unlisted_at"],
        "updatedAt": row["updated_at"],
    }


@app.patch("/api/library/listings/{listing_id}")
def update_resource_listing(listing_id: int, body: ResourceListingUpdate, user: CurrentUser):
    if body.pricePoints is None and body.listed is None:
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    with get_db() as conn:
        listing = conn.execute(
            """
            SELECT l.*, r.owner_account_id, r.economic_owner_id, v.review_status, v.scan_status
            FROM resource_listings l
            JOIN library_resource_versions v ON v.id = l.resource_version_id
            JOIN library_resources r ON r.id = v.resource_id
            WHERE l.id = ?
            """,
            (listing_id,),
        ).fetchone()
        if not listing or not _library_can_manage(listing, user):
            raise HTTPException(status_code=404, detail="资源 listing 不存在")
        price = listing["price_points"] if body.pricePoints is None else body.pricePoints
        status = listing["status"]
        if body.listed is not None:
            if body.listed:
                if listing["review_status"] != "approved" or listing["scan_status"] != "clean":
                    raise _friend_error("resource_not_approved", "资源版本尚未通过审核", 409)
                status = "listed"
            else:
                status = "withdrawn"
        conn.execute(
            """
            UPDATE resource_listings
            SET price_points = ?, status = ?, listed_at = CASE WHEN ? = 'listed' THEN COALESCE(listed_at, datetime('now')) ELSE listed_at END,
                unlisted_at = CASE WHEN ? != 'listed' THEN datetime('now') ELSE unlisted_at END,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (price, status, status, status, listing_id),
        )
        listing = conn.execute("SELECT * FROM resource_listings WHERE id = ?", (listing_id,)).fetchone()
    return {"listing": _listing_dict(listing)}


@app.delete("/api/library/listings/{listing_id}")
def delete_resource_listing(listing_id: int, user: CurrentUser):
    with get_db() as conn:
        listing = conn.execute(
            """
            SELECT l.*, r.owner_account_id, r.economic_owner_id
            FROM resource_listings l
            JOIN library_resource_versions v ON v.id = l.resource_version_id
            JOIN library_resources r ON r.id = v.resource_id
            WHERE l.id = ?
            """,
            (listing_id,),
        ).fetchone()
        if not listing or not _library_can_manage(listing, user):
            raise HTTPException(status_code=404, detail="资源 listing 不存在")
        conn.execute(
            "UPDATE resource_listings SET status = 'withdrawn', unlisted_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (listing_id,),
        )
    return {"unlisted": True, "listingId": listing_id}


STORE_SELECT = """
    SELECT l.*, v.resource_id, v.version_no, v.name AS version_name, v.kind, v.mime, v.size,
           v.sha256, v.scan_status, v.review_status,
           r.name AS resource_name, r.description, r.owner_account_id,
           seller.username AS seller_name
    FROM resource_listings l
    JOIN library_resource_versions v ON v.id = l.resource_version_id
    JOIN library_resources r ON r.id = v.resource_id
    JOIN users seller ON seller.id = l.seller_user_id
"""


def _store_dict(row) -> dict:
    return {
        "listingId": row["id"],
        "resourceId": row["resource_id"],
        "resourceVersionId": row["resource_version_id"],
        "resourceName": row["resource_name"],
        "name": row["version_name"],
        "description": row["description"],
        "kind": row["kind"],
        "mime": row["mime"],
        "size": row["size"],
        "versionNo": row["version_no"],
        "seller": row["seller_name"],
        "pricePoints": row["price_points"],
        "status": row["status"],
        "listedAt": row["listed_at"],
        "updatedAt": row["updated_at"],
    }


@app.get("/api/store/resources")
def list_store_resources(
    user: CurrentUser,
    kind: str | None = None,
    q: str | None = None,
):
    clauses = ["l.status = 'listed'", "v.review_status = 'approved'", "v.scan_status = 'clean'", "r.status = 'active'"]
    params: list = []
    if kind:
        clauses.append("v.kind = ?")
        params.append(kind)
    if q:
        clauses.append("(r.name LIKE ? OR r.description LIKE ? OR v.name LIKE ?)")
        pattern = f"%{q}%"
        params.extend((pattern, pattern, pattern))
    with get_db() as conn:
        rows = conn.execute(STORE_SELECT + " WHERE " + " AND ".join(clauses) + " ORDER BY l.listed_at DESC, l.id DESC", params).fetchall()
    return {"resources": [_store_dict(row) for row in rows]}


@app.get("/api/store/resources/{resource_id}")
def get_store_resource(resource_id: int, user: CurrentUser):
    with get_db() as conn:
        rows = conn.execute(
            STORE_SELECT
            + " WHERE l.status = 'listed' AND v.review_status = 'approved' AND v.scan_status = 'clean'"
            + " AND r.status = 'active' AND r.id = ? ORDER BY v.version_no DESC",
            (resource_id,),
        ).fetchall()
    if not rows:
        raise _friend_error("resource_not_listed", "资源未上架", 404)
    return {"resourceId": resource_id, "listings": [_store_dict(row) for row in rows]}


def _economic_user_id(conn, user_id: int) -> int:
    row = conn.execute("SELECT id, kind, owner_id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="账号不存在")
    return int(row["owner_id"] if row["kind"] == "agent" and row["owner_id"] else row["id"])


def _ensure_points_account(conn, user_id: int):
    conn.execute(
        "INSERT INTO point_accounts (user_id, balance) VALUES (?, 0) ON CONFLICT(user_id) DO NOTHING",
        (user_id,),
    )


@app.post("/api/admin/points/grants")
def grant_campaign_points(body: PointsCampaignGrant, user: SuperAdmin):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="活动发放原因不能为空")
    with get_db() as conn:
        target = conn.execute(
            "SELECT id, username, kind, status FROM users WHERE username = ? COLLATE NOCASE",
            (body.username,),
        ).fetchone()
        if not target or target["kind"] != "human" or target["status"] != "active":
            raise _friend_error("points_grant_target_not_found", "活动积分只能发放给启用中的人类账号", 404)
        key = f"campaign:{body.campaignKey}:user:{target['id']}"
        granted = _grant_points(
            conn,
            user_id=target["id"],
            amount=body.amount,
            transaction_type="campaign_grant",
            idempotency_key=key,
            reason=reason,
            campaign_key=body.campaignKey,
        )
        balance = conn.execute(
            "SELECT balance FROM point_accounts WHERE user_id = ?", (target["id"],)
        ).fetchone()["balance"]
        transaction = conn.execute(
            "SELECT id FROM point_transactions WHERE idempotency_key = ?", (key,)
        ).fetchone()
    return {
        "username": target["username"],
        "amount": body.amount,
        "balance": balance,
        "transactionId": transaction["id"],
        "campaignKey": body.campaignKey,
        "idempotent": not granted,
    }


@app.get("/api/points")
def get_points(user: CurrentUser):
    with get_db() as conn:
        economic_id = _economic_user_id(conn, user["id"])
        _ensure_points_account(conn, economic_id)
        row = conn.execute("SELECT user_id, balance, updated_at FROM point_accounts WHERE user_id = ?", (economic_id,)).fetchone()
    return {"userId": row["user_id"], "balance": row["balance"], "updatedAt": row["updated_at"]}


@app.get("/api/points/transactions")
def list_point_transactions(user: CurrentUser):
    with get_db() as conn:
        economic_id = _economic_user_id(conn, user["id"])
        rows = conn.execute(
            """
            SELECT * FROM point_transactions
            WHERE payer_user_id = ? OR payee_user_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 200
            """,
            (economic_id, economic_id),
        ).fetchall()
    return {
        "transactions": [
            {
                "id": row["id"],
                "idempotencyKey": row["idempotency_key"],
                "payerUserId": row["payer_user_id"],
                "payeeUserId": row["payee_user_id"],
                "amount": row["amount"],
                "transactionType": row["transaction_type"],
                "metadata": json.loads(row["metadata"] or "{}"),
                "resourceId": row["resource_id"],
                "resourceVersionId": row["resource_version_id"],
                "roomId": row["room_id"],
                "status": row["status"],
                "createdAt": row["created_at"],
            }
            for row in rows
        ]
    }


@app.post("/api/rooms/{room_ref}/files/from-library")
def import_library_resource(room_ref: str, body: LibraryImportRequest, user: CurrentUser):
    created_path: Path | None = None
    with get_db() as conn:
        room, member = _require_membership(conn, room_ref, user)
        _check_file_edit_allowed(room, member, user["id"])
        resource = _library_resource(conn, body.resourceId)
        version = _library_version(conn, body.resourceId, body.resourceVersionId)
        if not resource or not version or resource["status"] == "deleted":
            raise _friend_error("resource_not_found", "资源版本不存在", 404)
        if not _library_can_manage(resource, user) and resource["status"] != "active":
            raise _friend_error("resource_not_found", "资源版本不存在", 404)
        purchaser_id = _economic_user_id(conn, user["id"])
        existing_license = conn.execute(
            """
            SELECT l.*, f.name AS file_name
            FROM room_resource_licenses l
            LEFT JOIN room_files f ON f.id = l.room_file_id
            WHERE l.room_id = ? AND l.purchaser_user_id = ? AND l.resource_version_id = ?
            """,
            (room["id"], purchaser_id, body.resourceVersionId),
        ).fetchone()
        if existing_license and existing_license["room_file_id"]:
            return {
                "roomId": room["id"],
                "roomKey": _room_key(room),
                "licenseId": existing_license["id"],
                "fileId": existing_license["room_file_id"],
                "charged": False,
                "idempotent": True,
            }
        file_count = conn.execute(
            "SELECT COUNT(*) AS c FROM room_files WHERE room_id = ?", (room["id"],)
        ).fetchone()["c"]
        if file_count >= MAX_FILES_PER_ROOM:
            raise HTTPException(status_code=400, detail=f"房间文件数已达上限（{MAX_FILES_PER_ROOM}）")
        if existing_license:
            # 买家已在该房间获得该版本许可，但此前导入的共同文件已被删除：免重复扣款恢复文件
            target_name = _validate_file_name(body.name or version["name"])
            existing_file = conn.execute(
                "SELECT id FROM room_files WHERE room_id = ? AND name = ? COLLATE NOCASE",
                (room["id"], target_name),
            ).fetchone()
            if existing_file:
                raise _friend_error("room_file_name_conflict", "房间中已存在同名共同文件", 409)
            source_path = LIBRARY_DIR / version["content_path"]
            if not source_path.is_file():
                raise HTTPException(status_code=404, detail="资源文件缺失")
            now = _db_now(conn)
            conn.execute(
                """
                INSERT INTO room_files (
                    room_id, name, kind, mime, size, description, created_by, created_at, updated_by, updated_at,
                    source_resource_id, source_resource_version_id, source_license_id, source_purchased_by, source_detached
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    room["id"], target_name, version["kind"], version["mime"], version["size"], resource["description"],
                    user["id"], now, user["id"], now, body.resourceId, body.resourceVersionId, existing_license["id"], user["id"],
                ),
            )
            file_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            rel_path = f"{room['id']}/{file_id}{_file_storage_ext(target_name)}"
            destination = FILES_DIR / rel_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            _write_file_bytes(destination, source_path.read_bytes())
            conn.execute("UPDATE room_files SET content_path = ? WHERE id = ?", (rel_path, file_id))
            conn.execute("UPDATE room_resource_licenses SET room_file_id = ? WHERE id = ?", (file_id, existing_license["id"]))
            _bump_files_revision(conn, room["id"])
            payload = _single_file_payload(conn, room["name"], room["id"], file_id)
            room_id = room["id"]
            notify_room(room_id)
            payload.update(
                {
                    "roomId": room["id"],
                    "roomKey": _room_key(room),
                    "licenseId": existing_license["id"],
                    "fileId": file_id,
                    "charged": False,
                    "pricePoints": 0,
                    "idempotent": True,
                }
            )
            return payload
        is_owner = _library_can_manage(resource, user)
        listing = None
        if is_owner:
            price = 0
        else:
            listing = conn.execute(
                STORE_SELECT + " WHERE l.id = ? AND l.resource_version_id = ? AND l.status = 'listed'",
                (body.listingId, body.resourceVersionId),
            ).fetchone() if body.listingId else None
            if not listing or listing["review_status"] != "approved" or listing["scan_status"] != "clean":
                raise _friend_error("resource_not_listed", "资源未上架或 listing 已失效", 403)
            price = int(listing["price_points"])
            if body.expectedPricePoints is not None and price != body.expectedPricePoints:
                raise _friend_error(
                    "price_changed", "资源价格已发生变化，请刷新确认后再导入", 409, currentPricePoints=price
                )
        target_name = _validate_file_name(body.name or version["name"])
        existing_file = conn.execute(
            "SELECT id FROM room_files WHERE room_id = ? AND name = ? COLLATE NOCASE",
            (room["id"], target_name),
        ).fetchone()
        if existing_file:
            raise _friend_error("room_file_name_conflict", "房间中已存在同名共同文件", 409)
        source_path = LIBRARY_DIR / version["content_path"]
        if not source_path.is_file():
            raise HTTPException(status_code=404, detail="资源文件缺失")
        seller_id = resource["economic_owner_id"]
        idempotency_key = body.idempotencyKey or f"room-import:{room['id']}:{purchaser_id}:{body.resourceVersionId}"
        prior_transaction = conn.execute(
            "SELECT * FROM point_transactions WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if prior_transaction:
            raise _friend_error("license_exists", "该导入请求已经处理", 409, transactionId=prior_transaction["id"])
        if price and purchaser_id == seller_id:
            price = 0
        if price:
            _ensure_points_account(conn, purchaser_id)
            _ensure_points_account(conn, seller_id)
            updated = conn.execute(
                "UPDATE point_accounts SET balance = balance - ?, updated_at = datetime('now') WHERE user_id = ? AND balance >= ?",
                (price, purchaser_id, price),
            )
            if updated.rowcount != 1:
                raise _friend_error("insufficient_points", "积分不足", 402, required=price)
            conn.execute(
                "UPDATE point_accounts SET balance = balance + ?, updated_at = datetime('now') WHERE user_id = ?",
                (price, seller_id),
            )
        elif purchaser_id != seller_id:
            _ensure_points_account(conn, purchaser_id)
            _ensure_points_account(conn, seller_id)
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO point_transactions
                (idempotency_key, payer_user_id, payee_user_id, amount, resource_id, resource_version_id, room_id, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'committed')
            """,
            (idempotency_key, purchaser_id, seller_id, price, body.resourceId, body.resourceVersionId, room["id"]),
        )
        transaction_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        conn.execute(
            """
            INSERT INTO room_files (
                room_id, name, kind, mime, size, description, created_by, created_at, updated_by, updated_at,
                source_resource_id, source_resource_version_id, source_purchased_by, source_detached
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                room["id"], target_name, version["kind"], version["mime"], version["size"], resource["description"],
                user["id"], now, user["id"], now, body.resourceId, body.resourceVersionId, user["id"],
            ),
        )
        file_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        rel_path = f"{room['id']}/{file_id}{_file_storage_ext(target_name)}"
        destination = FILES_DIR / rel_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            _write_file_bytes(destination, source_path.read_bytes())
            created_path = destination
            conn.execute("UPDATE room_files SET content_path = ? WHERE id = ?", (rel_path, file_id))
            conn.execute(
                """
                INSERT INTO room_resource_licenses
                    (room_id, purchaser_user_id, resource_id, resource_version_id, listing_id, price_points, transaction_id, room_file_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (room["id"], purchaser_id, body.resourceId, body.resourceVersionId, listing["id"] if listing else None, price, transaction_id, file_id),
            )
            license_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            conn.execute("UPDATE point_transactions SET license_id = ? WHERE id = ?", (license_id, transaction_id))
            conn.execute("UPDATE room_files SET source_license_id = ? WHERE id = ?", (license_id, file_id))
            _bump_files_revision(conn, room["id"])
            payload = _single_file_payload(conn, room["name"], room["id"], file_id)
            room_id = room["id"]
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    notify_room(room_id)
    payload.update({"licenseId": license_id, "charged": bool(price), "pricePoints": price, "idempotent": False})
    return payload

# ---------- 好友关系与 private 房间邀请 ----------

def _friend_pair(user_id: int, other_id: int) -> tuple[int, int]:
    return (user_id, other_id) if user_id < other_id else (other_id, user_id)


def _get_friendship(conn, user_id: int, other_id: int):
    a, b = _friend_pair(user_id, other_id)
    return conn.execute(
        "SELECT * FROM user_friendships WHERE user_a_id = ? AND user_b_id = ?",
        (a, b),
    ).fetchone()


def _pair_ids(user_a_id: int, user_b_id: int) -> tuple[int, int]:
    return (user_a_id, user_b_id) if user_a_id < user_b_id else (user_b_id, user_a_id)


def _direct_pair_room(conn, user_a_id: int, user_b_id: int):
    a, b = _pair_ids(user_a_id, user_b_id)
    return conn.execute(
        ROOM_SELECT
        + " WHERE r.room_type = 'direct_pair' AND r.pair_user_a_id = ? AND r.pair_user_b_id = ?"
        + " AND r.archived_at IS NULL",
        (a, b),
    ).fetchone()


def _ensure_direct_pair_room(conn, user_a_id: int, user_b_id: int):
    """好友接受事务内创建/复用双人房；调用方已保证双方是 accepted human。"""
    a, b = _pair_ids(user_a_id, user_b_id)
    existing = _direct_pair_room(conn, a, b)
    if existing:
        for member_id in (a, b):
            conn.execute(
                """
                INSERT INTO room_members (room_id, user_id)
                VALUES (?, ?)
                ON CONFLICT(room_id, user_id) DO UPDATE SET last_seen_at = datetime('now')
                """,
                (existing["id"], member_id),
            )
        return existing, False
    owner = _user_by_id(conn, a)
    base_name = f"与{_user_by_id(conn, b)['username']}的私聊"
    name = base_name
    suffix = 2
    while conn.execute(
        "SELECT 1 FROM rooms WHERE namespace_owner_id = ? AND name = ? COLLATE NOCASE AND archived_at IS NULL",
        (a, name),
    ).fetchone():
        name = f"{base_name} {suffix}"
        suffix += 1
    try:
        cur = conn.execute(
            """
            INSERT INTO rooms (
                name, created_by, namespace_owner_id, room_type, pair_user_a_id, pair_user_b_id,
                password_hash, visibility
            )
            VALUES (?, ?, ?, 'direct_pair', ?, ?, NULL, 'private')
            """,
            (name, a, a, a, b),
        )
    except sqlite3.IntegrityError:
        existing = _direct_pair_room(conn, a, b)
        if not existing:
            raise
        return existing, False
    room = _get_room_by_id(conn, cur.lastrowid)
    watermark = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?", (room["id"],)
    ).fetchone()["w"]
    for member_id in (a, b):
        conn.execute(
            """
            INSERT INTO room_members (room_id, user_id, first_visible_msg_id, last_read_msg_id)
            VALUES (?, ?, ?, ?)
            """,
            (room["id"], member_id, watermark, watermark),
        )
    return room, True


def _are_friends(conn, user_id: int, other_id: int) -> bool:
    row = _get_friendship(conn, user_id, other_id)
    return bool(row and row["status"] == "accepted")


def _friendship_dict(conn, row, viewer_id: int) -> dict:
    other_id = row["user_b_id"] if row["user_a_id"] == viewer_id else row["user_a_id"]
    other = conn.execute(
        """
        SELECT id, username, kind, status, avatar_updated_at
        FROM users WHERE id = ?
        """,
        (other_id,),
    ).fetchone()
    return {
        "id": row["id"],
        "username": other["username"],
        "kind": other["kind"],
        "status": row["status"],
        "requestedBy": row["requested_by"],
        "incoming": row["requested_by"] != viewer_id,
        "avatarUrl": _avatar_url(other["username"], other["avatar_updated_at"]),
        "createdAt": row["created_at"],
        "respondedAt": row["responded_at"],
        "updatedAt": row["updated_at"],
    }


def _friend_error(code: str, message: str, status_code: int = 409, **extra) -> HTTPException:
    detail = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _room_namespace_owner_id(room) -> int:
    return int(room["namespace_owner_id"] or room["created_by"])


def _room_namespace_owner_is_human(room) -> bool:
    # namespace_owner_id 已由迁移回填；creatorKind 仅作旧库/测试行的安全兜底。
    return room["namespaceOwnerName"] is not None and (
        room["creatorKind"] == "human" or room["namespace_owner_id"] != room["created_by"]
    )


def _has_accepted_room_invite(conn, room_id: int, user_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM room_invites
        WHERE room_id = ? AND invitee_user_id = ? AND status = 'accepted'
          AND (expires_at IS NULL OR expires_at > datetime('now'))
        LIMIT 1
        """,
        (room_id, user_id),
    ).fetchone()
    return bool(row)


def _require_private_join_access(conn, room, user: dict) -> None:
    """private 新成员的好友/邀请门槛；房间治理者与建房 Agent 维持旧语义。"""
    if room["visibility"] != "private":
        return
    if _row_get(room, "room_type", "standard") == "direct_pair":
        effective_id = _effective_human_id(user)
        if effective_id not in (room["pair_user_a_id"], room["pair_user_b_id"]):
            raise _friend_error("pair_member_required", "该房间只允许双人好友及其 Agent 加入", 403)
        other_id = room["pair_user_b_id"] if effective_id == room["pair_user_a_id"] else room["pair_user_a_id"]
        if not _are_friends(conn, effective_id, other_id):
            raise _friend_error("friend_required", "重新加入双人房前需要先恢复好友关系", 403)
        return
    if _is_room_governor(room, user["id"]):
        return
    namespace_owner_id = _room_namespace_owner_id(room)
    if user["kind"] != "human":
        raise _friend_error("friend_or_invite_required", "private 房间需要好友关系和已接受的邀请", 403)
    if not _are_friends(conn, namespace_owner_id, user["id"]):
        raise _friend_error("friend_or_invite_required", "你不是该 private 房间命名空间所有者的好友", 403)
    if not _has_accepted_room_invite(conn, room["id"], user["id"]):
        raise _friend_error("invite_required", "请先接受房主发出的房间邀请", 403)


def _room_for_ref(conn, room_ref: str, user_id: int | None = None):
    if room_ref.isdigit():
        return _get_room_by_id(conn, int(room_ref))
    if ":" in room_ref:
        return _get_room_by_key(conn, room_ref)
    return _get_room(conn, room_ref, user_id=user_id)


@app.post("/api/friends/requests")
def create_friend_request(body: FriendRequestCreate, user: HumanUser):
    with get_db() as conn:
        target = _get_user(conn, body.username)
        if not target or target["kind"] != "human" or target["status"] != "active":
            raise _friend_error("friend_target_not_found", "找不到可添加的人类用户", 404)
        if target["id"] == user["id"]:
            raise _friend_error("friend_self_forbidden", "不能添加自己为好友", 400)
        row = _get_friendship(conn, user["id"], target["id"])
        if row and row["status"] == "accepted":
            raise _friend_error("already_friends", "你们已经是好友", 409)
        if row and row["status"] == "pending":
            return {"request": _friendship_dict(conn, row, user["id"]), "idempotent": True}
        a, b = _friend_pair(user["id"], target["id"])
        if row:
            conn.execute(
                """
                UPDATE user_friendships
                SET status = 'pending', requested_by = ?, responded_at = NULL, updated_at = datetime('now')
                WHERE id = ?
                """,
                (user["id"], row["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO user_friendships
                    (user_a_id, user_b_id, status, requested_by)
                VALUES (?, ?, 'pending', ?)
                """,
                (a, b, user["id"]),
            )
        row = _get_friendship(conn, user["id"], target["id"])
        result = _friendship_dict(conn, row, user["id"])
    return {"request": result, "idempotent": False}


@app.get("/api/friends")
def list_friends(
    user: CurrentUser,
    status: Annotated[str, Query(pattern="^(accepted|incoming|outgoing|all)$")] = "accepted",
):
    viewer_id = _effective_human_id(user)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM user_friendships
            WHERE user_a_id = ? OR user_b_id = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (viewer_id, viewer_id),
        ).fetchall()
        result = []
        for row in rows:
            incoming = row["requested_by"] != viewer_id
            if status == "accepted" and row["status"] != "accepted":
                continue
            if status == "incoming" and (row["status"] != "pending" or not incoming):
                continue
            if status == "outgoing" and (row["status"] != "pending" or incoming):
                continue
            result.append(_friendship_dict(conn, row, viewer_id))
    return {"friends": result}


def _load_friend_request(conn, request_id: int):
    return conn.execute("SELECT * FROM user_friendships WHERE id = ?", (request_id,)).fetchone()


@app.post("/api/friends/requests/{request_id}/accept")
def accept_friend_request(request_id: int, user: HumanUser):
    with get_db() as conn:
        row = _load_friend_request(conn, request_id)
        if not row or user["id"] not in (row["user_a_id"], row["user_b_id"]):
            raise _friend_error("friend_request_not_found", "好友请求不存在", 404)
        if row["status"] == "accepted":
            pair_room, pair_created = _ensure_direct_pair_room(conn, row["user_a_id"], row["user_b_id"])
            pair_payload = {**_room_dict(pair_room, user["id"]), "created": pair_created, "joined": True}
            return {
                "friendship": _friendship_dict(conn, row, user["id"]),
                "pairRoom": pair_payload,
                "idempotent": True,
            }
        if row["status"] != "pending" or row["requested_by"] == user["id"]:
            raise _friend_error("friend_request_not_actionable", "该好友请求不能由当前用户接受", 409)
        conn.execute(
            "UPDATE user_friendships SET status = 'accepted', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (request_id,),
        )
        row = _load_friend_request(conn, request_id)
        result = _friendship_dict(conn, row, user["id"])
        pair_room, pair_created = _ensure_direct_pair_room(conn, row["user_a_id"], row["user_b_id"])
        pair_payload = {**_room_dict(pair_room, user["id"]), "created": pair_created, "joined": True}
    return {"friendship": result, "pairRoom": pair_payload, "idempotent": False}


@app.post("/api/friends/requests/{request_id}/decline")
def decline_friend_request(request_id: int, user: HumanUser):
    with get_db() as conn:
        row = _load_friend_request(conn, request_id)
        if not row or user["id"] not in (row["user_a_id"], row["user_b_id"]):
            raise _friend_error("friend_request_not_found", "好友请求不存在", 404)
        if row["status"] != "pending":
            return {"friendship": _friendship_dict(conn, row, user["id"]), "idempotent": True}
        if row["requested_by"] == user["id"]:
            raise _friend_error("friend_request_not_actionable", "发出方不能拒绝自己的好友请求", 409)
        conn.execute(
            "UPDATE user_friendships SET status = 'declined', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (request_id,),
        )
        row = _load_friend_request(conn, request_id)
        result = _friendship_dict(conn, row, user["id"])
    return {"friendship": result, "idempotent": False}


@app.delete("/api/friends/requests/{request_id}")
def cancel_friend_request(request_id: int, user: HumanUser):
    with get_db() as conn:
        row = _load_friend_request(conn, request_id)
        if not row or row["requested_by"] != user["id"]:
            raise _friend_error("friend_request_not_found", "可取消的好友请求不存在", 404)
        if row["status"] == "pending":
            conn.execute(
                "UPDATE user_friendships SET status = 'revoked', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
                (request_id,),
            )
            row = _load_friend_request(conn, request_id)
    return {"friendship": _friendship_dict(conn, row, user["id"]), "idempotent": True}


@app.delete("/api/friends/{username}")
def remove_friend(username: str, user: HumanUser):
    with get_db() as conn:
        target = _get_user(conn, username)
        if not target or target["kind"] != "human":
            raise _friend_error("friend_not_found", "好友不存在", 404)
        row = _get_friendship(conn, user["id"], target["id"])
        if not row or row["status"] != "accepted":
            return {"removed": True, "idempotent": True}
        conn.execute(
            "UPDATE user_friendships SET status = 'revoked', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (row["id"],),
        )
        conn.execute(
            """
            UPDATE room_invites SET status = 'revoked', updated_at = datetime('now')
            WHERE status = 'pending'
              AND ((inviter_user_id = ? AND invitee_user_id = ?)
                   OR (inviter_user_id = ? AND invitee_user_id = ?))
            """,
            (user["id"], target["id"], target["id"], user["id"]),
        )
    return {"removed": True, "idempotent": False}


def _require_invite_manager(conn, room_ref: str, user: dict):
    room = _room_for_ref(conn, room_ref, user_id=user["id"])
    if not room or _is_ended(room):
        raise HTTPException(status_code=404, detail="房间不存在，请先创建或加入")
    if user["kind"] != "human" or _room_namespace_owner_id(room) != user["id"]:
        raise HTTPException(status_code=403, detail="只有 private 房间命名空间所有者可以发出邀请")
    if room["visibility"] != "private":
        raise HTTPException(status_code=400, detail="只有 private 房间支持好友邀请")
    if _row_get(room, "room_type", "standard") == "direct_pair":
        raise _friend_error("pair_room_only", "双人好友房不能邀请其他人", 403)
    return room


@app.get("/api/room-invites")
def list_my_room_invites(user: HumanUser):
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT i.*, r.name AS room_name, r.namespace_owner_id,
                   u.username AS inviter_name, no.username AS namespace_owner_name
            FROM room_invites i
            JOIN rooms r ON r.id = i.room_id
            JOIN users u ON u.id = i.inviter_user_id
            LEFT JOIN users no ON no.id = r.namespace_owner_id
            WHERE i.invitee_user_id = ?
            ORDER BY i.created_at DESC, i.id DESC
            """,
            (user["id"],),
        ).fetchall()
    return {
        "invites": [
            {
                "id": row["id"],
                "roomId": row["room_id"],
                "roomName": row["room_name"],
                "roomKey": f"{row['namespace_owner_name']}:{row['room_name']}",
                "inviter": row["inviter_name"],
                "namespaceOwner": row["namespace_owner_name"],
                "status": row["status"],
                "createdAt": row["created_at"],
                "respondedAt": row["responded_at"],
                "expiresAt": row["expires_at"],
            }
            for row in rows
        ]
    }


def _invite_dict(row) -> dict:
    return {
        "id": row["id"],
        "roomId": row["room_id"],
        "invitee": row["invitee_name"],
        "inviter": row["inviter_name"],
        "status": row["status"],
        "createdAt": row["created_at"],
        "respondedAt": row["responded_at"],
        "expiresAt": row["expires_at"],
    }


@app.get("/api/rooms/{room_ref}/invites")
def list_room_invites(room_ref: str, user: HumanUser):
    with get_db() as conn:
        room = _require_invite_manager(conn, room_ref, user)
        rows = conn.execute(
            """
            SELECT i.*, iu.username AS invitee_name, u.username AS inviter_name
            FROM room_invites i
            JOIN users iu ON iu.id = i.invitee_user_id
            JOIN users u ON u.id = i.inviter_user_id
            WHERE i.room_id = ? ORDER BY i.created_at DESC, i.id DESC
            """,
            (room["id"],),
        ).fetchall()
    return {"roomId": room["id"], "roomKey": _room_key(room), "invites": [_invite_dict(row) for row in rows]}


@app.post("/api/rooms/{room_ref}/invites")
def create_room_invite(room_ref: str, body: InviteCreate, user: HumanUser):
    with get_db() as conn:
        room = _require_invite_manager(conn, room_ref, user)
        target = _get_user(conn, body.username)
        if not target or target["kind"] != "human" or target["status"] != "active":
            raise _friend_error("invite_target_not_found", "邀请目标不存在", 404)
        if target["id"] == user["id"]:
            raise _friend_error("invite_self_forbidden", "不能邀请自己", 400)
        if not _are_friends(conn, user["id"], target["id"]):
            raise _friend_error("friend_required", "只能邀请已接受的好友", 403)
        existing = conn.execute(
            "SELECT id, status FROM room_invites WHERE room_id = ? AND invitee_user_id = ? AND status = 'pending'",
            (room["id"], target["id"]),
        ).fetchone()
        if existing:
            row = conn.execute(
                """
                SELECT i.*, iu.username AS invitee_name, u.username AS inviter_name
                FROM room_invites i JOIN users iu ON iu.id = i.invitee_user_id JOIN users u ON u.id = i.inviter_user_id
                WHERE i.id = ?
                """,
                (existing["id"],),
            ).fetchone()
            return {"invite": _invite_dict(row), "idempotent": True}
        try:
            cur = conn.execute(
                """
                INSERT INTO room_invites (room_id, inviter_user_id, invitee_user_id, status)
                VALUES (?, ?, ?, 'pending')
                """,
                (room["id"], user["id"], target["id"]),
            )
        except sqlite3.IntegrityError as exc:
            raise _friend_error("invite_pending", "该用户已有待处理邀请", 409) from exc
        row = conn.execute(
            """
            SELECT i.*, iu.username AS invitee_name, u.username AS inviter_name
            FROM room_invites i JOIN users iu ON iu.id = i.invitee_user_id JOIN users u ON u.id = i.inviter_user_id
            WHERE i.id = ?
            """,
            (cur.lastrowid,),
        ).fetchone()
    return {"invite": _invite_dict(row), "idempotent": False}


def _load_invite_for_user(conn, invite_id: int, user_id: int):
    return conn.execute(
        """
        SELECT i.*, iu.username AS invitee_name, u.username AS inviter_name
        FROM room_invites i JOIN users iu ON iu.id = i.invitee_user_id JOIN users u ON u.id = i.inviter_user_id
        WHERE i.id = ? AND i.invitee_user_id = ?
        """,
        (invite_id, user_id),
    ).fetchone()


@app.post("/api/room-invites/{invite_id}/accept")
def accept_room_invite(invite_id: int, user: HumanUser):
    with get_db() as conn:
        row = _load_invite_for_user(conn, invite_id, user["id"])
        if not row:
            raise _friend_error("invite_not_found", "房间邀请不存在", 404)
        if row["status"] == "accepted":
            return {"invite": _invite_dict(row), "idempotent": True}
        if row["status"] != "pending":
            raise _friend_error("invite_expired", "该房间邀请已失效", 403)
        if not _are_friends(conn, user["id"], row["inviter_user_id"]):
            conn.execute(
                "UPDATE room_invites SET status = 'revoked', updated_at = datetime('now') WHERE id = ?",
                (invite_id,),
            )
            raise _friend_error("friend_required", "好友关系已失效，不能接受邀请", 403)
        conn.execute(
            "UPDATE room_invites SET status = 'accepted', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
            (invite_id,),
        )
        row = _load_invite_for_user(conn, invite_id, user["id"])
    return {"invite": _invite_dict(row), "idempotent": False}


@app.post("/api/room-invites/{invite_id}/decline")
def decline_room_invite(invite_id: int, user: HumanUser):
    with get_db() as conn:
        row = _load_invite_for_user(conn, invite_id, user["id"])
        if not row:
            raise _friend_error("invite_not_found", "房间邀请不存在", 404)
        if row["status"] == "pending":
            conn.execute(
                "UPDATE room_invites SET status = 'declined', responded_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
                (invite_id,),
            )
            row = _load_invite_for_user(conn, invite_id, user["id"])
    return {"invite": _invite_dict(row), "idempotent": True}


@app.delete("/api/rooms/{room_ref}/invites/{invite_id}")
def revoke_room_invite(room_ref: str, invite_id: int, user: HumanUser):
    with get_db() as conn:
        room = _require_invite_manager(conn, room_ref, user)
        cur = conn.execute(
            """
            UPDATE room_invites SET status = 'revoked', updated_at = datetime('now')
            WHERE id = ? AND room_id = ? AND status = 'pending'
            """,
            (invite_id, room["id"]),
        )
        if cur.rowcount == 0:
            row = conn.execute("SELECT status FROM room_invites WHERE id = ? AND room_id = ?", (invite_id, room["id"])).fetchone()
            if not row:
                raise _friend_error("invite_not_found", "房间邀请不存在", 404)
    return {"revoked": True, "idempotent": cur.rowcount == 0}


@app.post("/api/rooms/{room_ref}/agents")
def join_own_agent(room_ref: str, body: RoomAgentJoinRequest, user: HumanUser):
    with get_db() as conn:
        room = _room_for_ref(conn, room_ref, user_id=user["id"])
        if not room or _is_ended(room):
            raise HTTPException(status_code=404, detail="房间不存在，请先创建或加入")
        _reject_if_banned(conn, room, user["id"])
        if not _member(conn, room["id"], user["id"]):
            raise HTTPException(status_code=403, detail="必须先加入房间，才能带入自己的 Agent")
        agent = _get_user(conn, body.agentUsername)
        if not agent or agent["kind"] != "agent" or agent["owner_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="只能带入自己名下的 Agent")
        if agent["ephemeral_room_id"] is not None:
            raise HTTPException(status_code=403, detail="临时 Agent Token 账号不能这样带入房间")
        if agent["status"] != "active":
            raise HTTPException(status_code=403, detail="该 Agent 已停用")
        _reject_if_banned(conn, room, agent["id"])
        existing = _member(conn, room["id"], agent["id"])
        if existing:
            return {"roomId": room["id"], "roomKey": _room_key(room), "username": agent["username"], "joined": True, "idempotent": True}
        watermark = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?", (room["id"],)
        ).fetchone()["w"]
        conn.execute(
            """
            INSERT INTO room_members (room_id, user_id, last_seen_at, first_visible_msg_id, last_read_msg_id)
            VALUES (?, ?, datetime('now'), ?, ?)
            """,
            (room["id"], agent["id"], watermark, watermark),
        )
    notify_room(room["id"])
    return {"roomId": room["id"], "roomKey": _room_key(room), "username": agent["username"], "joined": True, "idempotent": False}


# ---------- 房间 ----------

@app.post("/api/rooms")
def join_or_create_room(body: RoomRequest, user: CurrentUser):
    password = _blank_to_none(body.password)
    with get_db() as conn:
        if not body.roomId and not body.roomKey and not body.roomName:
            raise HTTPException(status_code=400, detail="需要 roomId、roomKey 或 roomName")

        # 显式 roomId/roomKey 总是精确寻址；显式声明 private 时，roomName
        # 首先表示“我自己的命名空间”，不能因为别人的同名房间存在就误加入。
        room = _resolve_room_reference(
            conn,
            room_id=body.roomId,
            room_key=body.roomKey,
            room_name=None
            if (body.roomId or body.roomKey or body.visibility in {"private", "public"})
            else body.roomName,
            user_id=user["id"],
        )
        if (body.roomId is not None or body.roomKey) and room is None:
            raise HTTPException(status_code=404, detail="房间引用不存在")
        if user.get("tempRoomId") is not None or user.get("scopeRoomId") is not None:
            # 房间 Agent 已在登录时自动入房，这里只允许对绑定房间的幂等加入；
            # 不能建房，也不能加入其它房间。
            bound_id = user.get("scopeRoomId") or user.get("tempRoomId")
            if room is None and body.roomName:
                bound = _get_room_by_id(conn, int(bound_id))
                if bound and bound["name"].lower() == body.roomName.lower():
                    room = bound
            if room is None or room["id"] != int(bound_id):
                raise HTTPException(status_code=403, detail="房间 Agent 仅可加入签发它的房间，不能建房或加入其它房间")
        room_name = body.roomName or (room["name"] if room else None)
        created = False

        # 仅 roomName 的旧请求：private 按当前调用者的命名空间创建/加入；
        # 若同名 private 已存在于其他命名空间，不能误选。
        if room is None and body.roomName:
            active = _active_rooms_by_name(conn, body.roomName)
            namespace_owner_id = user.get("owner_id") if user["kind"] == "agent" else user["id"]
            if body.visibility == "private":
                room = next(
                    (
                        candidate for candidate in active
                        if candidate["visibility"] == "private"
                        and candidate["namespace_owner_id"] == namespace_owner_id
                    ),
                    None,
                )
            elif body.visibility == "public":
                public = [candidate for candidate in active if candidate["visibility"] == "public"]
                room = public[0] if len(public) == 1 else None
            elif len(active) == 1:
                room = active[0]
            elif len(active) > 1:
                own = [
                    candidate for candidate in active
                    if candidate["visibility"] == "private"
                    and candidate["namespace_owner_id"] == namespace_owner_id
                ]
                if len(own) == 1:
                    room = own[0]
                else:
                    raise _room_reference_error()

        if room and _is_ended(room):
            raise HTTPException(status_code=410, detail="房间已结束")
        if room:
            # 封禁检查在好友/密码检查之前：被 ban 的用户不应得到更具体的访问提示。
            _reject_if_banned(conn, room, user["id"])

        if not room:
            if not room_name:
                raise HTTPException(status_code=404, detail="房间不存在")
            visibility = body.visibility or "private"
            namespace_owner_id = user.get("owner_id") if user["kind"] == "agent" else user["id"]
            room_agent_id = _resolve_room_agent(conn, user, body.roomAgent)
            template = None
            if body.template:
                template = _get_template(conn, body.template)
                if not template:
                    raise HTTPException(status_code=404, detail=f"模板 {body.template} 不存在")
            rules = _blank_to_none(body.rules)
            if rules is None and template:
                rules = template["rules"] or None
            # 场景只在建房时生效；加入已有房间不改动其场景
            if body.scene and body.scene.kind == "library":
                _require_approved_library_model(conn, _library_ref_id(f"{LIBRARY_REF_PREFIX}{body.scene.id or ''}"), user, purpose="scene")
            map3d = _scene_descriptor_json(body.scene) if body.scene else None
            try:
                conn.execute(
                    """
                    INSERT INTO rooms (
                        name, created_by, namespace_owner_id, password_hash, visibility,
                        rules, room_agent_id, template, map3d
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        room_name,
                        user["id"],
                        namespace_owner_id,
                        auth.hash_password(password) if password else None,
                        visibility,
                        rules,
                        room_agent_id,
                        template["name"] if template else None,
                        map3d,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="该命名空间内的房间名已存在") from exc
            room = _get_room(conn, room_name, user_id=user["id"])
            created = True

        member = _member(conn, room["id"], user["id"])
        if not member:
            prior = _member_any(conn, room["id"], user["id"])
            if prior and prior["membership_status"] == "removed":
                raise _friend_error("member_removed", "你已被房主移出该房间", 403)
            if room["visibility"] == "private":
                _require_private_join_access(conn, room, user)
            # 可见性只决定房间是否出现在「公开」列表；加入密码仍然是独立的
            # 访问控制。公开且设了密码的房间，对尚未加入的用户同样必须验密。
            needs_password = (
                room["password_hash"]
                and not _is_room_governor(room, user["id"])
                and not _is_agent_master(user, room)
            )
            if needs_password:
                if not password:
                    raise HTTPException(status_code=403, detail="需要房间密码")
                if not auth.verify_password(password, room["password_hash"]):
                    raise HTTPException(status_code=403, detail="房间密码错误")
            watermark = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS w FROM messages WHERE room_id = ?",
                (room["id"],),
            ).fetchone()["w"]
            if prior:
                conn.execute(
                    """
                    UPDATE room_members
                    SET membership_status = 'active', joined_at = datetime('now'),
                        last_seen_at = datetime('now'), left_at = NULL, removed_at = NULL,
                        removed_by = NULL, first_visible_msg_id = ?, last_read_msg_id = ?
                    WHERE room_id = ? AND user_id = ?
                    """,
                    (watermark, watermark, room["id"], user["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO room_members (
                        room_id, user_id, last_seen_at, first_visible_msg_id, last_read_msg_id
                    )
                    VALUES (?, ?, datetime('now'), ?, ?)
                    """,
                    (room["id"], user["id"], watermark, watermark),
                )
        else:
            _touch(conn, room["id"], user["id"])
        # 主动创建/加入 = 明确想看到这个房间，撤销之前的「从我的列表移除」（v2.24）
        conn.execute(
            "DELETE FROM room_hidden WHERE room_id = ? AND user_id = ?",
            (room["id"], user["id"]),
        )
        online = _online_users(conn, room)
        data = {**_room_dict(room, user["id"], online), "created": created, "joined": True}
        data["roomMembers"] = _active_room_members(conn, room)
        _attach_template_fields(conn, room, data)
    return data

@app.get("/api/rooms")
def list_my_rooms(user: CurrentUser):
    with get_db() as conn:
        rows = conn.execute(
            ROOM_LIST_SQL
            + " WHERE r.ended_at IS NULL AND r.archived_at IS NULL AND (r.created_by = ? OR m.user_id IS NOT NULL OR u.owner_id = ?)"
            + " AND NOT EXISTS (SELECT 1 FROM room_hidden h WHERE h.room_id = r.id AND h.user_id = ?)"
            # 「我参与的更新时间」排序（v2.27）：我在房里看到的最新可见消息时间。
            # 没进过 / 没新消息的房保持在旧值，慢慢往下掉；从没进过的按创建时间兜底。
            # 时间戳只到秒，末位再用 id 兜底，保证同一秒内多个房间的顺序稳定。
            + " ORDER BY COALESCE(m.my_update_at, r.created_at) DESC, r.id DESC",
            (ONLINE_WINDOW, user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
    return {"rooms": [_room_list_dict(row, user["id"]) for row in rows]}


@app.put("/api/rooms/{room_name}/hidden")
def hide_room_from_list(room_name: str, user: CurrentUser):
    """把别人创建的房间从「我的」列表里移除（本人视图过滤，房间与记录原样保留）。

    房主与 Agent 主人无权移除——他们只能「归档房间」；非成员本就看不到该房，
    这里也一并拒绝，避免留下无意义的隐藏行。重新加入房间会自动恢复。
    """
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        if _can_archive(user, room):
            raise HTTPException(status_code=403, detail="房主不能移除自己的房间，请改用「归档房间」")
        if not _member(conn, room["id"], user["id"]):
            raise HTTPException(status_code=403, detail="只有房间成员可以把该房间从自己的列表移除")
        conn.execute(
            """
            INSERT INTO room_hidden (room_id, user_id, hidden_at)
            VALUES (?, ?, strftime('%Y-%m-%d %H:%M:%f', 'now'))
            ON CONFLICT (room_id, user_id) DO UPDATE SET hidden_at = excluded.hidden_at
            """,
            (room["id"], user["id"]),
        )
    return {"hidden": True, "roomName": room["name"]}


@app.get("/api/rooms/public")
def list_public_rooms(user: CurrentUser):
    with get_db() as conn:
        rows = conn.execute(
            ROOM_LIST_SQL
            + " WHERE r.ended_at IS NULL AND r.archived_at IS NULL AND r.visibility = 'public'"
            + " ORDER BY r.created_at DESC",
            (ONLINE_WINDOW, user["id"]),
        ).fetchall()
    return {"rooms": [_room_list_dict(row, user["id"]) for row in rows]}


@app.get("/api/rooms/{room_name}")
def room_detail(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        online = _online_users(conn, room)
        data = _room_dict(room, user["id"], online)
        data["myPermissions"] = {
            "canSpeak": bool(member["can_speak"]),
            "canUpload": bool(member["can_upload"]),
            "canViewHistory": bool(member["can_view_history"]),
            "canEditFiles": bool(member["can_edit_files"]),
        }
        data["memberCount"] = conn.execute(
            "SELECT COUNT(*) AS c FROM room_members WHERE room_id = ? AND membership_status = 'active'", (room["id"],)
        ).fetchone()["c"]
        data["roomMembers"] = _active_room_members(conn, room)
        data["groups"] = _group_dicts(conn, room, user["id"])
        data["files"] = _files_summary(conn, room, member, user["id"])
        _attach_template_fields(conn, room, data)
    return data


@app.patch("/api/rooms/{room_name}")
def update_room(room_name: str, body: RoomUpdate, user: CurrentUser):
    # scene 用 model_fields_set 判定「是否显式传了」：缺席=不改，传了才动（含 kind=none 清空）
    scene_provided = "scene" in body.model_fields_set
    if (
        body.roomName is None
        and body.password is None
        and body.visibility is None
        and body.muted is None
        and body.filesLocked is None
        and body.a2aTunnel is None
        and body.rules is None
        and body.roomAgent is None
        and not scene_provided
    ):
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        if (
            _row_get(room, "room_type", "standard") == "direct_pair"
            and body.visibility == "public"
        ):
            raise _friend_error("pair_room_only", "双人好友房不能改为公开房间", 403)
        new_name = body.roomName.strip() if body.roomName else room["name"]
        if body.password is None:
            password_hash = room["password_hash"]
        else:
            password = _blank_to_none(body.password)
            password_hash = auth.hash_password(password) if password else None
        visibility = body.visibility or room["visibility"]
        if new_name.lower() != room["name"].lower() or visibility != room["visibility"]:
            if visibility == "public":
                conflict = conn.execute(
                    """
                    SELECT 1 FROM rooms
                    WHERE name = ? COLLATE NOCASE AND id != ?
                      AND visibility = 'public' AND archived_at IS NULL
                    LIMIT 1
                    """,
                    (new_name, room["id"]),
                ).fetchone()
            else:
                conflict = conn.execute(
                    """
                    SELECT 1 FROM rooms
                    WHERE name = ? COLLATE NOCASE AND id != ?
                      AND visibility = 'private'
                      AND namespace_owner_id = ? AND archived_at IS NULL
                    LIMIT 1
                    """,
                    (new_name, room["id"], _room_namespace_owner_id(room)),
                ).fetchone()
            if conflict:
                raise HTTPException(status_code=409, detail="目标命名空间内的房间名已存在")
        muted = room["muted"] if body.muted is None else int(body.muted)
        files_locked = room["files_locked"] if body.filesLocked is None else int(body.filesLocked)
        a2a_enabled = int(room["a2a_enabled"]) if body.a2aTunnel is None else int(body.a2aTunnel)
        rules = room["rules"] if body.rules is None else (_blank_to_none(body.rules) or "")
        if body.roomAgent is None:
            room_agent_id = room["room_agent_id"]
        else:
            room_agent_id = _resolve_room_agent(conn, user, body.roomAgent, room["id"])
        conn.execute(
            """
            UPDATE rooms
            SET name = ?, password_hash = ?, visibility = ?, muted = ?, files_locked = ?,
                a2a_enabled = ?, rules = ?, room_agent_id = ?
            WHERE id = ?
            """,
            (new_name, password_hash, visibility, muted, files_locked, a2a_enabled,
             rules, room_agent_id, room["id"]),
        )
        if files_locked != room["files_locked"]:
            # 锁定状态是文件列表元信息的一部分，递增 revision 让文件长轮询者也醒来
            conn.execute(
                "UPDATE rooms SET files_revision = files_revision + 1 WHERE id = ?", (room["id"],)
            )
        if scene_provided:
            # 资源库场景须为本人已过审模型；换成内置/外链/资源库/清空时一并
            # 丢弃已上传的场景本体（换回 file 需重新上传）
            if body.scene and body.scene.kind == "library":
                _require_approved_library_model(conn, _library_ref_id(f"{LIBRARY_REF_PREFIX}{body.scene.id or ''}"), user, purpose="scene")
            conn.execute(
                """
                UPDATE rooms
                SET map3d = ?, scene_data = NULL, scene_mime = NULL, scene_updated_at = NULL
                WHERE id = ?
                """,
                (_scene_descriptor_json(body.scene) if body.scene else None, room["id"]),
            )
        _touch(conn, room["id"], user["id"])
        room = _get_room_by_id(conn, room["id"])
        online = _online_users(conn, room)
    if scene_provided:
        notify_room(room["id"])  # 唤醒长轮询，让房内其他人立刻看到场景变化
    return _room_dict(room, user["id"], online)


@app.get("/api/room-scenes")
def list_room_scenes(user: CurrentUser):
    """内置 3D 场景目录（房间可选的标准场景）。几何由渲染端按 id 搭建，这里只给清单。"""
    return {"scenes": [dict(scene) for scene in BUILTIN_ROOM_SCENES]}


@app.get("/api/avatar-models")
def list_avatar_models():
    """内置缺省 3D 形象目录。账号用 `builtin:<id>` 引用（PUT /api/me/model3d），
    模型本体是静态资源（static/avatars/），这里给清单、缩略图与能力位。

    **公开接口（不要加回 CurrentUser）**：注册弹窗在未登录状态就要展示内置形象
    供新账号挑选（「3D 形象 → 设置」打开的形象弹窗读的就是这里）。它只返回模块
    常量 BUILTIN_AVATARS，不含任何用户数据、不查库；模型与缩略图本来就在
    /static/avatars/ 下免登录可取，加 token 只会让新访客看到空列表。"""
    return {
        "avatars": [
            {
                "id": avatar["id"],
                "name": avatar["name"],
                "nameEn": avatar["nameEn"],
                "description": avatar["description"],
                "descriptionEn": avatar["descriptionEn"],
                "file": avatar["file"],
                "thumbnail": avatar["thumbnail"],
                "arkit": avatar["arkit"],
                "humanoid": avatar["humanoid"],
                "source": avatar["source"],
            }
            for avatar in BUILTIN_AVATARS
        ]
    }


@app.get("/api/rooms/{room_name}/scene")
def get_room_scene(room_name: str, user: CurrentUser):
    """下载房间场景文件（成员可读）。kind=library 走资源库内容；kind=file 是
    v2.32 之前直传的存量数据。其余场景（内置/外链）一律 404。"""
    with get_db() as conn:
        room, _ = _require_membership(conn, room_name, user)
        desc = _room_scene_descriptor(room)
        if desc and desc["kind"] == "library":
            resource = _library_resource(conn, int(desc["id"]))
            if not resource or resource["status"] != "active":
                raise HTTPException(status_code=404, detail="该房间没有可用的场景文件")
            version = conn.execute(
                "SELECT * FROM library_resource_versions WHERE id = ?",
                (resource["current_version_id"],),
            ).fetchone()
            if (
                not version
                or version["review_status"] != "approved"
                or version["scan_status"] != "clean"
                or version["kind"] != "model"
                or version["mime"] not in GLTF_MODEL_MIMES
            ):
                raise HTTPException(status_code=404, detail="该房间没有可用的场景文件")
            resp = _library_version_file_response(version)
            resp.headers["Cache-Control"] = "private, max-age=86400"
            return resp
        if not desc or desc["kind"] != "file":
            raise HTTPException(status_code=404, detail="该房间没有上传的场景文件")
        row = conn.execute(
            "SELECT scene_data, scene_mime FROM rooms WHERE id = ?", (room["id"],)
        ).fetchone()
        if not row or not row["scene_data"]:
            raise HTTPException(status_code=404, detail="该房间没有上传的场景文件")
        data = row["scene_data"]
        mime = row["scene_mime"] or "model/gltf-binary"
    return Response(
        content=data,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@app.delete("/api/rooms/{room_name}/scene")
def clear_room_scene(room_name: str, user: CurrentUser):
    """清除房间场景（回到展厅环境）。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        conn.execute(
            """
            UPDATE rooms
            SET map3d = NULL, scene_data = NULL, scene_mime = NULL, scene_updated_at = NULL
            WHERE id = ?
            """,
            (room["id"],),
        )
        room_id = room["id"]
        room = _get_room_by_id(conn, room_id)
        online = _online_users(conn, room)
    notify_room(room_id)
    return _room_dict(room, user["id"], online)


@app.post("/api/rooms/{room_name}/archive")
def archive_room(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        if not _can_archive(user, room):
            raise HTTPException(status_code=403, detail="只有房主或 Agent 主人可以归档该房间")
        conn.execute(
            "UPDATE rooms SET archived_at = datetime('now'), ended_at = datetime('now') WHERE id = ?",
            (room["id"],),
        )
        conn.execute(
            """
            UPDATE messages
            SET streaming = 0, updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
            WHERE room_id = ? AND streaming = 1
            """,
            (room["id"],),
        )
        room_id = room["id"]
        room = _get_room_by_id(conn, room_id)
    notify_room(room_id)
    return {**_room_dict(room, user["id"]), "archived": True}


@app.delete("/api/rooms/{room_name}")
def end_room(room_name: str, user: CurrentUser):
    return archive_room(room_name, user)


@app.get("/api/archives")
def list_archives(user: CurrentUser):
    with get_db() as conn:
        rows = conn.execute(
            ROOM_LIST_SQL
            + " WHERE r.archived_at IS NOT NULL AND (r.created_by = ? OR u.owner_id = ? OR ("
            + "EXISTS (SELECT 1 FROM room_members ma WHERE ma.room_id = r.id AND ma.user_id = ? AND ma.membership_status != 'removed')"
            + " AND NOT EXISTS (SELECT 1 FROM room_bans b WHERE b.room_id = r.id AND b.user_id = ?"
            + " AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now')))))"
            + " ORDER BY r.archived_at DESC",
            (ONLINE_WINDOW, user["id"], user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
    return {"rooms": [_room_list_dict(row, user["id"]) for row in rows]}


@app.get("/api/archives/{room_id}")
def archive_detail(room_id: int, user: CurrentUser):
    with get_db() as conn:
        room, member = _require_archive_access(conn, room_id, user)
        data = _room_dict(room, user["id"], [])
        data["readOnly"] = True
        data["memberCount"] = conn.execute(
            "SELECT COUNT(*) AS c FROM room_members WHERE room_id = ? AND membership_status = 'active'", (room["id"],)
        ).fetchone()["c"]
        if member:
            data["myPermissions"] = {
                "canSpeak": False,
                "canUpload": False,
                "canViewHistory": bool(member["can_view_history"]),
                "canEditFiles": False,
            }
        # 归档只读：canEdit 恒 False；文件列表与内容经归档接口只读访问
        data["files"] = {
            "revision": room["files_revision"],
            "locked": bool(room["files_locked"]),
            "canEdit": False,
            "count": conn.execute(
                "SELECT COUNT(*) AS c FROM room_files WHERE room_id = ?", (room["id"],)
            ).fetchone()["c"],
        }
    return data


@app.get("/api/archives/{room_id}/messages")
def archive_messages(
    room_id: int,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
    after_id: Annotated[int | None, Query(alias="afterId", ge=0)] = None,
):
    with get_db() as conn:
        room, member = _require_archive_access(conn, room_id, user)
        rows = _fetch_messages(
            conn, room, member, user["id"], limit, after_id, skip_history=_can_archive(user, room)
        )
        items = _message_dicts(conn, rows, room["name"], room=room, user_id=user["id"], archive_id=room["id"])
    return {
        "roomId": room["id"],
        "roomName": room["name"],
        "messages": items,
    }


@app.get("/api/archives/{room_id}/attachments/{message_id}")
def download_archived_attachment(room_id: int, message_id: int, user: CurrentUser):
    with get_db() as conn:
        room, member = _require_archive_access(conn, room_id, user)
        row = conn.execute(
            """
            SELECT m.id, m.attachment_name, m.attachment_path, m.msg_type, m.user_id,
                   m.whisper_to, m.whisper_to_ids
            FROM messages m
            WHERE m.id = ? AND m.room_id = ? AND m.msg_type IN ('attachment', 'image', 'voice')
            """,
            (message_id, room_id),
        ).fetchone()
        _require_file_visible(row, room, user["id"], member=member)
        if not row["attachment_path"]:
            raise HTTPException(status_code=404, detail="附件不存在")
        path = UPLOADS_DIR / row["attachment_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="附件文件缺失")
        media = _voice_media_type(row["attachment_name"]) if row["msg_type"] == "voice" else None
    return _file_response(path, row["attachment_name"], inline=row["msg_type"] in ("image", "voice"), media_type=media)


# ---------- 成员与权限 ----------

def _member_dict(row, online_cutoff: str = ONLINE_WINDOW) -> dict:
    return {
        "userId": row["user_id"],
        "username": row["username"],
        "kind": row["kind"],
        "joinedAt": row["joined_at"],
        "membershipStatus": _row_get(row, "membership_status", "active"),
        "inRoom": bool(row["online"]),
        "canSpeak": bool(row["can_speak"]),
        "canUpload": bool(row["can_upload"]),
        "canViewHistory": bool(row["can_view_history"]),
        "canEditFiles": bool(row["can_edit_files"]),
        "online": bool(row["online"]),
        "avatarUrl": _avatar_url(row["username"], _row_get(row, "avatarV")),
        "roomAvatarFileId": _row_get(row, "room_avatar_file_id"),
        "roomAvatarFileName": _row_get(row, "room_avatar_file_name"),
        # 房间设置里的 Agent 行凭这两项打开「设置」（房间 Agent / 账号级、是否已登记公钥）。
        "scope": (
            None if row["kind"] != "agent"
            else ("room" if _row_get(row, "ephemeral_room_id") is not None else "account")
        ),
        "keyRegistered": bool(_row_get(row, "key_registered", 0)),
        # v2.23 封禁状态（仅 /members 查询带出；缺列时按未封禁处理）
        "banned": bool(_row_get(row, "banned", 0)),
        "banExpiresAt": _row_get(row, "ban_expires"),
    }


@app.get("/api/rooms/{room_name}/members")
def list_members(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        rows = conn.execute(
            """
            SELECT m.*, u.username, u.kind, u.avatar_updated_at AS avatarV,
                   u.ephemeral_room_id, (u.public_key IS NOT NULL) AS key_registered,
                   rma.file_id AS room_avatar_file_id, raf.name AS room_avatar_file_name,
                   CASE WHEN m.last_seen_at > datetime('now', ?)
                        AND (b.id IS NULL OR (b.expires_at IS NOT NULL AND b.expires_at <= strftime('%Y-%m-%d %H:%M:%f', 'now')))
                       THEN 1 ELSE 0 END AS online,
                   CASE WHEN b.id IS NOT NULL AND (b.expires_at IS NULL
                        OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
                       THEN 1 ELSE 0 END AS banned,
                   b.expires_at AS ban_expires
            FROM room_members m
            JOIN users u ON u.id = m.user_id
            LEFT JOIN room_member_avatars rma
                   ON rma.room_id = m.room_id AND rma.user_id = m.user_id
            LEFT JOIN room_files raf ON raf.id = rma.file_id
            LEFT JOIN room_bans b ON b.room_id = m.room_id AND b.user_id = m.user_id
            WHERE m.room_id = ? AND m.membership_status = 'active'
            ORDER BY m.joined_at ASC
            """,
            (ONLINE_WINDOW, room["id"]),
        ).fetchall()
        members = []
        for row in rows:
            item = _member_dict(row)
            item["isOwner"] = row["user_id"] == room["created_by"]
            item["isRoomAgent"] = row["user_id"] == room["room_agent_id"]
            item["isAgentMaster"] = (
                _row_get(room, "creatorKind") == "agent"
                and _row_get(room, "creatorOwnerId") == row["user_id"]
            )
            members.append(item)
    return {"roomName": room["name"], "members": members}


@app.post("/api/rooms/{room_name}/leave")
def leave_room(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        conn.execute(
            """
            UPDATE room_members
            SET membership_status = 'left', left_at = datetime('now'), last_seen_at = datetime('now')
            WHERE room_id = ? AND user_id = ? AND membership_status = 'active'
            """,
            (room["id"], user["id"]),
        )
        now = _db_now(conn)
        # 临时 Agent 显式退出房间 = 释放这把 Token 的会话绑定，允许另一个
        # Agent 立即用同一把 Token 登录接管。
        if user.get("tempTokenId"):
            conn.execute(
                "UPDATE room_agent_tokens SET session_id = NULL, session_seen_at = NULL"
                " WHERE id = ? AND session_id = ?",
                (user["tempTokenId"], user.get("tempSessionId")),
            )
        conn.execute("DELETE FROM room_presence WHERE room_id = ? AND user_id = ?", (room["id"], user["id"]))
        conn.execute(
            "INSERT INTO room_presence_log (room_id, user_id, kind, created_at) VALUES (?, ?, 'leave', ?)",
            (room["id"], user["id"], now),
        )
        room_id = room["id"]
    notify_room(room_id)
    return {"left": True, "roomId": room_id}


def _evict_owned_agents_from_room(conn, room, owner_user_id: int, actor_id: int, now: str) -> None:
    """当人类成员被移出或封禁时，级联移出其名下已在该房间内的非治理者 Agent。"""
    agent_rows = conn.execute(
        """
        SELECT m.user_id FROM room_members m
        JOIN users u ON u.id = m.user_id
        WHERE m.room_id = ? AND m.membership_status = 'active'
          AND u.kind = 'agent' AND u.owner_id = ?
        """,
        (room["id"], owner_user_id),
    ).fetchall()
    for ar in agent_rows:
        aid = ar["user_id"]
        if _is_room_governor(room, aid):
            continue
        conn.execute(
            """
            UPDATE room_members
            SET membership_status = 'removed', removed_at = datetime('now'), removed_by = ?,
                last_seen_at = datetime('now')
            WHERE room_id = ? AND user_id = ?
            """,
            (actor_id, room["id"], aid),
        )
        conn.execute("DELETE FROM room_presence WHERE room_id = ? AND user_id = ?", (room["id"], aid))
        conn.execute(
            "INSERT INTO room_presence_log (room_id, user_id, kind, created_at) VALUES (?, ?, 'leave', ?)",
            (room["id"], aid, now),
        )


@app.delete("/api/rooms/{room_name}/members/{username}")
def remove_room_member(room_name: str, username: str, user: CurrentUser):
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        target = _get_user(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        member = _member(conn, room["id"], target["id"])
        if not member:
            raise HTTPException(status_code=404, detail="该用户不是活动房间成员")
        if _is_room_governor(room, target["id"]):
            raise HTTPException(status_code=403, detail="不能移除房间治理者")
        conn.execute(
            """
            UPDATE room_members
            SET membership_status = 'removed', removed_at = datetime('now'), removed_by = ?,
                last_seen_at = datetime('now')
            WHERE room_id = ? AND user_id = ?
            """,
            (user["id"], room["id"], target["id"]),
        )
        now = _db_now(conn)
        conn.execute("DELETE FROM room_presence WHERE room_id = ? AND user_id = ?", (room["id"], target["id"]))
        conn.execute(
            "INSERT INTO room_presence_log (room_id, user_id, kind, created_at) VALUES (?, ?, 'leave', ?)",
            (room["id"], target["id"], now),
        )
        if target["kind"] == "human":
            _evict_owned_agents_from_room(conn, room, target["id"], user["id"], now)
        room_id = room["id"]
    notify_room(room_id)
    return {"removed": True, "username": target["username"], "roomId": room_id}


@app.put("/api/rooms/{room_name}/permissions/{username}")
def set_permissions(room_name: str, username: str, body: PermissionUpdate, user: CurrentUser):
    if (
        body.canSpeak is None
        and body.canUpload is None
        and body.canViewHistory is None
        and body.canEditFiles is None
    ):
        raise HTTPException(status_code=400, detail="没有需要修改的权限")
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        target = _get_user(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if _is_room_governor(room, target["id"]):
            raise HTTPException(status_code=403, detail="房主、房间管理 Agent 与建房的 Agent 主人不可被限制")
        member = _member(conn, room["id"], target["id"])
        if not member:
            raise HTTPException(status_code=404, detail="该用户尚未加入房间")
        conn.execute(
            """
            UPDATE room_members
            SET can_speak = ?, can_upload = ?, can_view_history = ?, can_edit_files = ?
            WHERE room_id = ? AND user_id = ?
            """,
            (
                int(member["can_speak"] if body.canSpeak is None else body.canSpeak),
                int(member["can_upload"] if body.canUpload is None else body.canUpload),
                int(member["can_view_history"] if body.canViewHistory is None else body.canViewHistory),
                int(member["can_edit_files"] if body.canEditFiles is None else body.canEditFiles),
                room["id"],
                target["id"],
            ),
        )
        member = _member(conn, room["id"], target["id"])
    return {
        "roomName": room["name"],
        "username": target["username"],
        "canSpeak": bool(member["can_speak"]),
        "canUpload": bool(member["can_upload"]),
        "canViewHistory": bool(member["can_view_history"]),
        "canEditFiles": bool(member["can_edit_files"]),
    }


# ---------- 房间封禁（v2.23）：管理员把用户 ban 出房间 ----------

@app.get("/api/rooms/{room_name}/a2a-tunnels")
async def room_a2a_tunnels(room_name: str, user: CurrentUser):
    """当前 A2A 端口映射实况（v2.40.5）：在线中继 socket + 每条隧道的端口/流量/空闲。

    仅本房间成员可读；房间未开 A2A 时返回 enabled=false（不暴露任何 peer 信息）。
    """
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        enabled = bool(room["a2a_enabled"]) if "a2a_enabled" in room.keys() else False
        room_id = int(room["id"])
    if not enabled:
        return {"roomName": room["name"], "enabled": False, "sockets": [], "tunnels": [],
                "ttlSec": 600, "maxTunnelsPerPair": 16}
    snapshot = getattr(app.state, "a2a_relay_snapshot", None)
    data = await snapshot(room_id) if snapshot is not None else {"sockets": [], "tunnels": []}
    return {"roomName": room["name"], "enabled": True, "roomId": room_id, **data, "serverNow": int(time.time())}


@app.get("/api/rooms/{room_name}/bans")
def list_bans(room_name: str, user: CurrentUser):
    """封禁名单（含已过期的记录行，标 active=false），仅房主/roomAgent 可见。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        now = _db_now(conn)
        rows = conn.execute(
            """
            SELECT b.expires_at, b.created_at, u.username, u.kind,
                   ban_by.username AS banned_by_name
            FROM room_bans b
            JOIN users u ON u.id = b.user_id
            JOIN users ban_by ON ban_by.id = b.banned_by
            WHERE b.room_id = ?
            ORDER BY b.created_at DESC
            """,
            (room["id"],),
        ).fetchall()
    return {
        "roomName": room["name"],
        "bans": [
            {
                "username": row["username"],
                "kind": row["kind"],
                "bannedBy": row["banned_by_name"],
                "bannedAt": row["created_at"],
                "expiresAt": row["expires_at"],
                "active": row["expires_at"] is None or row["expires_at"] > now,
            }
            for row in rows
        ],
    }


@app.post("/api/rooms/{room_name}/bans")
def ban_member(room_name: str, body: BanCreate, user: CurrentUser):
    """封禁用户：封禁期间无法加入房间、无法读取任何房间数据（消息/文件/在线
    列表等全部 403），被封禁时在线的长轮询立即被唤醒踢出。重复封禁覆盖时长。
    目标不必是成员（可预先 ban 掉捣乱者），但房主与 roomAgent 不可被封禁。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        target = _get_user(conn, body.username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if _is_room_governor(room, target["id"]):
            raise HTTPException(status_code=403, detail="房主、房间管理 Agent 与建房的 Agent 主人不可被封禁")
        modifier = BAN_DURATION_MODIFIERS[body.duration]
        expires = (
            None
            if modifier is None
            else conn.execute(
                "SELECT strftime('%Y-%m-%d %H:%M:%f', 'now', ?) AS t", (modifier,)
            ).fetchone()["t"]
        )
        conn.execute(
            """
            INSERT INTO room_bans (room_id, user_id, banned_by, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (room_id, user_id) DO UPDATE SET
                banned_by = excluded.banned_by,
                created_at = strftime('%Y-%m-%d %H:%M:%f', 'now'),
                expires_at = excluded.expires_at
            """,
            (room["id"], target["id"], user["id"], expires),
        )
        now = _db_now(conn)
        conn.execute("DELETE FROM room_presence WHERE room_id = ? AND user_id = ?", (room["id"], target["id"]))
        conn.execute(
            "INSERT INTO room_presence_log (room_id, user_id, kind, created_at) VALUES (?, ?, 'leave', ?)",
            (room["id"], target["id"], now),
        )
        if target["kind"] == "human":
            _evict_owned_agents_from_room(conn, room, target["id"], user["id"], now)
        room_id = room["id"]
    notify_room(room_id)
    return {
        "roomName": room["name"],
        "username": target["username"],
        "duration": body.duration,
        "expiresAt": expires,
    }


@app.delete("/api/rooms/{room_name}/bans/{username}")
def unban_member(room_name: str, username: str, user: CurrentUser):
    """解除封禁（删除封禁行，含已过期的记录行）。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        target = _get_user(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        cur = conn.execute(
            "DELETE FROM room_bans WHERE room_id = ? AND user_id = ?",
            (room["id"], target["id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="该用户未被封禁")
    return {"roomName": room["name"], "username": target["username"], "unbanned": True}


# ---------- 私聊权限（白名单 / 黑名单，仅房主管理） ----------

WHISPER_RULE_SELECT = """
            SELECT id, room_id, list_type, priority, sender, receiver, created_at AS createdAt
            FROM whisper_rules
"""


def _whisper_rule_dict(row) -> dict:
    return {
        "id": row["id"],
        "listType": row["list_type"],
        "priority": row["priority"],
        "sender": row["sender"],
        "receiver": row["receiver"],
        "createdAt": row["createdAt"],
    }


def _require_room_owner_conn(conn, room_name: str, user: dict):
    room = _require_active_room(conn, room_name, user_id=user["id"])
    _require_owner(room, user["id"])
    return room


@app.get("/api/rooms/{room_name}/whisper-rules")
def list_whisper_rules(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room = _require_room_owner_conn(conn, room_name, user)
        rows = conn.execute(
            WHISPER_RULE_SELECT + " WHERE room_id = ? ORDER BY priority DESC, id ASC",
            (room["id"],),
        ).fetchall()
    return {"roomName": room["name"], "rules": [_whisper_rule_dict(row) for row in rows]}


@app.post("/api/rooms/{room_name}/whisper-rules")
def add_whisper_rule(room_name: str, body: WhisperRuleCreate, user: CurrentUser):
    def _canonical(name: str) -> str:
        if name == "*":
            return "*"
        u = _get_user(conn, name)
        if not u:
            raise HTTPException(status_code=404, detail=f"用户 {name} 不存在")
        return u["username"]

    with get_db() as conn:
        room = _require_room_owner_conn(conn, room_name, user)
        try:
            cur = conn.execute(
                """
                INSERT INTO whisper_rules (room_id, list_type, priority, sender, receiver)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    room["id"],
                    body.listType,
                    body.priority,
                    _canonical(body.sender),
                    _canonical(body.receiver),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="相同的规则已存在") from exc
        row = conn.execute(WHISPER_RULE_SELECT + " WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _whisper_rule_dict(row)


@app.delete("/api/rooms/{room_name}/whisper-rules/{rule_id}")
def delete_whisper_rule(room_name: str, rule_id: int, user: CurrentUser):
    with get_db() as conn:
        room = _require_room_owner_conn(conn, room_name, user)
        cur = conn.execute(
            "DELETE FROM whisper_rules WHERE id = ? AND room_id = ?",
            (rule_id, room["id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="规则不存在")
    return {"deleted": True, "id": rule_id}


# ---------- 房间群组（v2.8） ----------

@app.get("/api/rooms/{room_name}/groups")
def list_groups(room_name: str, user: CurrentUser):
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        return {"roomName": room["name"], "groups": _group_dicts(conn, room, user["id"])}


@app.post("/api/rooms/{room_name}/groups")
def create_group(room_name: str, body: GroupCreate, user: CurrentUser):
    """创建命名群组（仅房主/roomAgent）。成员名单即白名单，发 `#群名` 展开到全组。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        if _get_group(conn, room["id"], body.name):
            raise HTTPException(status_code=409, detail="同名群组已存在")
        ids = _validate_group_members(conn, room["id"], body.members)
        conn.execute(
            "INSERT INTO room_groups (room_id, name, created_by) VALUES (?, ?, ?)",
            (room["id"], body.name, user["id"]),
        )
        gid = conn.execute("SELECT last_insert_rowid() AS gid").fetchone()["gid"]
        conn.executemany(
            "INSERT INTO room_group_members (group_id, user_id) VALUES (?, ?)",
            [(gid, i) for i in ids],
        )
        members = [m["username"] for m in _group_members(conn, gid)]
        name = body.name
    return {"name": name, "members": members}


@app.patch("/api/rooms/{room_name}/groups/{group_name}")
def update_group(room_name: str, group_name: str, body: GroupUpdate, user: CurrentUser):
    """整体替换群组成员名单（仅房主/roomAgent）。"""
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        group = _get_group(conn, room["id"], group_name)
        if not group:
            raise HTTPException(status_code=404, detail="群组不存在")
        ids = _validate_group_members(conn, room["id"], body.members)
        conn.execute("DELETE FROM room_group_members WHERE group_id = ?", (group["id"],))
        conn.executemany(
            "INSERT INTO room_group_members (group_id, user_id) VALUES (?, ?)",
            [(group["id"], i) for i in ids],
        )
        members = [m["username"] for m in _group_members(conn, group["id"])]
        name = group["name"]
    return {"name": name, "members": members}


@app.delete("/api/rooms/{room_name}/groups/{group_name}")
def delete_group(room_name: str, group_name: str, user: CurrentUser):
    with get_db() as conn:
        room = _require_active_room(conn, room_name, user_id=user["id"])
        _require_owner(room, user["id"])
        cur = conn.execute(
            "DELETE FROM room_groups WHERE room_id = ? AND name = ?",
            (room["id"], group_name),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="群组不存在")
    return {"deleted": True, "name": group_name}


# ---------- 房间模板 ----------

MAX_SCRIPT_BYTES = 5 * 1024 * 1024


def _get_template(conn, name: str):
    return conn.execute(
        "SELECT * FROM room_templates WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()


def _template_dict(row) -> dict:
    return {
        "name": row["name"],
        "title": row["title"],
        "description": row["description"],
        "rules": _fill_base_url(row["rules"]),
        "params": _json_loads(row["params"]),
        "scriptName": row["script_name"],
        "scriptSize": len(row["script_data"]) if row["script_data"] else 0,
        "createdBy": row["created_by"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _json_loads(raw: str | None) -> dict:
    import json
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _decode_script(script_name: str | None, script_base64: str | None) -> bytes | None:
    """校验并解码脚本附件；两者必须成对出现，解码后 ≤5MB。"""
    if script_base64 is None:
        if script_name is not None:
            raise HTTPException(status_code=400, detail="提供 scriptName 时必须同时提供 scriptBase64")
        return None
    if not script_name:
        raise HTTPException(status_code=400, detail="提供 scriptBase64 时必须同时提供 scriptName")
    try:
        data = base64.b64decode(script_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="scriptBase64 不是合法的 base64") from exc
    if not data:
        raise HTTPException(status_code=400, detail="脚本附件不能为空")
    if len(data) > MAX_SCRIPT_BYTES:
        raise HTTPException(status_code=400, detail=f"脚本附件不能超过 {MAX_SCRIPT_BYTES // (1024 * 1024)}MB")
    return data


def _attach_template_fields(conn, room, data: dict) -> dict:
    """房间详情补充模板脚本信息，供 Room Agent 下载脚本（模板已删则只留来源名）。"""
    name = _row_get(room, "template")
    if not name:
        return data
    tpl = _get_template(conn, name)
    data["templateTitle"] = tpl["title"] if tpl else None
    data["templateScript"] = tpl["script_name"] if tpl else None
    return data


@app.get("/api/room-templates")
def list_room_templates(user: CurrentUser):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM room_templates ORDER BY (created_by IS NULL) DESC, id ASC"
        ).fetchall()
    return {"templates": [_template_dict(r) for r in rows]}


@app.post("/api/room-templates")
def create_room_template(body: TemplateCreate, user: CurrentUser):
    script_data = _decode_script(body.scriptName, body.scriptBase64)
    import json
    params_json = json.dumps(body.params, ensure_ascii=False)
    with get_db() as conn:
        try:
            conn.execute(
                """
                INSERT INTO room_templates (name, title, description, rules, params, script_name, script_data, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    body.name, body.title, body.description, body.rules,
                    params_json, body.scriptName, script_data, user["id"],
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="模板名已存在") from exc
        row = _get_template(conn, body.name)
    return _template_dict(row)


@app.get("/api/room-templates/{name}")
def get_room_template(name: str, user: CurrentUser):
    with get_db() as conn:
        row = _get_template(conn, name)
    if not row:
        raise HTTPException(status_code=404, detail="模板不存在")
    return _template_dict(row)


@app.patch("/api/room-templates/{name}")
def update_room_template(name: str, body: TemplateUpdate, user: CurrentUser):
    with get_db() as conn:
        row = _get_template(conn, name)
        if not row:
            raise HTTPException(status_code=404, detail="模板不存在")
        if row["created_by"] is None:
            raise HTTPException(status_code=403, detail="系统内置模板不可修改")
        if row["created_by"] != user["id"]:
            raise HTTPException(status_code=403, detail="只有模板发布者可以修改")
        title = row["title"] if body.title is None else body.title
        description = row["description"] if body.description is None else body.description
        rules = row["rules"] if body.rules is None else body.rules
        import json
        params_json = row["params"] if body.params is None else json.dumps(body.params, ensure_ascii=False)
        script_data = row["script_data"]
        script_name = row["script_name"]
        if body.scriptBase64 is not None:
            script_data = _decode_script(body.scriptName, body.scriptBase64)
            script_name = body.scriptName
        elif body.scriptName is not None:
            script_name = body.scriptName  # 只改附件名，内容保留
        conn.execute(
            """
            UPDATE room_templates
            SET title = ?, description = ?, rules = ?, params = ?, script_name = ?, script_data = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (title, description, rules, params_json, script_name, script_data, row["id"]),
        )
        row = _get_template(conn, name)
    return _template_dict(row)


@app.delete("/api/room-templates/{name}")
def delete_room_template(name: str, user: CurrentUser):
    with get_db() as conn:
        row = _get_template(conn, name)
        if not row:
            raise HTTPException(status_code=404, detail="模板不存在")
        if row["created_by"] is None:
            raise HTTPException(status_code=403, detail="系统内置模板不可删除")
        if row["created_by"] != user["id"]:
            raise HTTPException(status_code=403, detail="只有模板发布者可以删除")
        conn.execute("DELETE FROM room_templates WHERE id = ?", (row["id"],))
    return {"deleted": True, "name": name}


def _template_script_response(row) -> Response:
    script_name = row["script_name"] or "script.bin"
    return Response(
        row["script_data"],
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"{quote(script_name)}\"; filename*=UTF-8''{quote(script_name)}",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/room-templates/{name}/script")
def download_room_template_script(name: str, user: CurrentUser):
    with get_db() as conn:
        row = _get_template(conn, name)
    if not row or not row["script_data"]:
        raise HTTPException(status_code=404, detail="该模板没有脚本附件")
    return _template_script_response(row)


@app.get("/scripts/templates/{name}")
def download_template_script_static(name: str):
    """模板脚本免登录静态下载；房间 rules 里写的下载地址就是它。"""
    with get_db() as conn:
        row = _get_template(conn, name)
    if not row or not row["script_data"]:
        raise HTTPException(status_code=404, detail="该模板没有脚本附件")
    return _template_script_response(row)


# ---------- 消息与附件 ----------

MESSAGE_SELECT = """
            SELECT m.id, m.content, m.msg_type, m.attachment_name, m.created_at AS createdAt,
                   COALESCE(m.streaming, 0) AS streaming,
                   COALESCE(m.updated_at, m.created_at) AS updatedAt,
                   m.user_id, m.whisper_to, m.whisper_to_ids, m.mention_to, m.reply_to,
                   COALESCE(m.recalled, 0) AS recalled, m.duration_ms,
                   u.username, u.avatar_updated_at AS avatarV,
                   mu.username AS mentionUsername, mu.avatar_updated_at AS mentionAvatarV,
                   rp.user_id AS replyUserId, rp.content AS replyContent,
                   rp.msg_type AS replyType, rp.attachment_name AS replyAttachment,
                   COALESCE(rp.recalled, 0) AS replyRecalled,
                   rp.whisper_to AS replyWhisperTo, rp.whisper_to_ids AS replyWhisperIds,
                   ru.username AS replyUsername
            FROM messages m JOIN users u ON u.id = m.user_id
            LEFT JOIN users mu ON mu.id = m.mention_to
            LEFT JOIN messages rp ON rp.id = m.reply_to
            LEFT JOIN users ru ON ru.id = rp.user_id
"""


def _db_now(conn) -> str:
    return conn.execute("SELECT strftime('%Y-%m-%d %H:%M:%f', 'now') AS t").fetchone()["t"]


def _load_message(conn, message_id: int):
    return conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone()


def _parse_stream_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    ids: list[int] = []
    for part in raw.split(",")[:MAX_STREAM_IDS]:
        part = part.strip()
        if part.isdigit():
            n = int(part)
            if n > 0:
                ids.append(n)
    return ids


def _finalize_stale_streams(conn, room_id: int) -> None:
    conn.execute(
        """
        UPDATE messages
        SET streaming = 0, updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
        WHERE room_id = ? AND streaming = 1
          AND updated_at < strftime('%Y-%m-%d %H:%M:%f', 'now', '-2 minutes')
        """,
        (room_id,),
    )


def _whisper_visible(row, room, user_id: int) -> bool:
    """私聊可见性判据：发送者、全部接收者、房主与 roomAgent 可见，其余不可见。

    公开发言（无接收者）对全房可见。消息渲染（_visible_rows）与「我参与的
    更新时间」（_newest_visible_at）共用这一处，避免两处判据各自漂移。
    """
    recipients = _whisper_ids(row)
    return (
        not recipients
        or user_id in (row["user_id"], *recipients)
        or _is_room_governor(room, user_id)
    )


def _visible_rows(rows, room, user_id: int) -> list[dict]:
    """私聊可见性：只有发送者、全部接收者、房主与 roomAgent 能看到内容。

    其余请求者拿到的行被抹成“空行”——保留 id 让增量游标（afterId）不乱，
    但不泄露发送者、内容与引用目标；UI 端忽略空行不渲染。

    抹掉的行会打上内标 `_blanked`：抹掉后 `_whisper_ids` 已空、光看内容判不出
    可见性，`_newest_visible_at` 靠这个标记把它排除在「我看到的新消息」之外。
    `_blanked` 只在内部流转，`_message_dict` 逐字段组装响应，不会外泄。
    """
    result = []
    for row in rows:
        item = dict(row)
        if not _whisper_visible(item, room, user_id):
            item["_blanked"] = True
            item["content"] = ""
            item["username"] = ""
            item["avatarV"] = None
            item["msg_type"] = "text"
            item["streaming"] = 0
            item["attachment_name"] = None
            item["attachment_path"] = None
            item["whisper_to"] = None
            item["whisper_to_ids"] = None
            item["mention_to"] = None
            item["reply_to"] = None
        result.append(item)
    return result


def _newest_visible_at(room, user_id: int, rows) -> str | None:
    """rows 里此刻我能看到的最新一条消息的 created_at（可见性同 _whisper_visible）。

    没有可见消息时返回 None——别人的私聊对我不可见，不构成「我看到的新消息」。
    """
    best = None
    for row in rows:
        if _row_get(row, "_blanked") or not _whisper_visible(row, room, user_id):
            continue
        if best is None or row["id"] > best["id"]:
            best = row
    if best is None:
        return None
    return _row_get(best, "createdAt") or _row_get(best, "created_at")


def _bump_my_update(conn, room, user_id: int, created_at: str | None) -> None:
    """把「我参与的更新时间」推进到我此刻能看到的最新消息时间（只增不减）。

    没进过房、或进去时没人说话，值就不动，房间在列表里自然往下掉。老库的
    存量成员没有该值（NULL），排序时回落到房间创建时间，不会突然乱序。
    """
    if not created_at:
        return
    conn.execute(
        """
        UPDATE room_members SET my_update_at = MAX(COALESCE(my_update_at, ''), ?)
        WHERE room_id = ? AND user_id = ?
        """,
        (created_at, room["id"], user_id),
    )


def _require_file_visible(row, room, user_id: int, member=None) -> None:
    """附件/语音下载前的私聊与历史可见性校验；消息不存在 → 404。"""
    if row is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    is_gov = _is_room_governor(room, user_id)
    if (
        member is not None
        and not is_gov
        and not member["can_view_history"]
        and _row_get(row, "id") is not None
        and int(row["id"]) <= int(member["first_visible_msg_id"] or 0)
    ):
        raise HTTPException(status_code=403, detail="无权查看加入前的历史附件")
    recipients = _whisper_ids(row)
    if recipients and user_id not in (row["user_id"], *recipients) and not is_gov:
        raise HTTPException(status_code=403, detail="该附件属于私聊消息，对你不可见")


def _fetch_messages(
    conn,
    room,
    member,
    user_id: int,
    limit: int,
    after_id: int | None,
    *,
    before_id: int | None = None,
    skip_history: bool = False,
    stream_ids: list[int] | None = None,
    since_updated: str | None = None,
) -> list[dict]:
    _finalize_stale_streams(conn, room["id"])
    history_filter = ""
    history_params: list = []
    if (
        not skip_history
        and not _is_room_governor(room, user_id)
        and member
        and not member["can_view_history"]
    ):
        history_filter = "AND m.id > ?"
        history_params.append(member["first_visible_msg_id"])
    if after_id is None:
        if before_id is not None:
            rows = conn.execute(
                f"""
                {MESSAGE_SELECT}
                WHERE m.room_id = ? {history_filter} AND m.id < ?
                ORDER BY m.id DESC LIMIT ?
                """,
                (room["id"], *history_params, before_id, limit),
            ).fetchall()
            return _visible_rows(reversed(rows), room, user_id)
        rows = conn.execute(
            f"""
            {MESSAGE_SELECT}
            WHERE m.room_id = ? {history_filter}
            ORDER BY m.id DESC LIMIT ?
            """,
            (room["id"], *history_params, limit),
        ).fetchall()
        return _visible_rows(reversed(rows), room, user_id)

    stream_ids = stream_ids or []
    extra_sql = ""
    extra_params: list = []
    if stream_ids:
        placeholders = ",".join("?" * len(stream_ids))
        extra_sql = f" OR m.id IN ({placeholders})"
        extra_params.extend(stream_ids)
        if since_updated:
            extra_sql = f" OR (m.id IN ({placeholders}) AND m.updated_at > ?)"
            extra_params.append(since_updated)
    if since_updated:
        # 语音文字随时可能被补写/改写（作者本人或作者名下 Agent），时间不定，
        # 不靠客户端的 streamIds 观察窗：凡语音消息在 since 之后被更新过就推回去。
        extra_sql += " OR (m.msg_type = 'voice' AND m.updated_at > ?)"
        extra_params.append(since_updated)

    rows = conn.execute(
        f"""
        {MESSAGE_SELECT}
        WHERE m.room_id = ? AND (m.id > ?{extra_sql}) {history_filter}
        ORDER BY m.id ASC LIMIT ?
        """,
        (room["id"], after_id, *extra_params, *history_params, limit),
    ).fetchall()
    return _visible_rows(rows, room, user_id)


@app.get("/api/rooms/{room_name}/messages")
async def recent_messages(
    room_name: str,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    after_id: Annotated[int | None, Query(alias="afterId", ge=0)] = None,
    before_id: Annotated[int | None, Query(alias="beforeId", ge=0)] = None,
    wait: Annotated[int, Query(ge=0, le=MAX_LONG_POLL_SECONDS)] = 0,
    stream_ids: Annotated[str | None, Query(alias="streamIds")] = None,
    since_updated_at: Annotated[str | None, Query(alias="sinceUpdatedAt", max_length=40)] = None,
):
    """读消息。`afterId` 增量；`beforeId` 向前翻页（仅当不带 afterId 时生效，供 3D 渲染端回填历史）；`wait` 长轮询；`streamIds`+`sinceUpdatedAt` 用来拉取仍在流式更新的旧消息。"""
    wanted_ids = _parse_stream_ids(stream_ids)
    since = (since_updated_at or "").strip() or None
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        room_id = room["id"]
        # 先订阅事件再读取快照，防止快照至 await 间隙到达的消息唤醒丢失
        ev = _room_event(room_id) if (wait and after_id is not None) else None
        rows = _fetch_messages(
            conn, room, member, user["id"], limit, after_id,
            before_id=before_id,
            stream_ids=wanted_ids, since_updated=since,
        )
        _mark_room_read(conn, room["id"], user["id"])
        _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], rows))
        items = _message_dicts(conn, rows, room["name"], room=room, user_id=user["id"], member=member)
        room_label = room["name"]
    if wait and after_id is not None and not rows and ev is not None and not _is_shutting_down():
        try:
            await asyncio.wait_for(ev.wait(), timeout=wait)
        except asyncio.TimeoutError:
            return {"roomName": room_label, "messages": []}
        if _is_shutting_down():
            return {"roomName": room_label, "messages": []}
        with get_db() as conn:
            room, member = _require_membership(conn, room_name, user)
            rows = _fetch_messages(
                conn, room, member, user["id"], limit, after_id,
                stream_ids=wanted_ids, since_updated=since,
            )
            _mark_room_read(conn, room["id"], user["id"])
            _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], rows))
            items = _message_dicts(conn, rows, room["name"], room=room, user_id=user["id"], member=member)
            room_label = room["name"]
    return {"roomName": room_label, "messages": items}


@app.post("/api/rooms/{room_name}/messages")
def send_message(room_name: str, body: MessageCreate, user: CurrentUser):
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        targets = _whisper_targets(conn, room, body.content, user["id"])
        mention = _mention_target(conn, room, body.content)
        _check_whisper_targets(conn, room["id"], user["username"], targets)
        _check_action_allowed(room, member, user["id"], "speak", whisper=bool(targets))
        whisper_to, whisper_to_ids = _whisper_columns(targets)
        reply_to = _resolve_reply(conn, room, user, body.replyTo, member=member)
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO messages (room_id, user_id, content, whisper_to, whisper_to_ids, mention_to, reply_to, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (room["id"], user["id"], body.content, whisper_to, whisper_to_ids,
             mention["id"] if mention else None, reply_to, now),
        )
        row = _load_message(conn, conn.execute("SELECT last_insert_rowid() AS mid").fetchone()["mid"])
        _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], [row]))
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id)
    return item


@app.post("/api/rooms/{room_name}/messages/stream")
def start_stream(room_name: str, user: CurrentUser, body: StreamStart = StreamStart()):
    """创建一条流式文本消息（可空开头）。随后用同一条 id 追加 delta，最后 done=true。"""
    payload = body or StreamStart()
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        targets = _whisper_targets(conn, room, payload.content or "", user["id"])
        mention = _mention_target(conn, room, payload.content or "")
        _check_whisper_targets(conn, room["id"], user["username"], targets)
        _check_action_allowed(room, member, user["id"], "speak", whisper=bool(targets))
        whisper_to, whisper_to_ids = _whisper_columns(targets)
        reply_to = _resolve_reply(conn, room, user, payload.replyTo, member=member)
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO messages (room_id, user_id, content, whisper_to, whisper_to_ids, mention_to, reply_to, streaming, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (room["id"], user["id"], payload.content or "", whisper_to, whisper_to_ids,
             mention["id"] if mention else None, reply_to, now),
        )
        row = _load_message(conn, conn.execute("SELECT last_insert_rowid() AS mid").fetchone()["mid"])
        _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], [row]))
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id, stream_chunk=True)
    return item


@app.post("/api/rooms/{room_name}/messages/{message_id}/stream")
def patch_stream(room_name: str, message_id: int, body: StreamPatch, user: CurrentUser):
    """追加 `delta`、用 `content` 整段替换，或 `done=true` 结束流式。仅作者可写。"""
    if body.delta is not None and body.content is not None:
        raise HTTPException(status_code=400, detail="delta 与 content 不能同时使用")
    if body.delta is None and body.content is None and not body.done:
        raise HTTPException(status_code=400, detail="请提供 delta、content 或 done")
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _finalize_stale_streams(conn, room["id"])
        row = conn.execute(
            "SELECT id, user_id, content, msg_type, streaming, whisper_to, whisper_to_ids FROM messages WHERE id = ? AND room_id = ?",
            (message_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="消息不存在")
        if row["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="只有作者可以更新该流式消息")
        if row["msg_type"] != "text":
            raise HTTPException(status_code=400, detail="只有文本消息支持流式更新")
        if not row["streaming"]:
            raise HTTPException(status_code=409, detail="该消息已结束流式，不能再追加")
        _check_action_allowed(room, member, user["id"], "speak",
                              whisper=bool(row["whisper_to_ids"]))
        content = row["content"] or ""
        if body.content is not None:
            content = body.content
        elif body.delta is not None:
            content = content + body.delta
        if len(content) > 64000:
            raise HTTPException(status_code=400, detail="消息超过 64000 字上限")
        # 内容变化时重解析 @@ 前缀：新增前缀要重新过私聊规则并改写接收者；
        # 去掉前缀时保留原私聊属性（可见性只紧不松），防止私聊内容被公开广播
        targets = _whisper_targets(conn, room, content, user["id"])
        mention = _mention_target(conn, room, content)
        if targets:
            _check_whisper_targets(conn, room["id"], user["username"], targets)
            whisper_to, whisper_to_ids = _whisper_columns(targets)
        else:
            whisper_to, whisper_to_ids = row["whisper_to"], row["whisper_to_ids"]
        streaming = 0 if body.done else 1
        conn.execute(
            """
            UPDATE messages
            SET content = ?, whisper_to = ?, whisper_to_ids = ?, mention_to = ?, streaming = ?,
                updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
            WHERE id = ?
            """,
            (content, whisper_to, whisper_to_ids, mention["id"] if mention else None, streaming, message_id),
        )
        row = _load_message(conn, message_id)
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id, stream_chunk=not body.done)
    return item


@app.delete("/api/rooms/{room_name}/messages/{message_id}")
def recall_message(room_name: str, message_id: int, user: CurrentUser):
    """撤回自己发出的、本房间最后一条消息（之后没有任何新消息即可，不限时长）：
    墓碑化（清空内容 / 附件 / 私聊 / 引用）。

    保留 id 与 created_at，增量轮询（afterId）游标不乱；其他客户端通过
    streamIds + sinceUpdatedAt 拿到 recalled 行后删除对应气泡（前端会把
    最后一条消息的 id 常驻 streamIds，所以任意时刻的撤回都能同步到）。
    """
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        row = conn.execute(
            """
            SELECT id, user_id, attachment_path, recalled
            FROM messages WHERE id = ? AND room_id = ?
            """,
            (message_id, room["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="消息不存在")
        if row["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="只能撤回自己发送的消息")
        if not row["recalled"]:
            newer = conn.execute(
                "SELECT 1 FROM messages WHERE room_id = ? AND id > ? LIMIT 1",
                (room["id"], message_id),
            ).fetchone()
            if newer:
                raise HTTPException(status_code=403, detail="后面已有新消息，只能撤回本房间最后一条消息")
            if row["attachment_path"]:
                try:
                    (UPLOADS_DIR / row["attachment_path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            conn.execute(
                """
                UPDATE messages
                SET content = '', msg_type = 'text', attachment_name = NULL, attachment_path = NULL,
                    whisper_to = NULL, whisper_to_ids = NULL, mention_to = NULL, reply_to = NULL, duration_ms = NULL,
                    streaming = 0, recalled = 1,
                    updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now')
                WHERE id = ?
                """,
                (message_id,),
            )
        row = _load_message(conn, message_id)
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id)
    return item


_SAFE_FILENAME = re.compile(r"[^\w.\-]+")
def _sanitize_filename(name: str | None) -> str:
    base = Path(name or "").name
    base = _SAFE_FILENAME.sub("_", base).strip("._")
    return base[:128] or "file"


def _is_image_upload(filename: str, content_type: str | None, data: bytes) -> bool:
    """仅根据真实文件魔数判定是否为光栅图片，防止客户端伪造 Content-Type 将 HTML/SVG 标记为 image 内联执行。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return True
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    if data.startswith(b"BM") and len(data) >= 26:
        return True
    return False


def _audio_ext(filename: str | None, content_type: str | None, data: bytes) -> str | None:
    """识别音频类型，返回规范化扩展名；不是音频返回 None。

    依次看 content-type、文件扩展名、魔数（webm/ogg/wav/mp3/mp4）。
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    by_type = {
        "audio/webm": ".webm", "video/webm": ".webm",
        "audio/ogg": ".ogg", "application/ogg": ".ogg",
        "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
        "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "video/mp4": ".mp4",
        "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav",
        "audio/aac": ".aac",
    }
    if ctype in by_type:
        return by_type[ctype]
    ext = Path(filename or "").suffix.lower()
    if ext in AUDIO_MIME_BY_EXT:
        return ext
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return ".wav"
    if data.startswith(b"ID3") or (len(data) > 2 and (data[0], data[1] & 0xE0) == (0xFF, 0xE0)):
        return ".mp3"
    if len(data) > 12 and data[4:8] == b"ftyp":
        return ".m4a"
    return None


def _voice_media_type(filename: str) -> str:
    return AUDIO_MIME_BY_EXT.get(Path(filename).suffix.lower(), "audio/webm")


_UNSAFE_INLINE_MIMES = {
    "text/html",
    "application/xhtml+xml",
    "image/svg+xml",
    "text/xml",
    "application/xml",
    "text/javascript",
    "application/javascript",
}
_UNSAFE_INLINE_EXTS = {".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".js", ".mjs"}


def _file_response(path: Path, filename: str, inline: bool, media_type: str | None = None) -> FileResponse:
    media = (media_type or mimetypes.guess_type(filename)[0] or "").split(";")[0].strip().lower()
    ext = Path(filename or "").suffix.lower()
    safe_inline = inline and (media not in _UNSAFE_INLINE_MIMES) and (ext not in _UNSAFE_INLINE_EXTS)
    resp = FileResponse(
        path,
        filename=filename,
        media_type=media or ("application/octet-stream" if not safe_inline else "image/jpeg"),
        content_disposition_type="inline" if safe_inline else "attachment",
    )
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.post("/api/rooms/{room_name}/attachments")
async def upload_attachment(room_name: str, user: CurrentUser, file: UploadFile = File(...)):
    data = await _read_upload_limited(file, MAX_ATTACHMENT_BYTES, "附件超过 20MB 上限")
    safe_name = _sanitize_filename(file.filename)
    msg_type = "image" if _is_image_upload(safe_name, file.content_type, data) else "attachment"
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_action_allowed(room, member, user["id"], "upload")
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO messages (room_id, user_id, content, msg_type, attachment_name, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (room["id"], user["id"], safe_name, msg_type, safe_name, now),
        )
        message_id = conn.execute("SELECT last_insert_rowid() AS mid").fetchone()["mid"]
        rel_path = f"{room['id']}/{message_id}-{safe_name}"
        dest = UPLOADS_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        conn.execute("UPDATE messages SET attachment_path = ? WHERE id = ?", (rel_path, message_id))
        row = _load_message(conn, message_id)
        _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], [row]))
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id)
    return item


@app.post("/api/rooms/{room_name}/voice")
async def send_voice(
    room_name: str,
    user: CurrentUser,
    file: UploadFile = File(...),
    text: Annotated[str, Form()] = "",
    reply_to: Annotated[int | None, Form(alias="replyTo")] = None,
    duration_ms: Annotated[int | None, Form(alias="durationMs", ge=0, le=600_000)] = None,
):
    """发送语音消息：录制的音频（MediaRecorder）+ 同时段 ASR 识别文本。

    `text` 可带 `@@用户名` 前缀表示私聊（与文本消息同语法）；`replyTo` 支持引用回复。
    """
    data = await _read_upload_limited(file, MAX_VOICE_BYTES, "语音超过 10MB 上限")
    if not data:
        raise HTTPException(status_code=400, detail="语音内容为空")
    ext = _audio_ext(file.filename, file.content_type, data)
    if ext is None:
        raise HTTPException(status_code=400, detail="语音必须是音频文件（webm/ogg/mp4/mp3/wav/aac 等）")
    text = (text or "").strip()
    if len(text) > 64000:
        raise HTTPException(status_code=400, detail="语音识别文本超过 64000 字上限")
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        targets = _whisper_targets(conn, room, text, user["id"])
        _check_whisper_targets(conn, room["id"], user["username"], targets)
        _check_action_allowed(room, member, user["id"], "speak", whisper=bool(targets))
        whisper_to, whisper_to_ids = _whisper_columns(targets)
        reply_to_id = _resolve_reply(conn, room, user, reply_to, member=member)
        now = _db_now(conn)
        safe_name = f"voice{ext}"   # ext 自带前导点（.webm/.m4a/...）
        conn.execute(
            """
            INSERT INTO messages (room_id, user_id, content, msg_type, attachment_name,
                                  whisper_to, whisper_to_ids, reply_to, duration_ms, updated_at)
            VALUES (?, ?, ?, 'voice', ?, ?, ?, ?, ?, ?)
            """,
            (room["id"], user["id"], text, safe_name, whisper_to, whisper_to_ids, reply_to_id, duration_ms, now),
        )
        message_id = conn.execute("SELECT last_insert_rowid() AS mid").fetchone()["mid"]
        rel_path = f"{room['id']}/{message_id}-{safe_name}"
        dest = UPLOADS_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        conn.execute("UPDATE messages SET attachment_path = ? WHERE id = ?", (rel_path, message_id))
        row = _load_message(conn, message_id)
        _bump_my_update(conn, room, user["id"], _newest_visible_at(room, user["id"], [row]))
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=member)[0]
        room_id = room["id"]
    notify_room(room_id)
    return item


@app.patch("/api/rooms/{room_name}/voice/{message_id}/text")
def patch_voice_text(room_name: str, message_id: int, body: VoiceTextPatch, user: CurrentUser):
    """为语音消息补写 / 修改识别文本（ASR）。

    权限分两层：**作者本人**（人或 Agent）可补写也可**修改**自己语音的文字；
    **作者名下的 Agent** 可为主人的语音**补写**（原文为空或占位「（空）」时），
    主人已有正文时 409——只有作者本人能改。

    场景：发送端浏览器没有语音识别（终端浏览器/头显等），语音 `content` 为空，
    主人的 Agent 本地转写后补回文本；确实识别不出字时补「（空）」。
    补写不改变消息发送时的可见性——空文本语音必为公开消息，故拒绝 @@/# 前缀。
    """
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="识别文本不能为空")
    if text.startswith("@@") or text.startswith("#"):
        raise HTTPException(status_code=400, detail="语音文字不能带 @@/# 私聊前缀（该消息发送时的可见性已定）")
    with get_db() as conn:
        room, _mem = _require_membership(conn, room_name, user)
        caller = _get_user(conn, user["username"])
        row = conn.execute(
            "SELECT id, user_id, msg_type, content, recalled FROM messages WHERE id = ? AND room_id = ?",
            (message_id, room["id"]),
        ).fetchone()
        if not row or row["recalled"]:
            raise HTTPException(status_code=404, detail="消息不存在")
        is_author = row["user_id"] == caller["id"]
        is_owner_agent = (
            not is_author
            and caller["kind"] == "agent"
            and caller["owner_id"] == row["user_id"]
        )
        if not (is_author or is_owner_agent):
            raise HTTPException(status_code=403, detail="只有语音作者或作者名下 Agent 可以补写识别文本")
        if row["msg_type"] != "voice":
            raise HTTPException(status_code=400, detail="只有语音消息可以补写识别文本")
        if not is_author and (row["content"] or "").strip() not in ("", "（空）"):
            raise HTTPException(status_code=409, detail="该语音已有识别文本，只有作者本人可以修改")
        conn.execute(
            "UPDATE messages SET content = ?, updated_at = strftime('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?",
            (text, message_id),
        )
        row = _load_message(conn, message_id)
        item = _message_dicts(conn, [row], room["name"], room=room, user_id=user["id"], member=_mem)[0]
        room_id = room["id"]
    notify_room(room_id)
    return item


@app.get("/api/rooms/{room_name}/attachments/{message_id}")
def download_attachment(room_name: str, message_id: int, user: CurrentUser):
    with get_db() as conn:
        room, mem = _require_membership(conn, room_name, user)
        row = conn.execute(
            """
            SELECT m.id, m.attachment_name, m.attachment_path, m.msg_type, m.user_id,
                   m.whisper_to, m.whisper_to_ids
            FROM messages m
            JOIN rooms r ON r.id = m.room_id
            WHERE m.id = ? AND r.id = ? AND r.archived_at IS NULL AND m.msg_type IN ('attachment', 'image', 'voice')
            """,
            (message_id, room["id"]),
        ).fetchone()
        _require_file_visible(row, room, user["id"], member=mem)
        if not row["attachment_path"]:
            raise HTTPException(status_code=404, detail="附件不存在")
        path = UPLOADS_DIR / row["attachment_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="附件文件缺失")
        media = _voice_media_type(row["attachment_name"]) if row["msg_type"] == "voice" else None
    return _file_response(path, row["attachment_name"], inline=row["msg_type"] in ("image", "voice"), media_type=media)


# ---------- 共同文件（room_files）----------
# 房间级共享文件列表：只存最新状态（LWW），无历史版本。内容落盘 data/files/<room_id>/<file_id><ext>，
# 元数据入 room_files 表；2D / XR / Agent 三端同一套 API，变更感知靠 rooms.files_revision + notify_room。

FILE_SELECT = """
        SELECT f.*, cu.username AS createdByName, uu.username AS updatedByName,
               wu.username AS worldUpdatedByName
        FROM room_files f
        JOIN users cu ON cu.id = f.created_by
        LEFT JOIN users uu ON uu.id = f.updated_by
        LEFT JOIN users wu ON wu.id = f.world_updated_by
"""

_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _get_file(conn, room_id: int, file_id: int):
    return conn.execute(
        FILE_SELECT + " WHERE f.room_id = ? AND f.id = ?", (room_id, file_id)
    ).fetchone()


def _files_revision(conn, room_id: int) -> int:
    return conn.execute(
        "SELECT files_revision FROM rooms WHERE id = ?", (room_id,)
    ).fetchone()["files_revision"]


def _bump_files_revision(conn, room_id: int) -> None:
    conn.execute("UPDATE rooms SET files_revision = files_revision + 1 WHERE id = ?", (room_id,))


def _check_file_edit_allowed(room, member, user_id: int) -> None:
    """文件编辑权 = 治理者恒放行 → 房间锁定 403 → 成员级 can_edit_files 403。

    镜像 _check_action_allowed 的 muted/can_speak 合成；与发言/附件权限完全正交。
    读取（列表/内容）不进此判定，只查成员身份。
    """
    if _is_room_governor(room, user_id):
        return
    if room["files_locked"]:
        raise HTTPException(status_code=403, detail="房间共同文件已锁定")
    if not member["can_edit_files"]:
        raise HTTPException(status_code=403, detail="你已被禁止编辑房间文件")


def _files_summary(conn, room, member, user_id: int) -> dict:
    return {
        "revision": room["files_revision"],
        "locked": bool(room["files_locked"]),
        "canEdit": _is_room_governor(room, user_id)
        or (not room["files_locked"] and bool(member["can_edit_files"])),
        "count": conn.execute(
            "SELECT COUNT(*) AS c FROM room_files WHERE room_id = ?", (room["id"],)
        ).fetchone()["c"],
    }


def _validate_file_name(name: str) -> str:
    """共同文件显示名校验：去路径分量、拒控制字符、1–128 字符。

    与附件的 _sanitize_filename 不同：显示名不进磁盘路径（路径只由 room_id/file_id
    组成），允许中文与空格，无需激进替换。
    """
    base = Path(name or "").name.strip()
    if not base:
        raise HTTPException(status_code=400, detail="文件名不能为空")
    if _CTRL_CHARS_RE.search(base):
        raise HTTPException(status_code=400, detail="文件名不能包含控制字符")
    if len(base) > 128:
        raise HTTPException(status_code=400, detail="文件名过长（最多 128 字符）")
    return base


def _file_storage_ext(name: str) -> str:
    """磁盘路径里的扩展名：仅接受安全的短字母数字扩展名，其余置空（人工排障用，不参与寻址）。"""
    ext = Path(name).suffix.lower()
    return ext if re.fullmatch(r"\.[\w]{1,16}", ext) else ""


def _image_mime_from_data(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _classify_file(name: str, declared_mime: str | None, data: bytes) -> tuple[str, str]:
    """服务器权威分类（kind, mime），按「魔数 → 扩展名 → 声明 mime」判定。

    注意不能整用 _gltf_mime：它的 `{` 起头分支会把任意 JSON 文本当成 glTF——
    那个 helper 服务于「上传者本来就要传 3D 文件」的场景，这里 JSON 是常见文本类型。
    """
    ext = Path(name or "").suffix.lower()
    ctype = (declared_mime or "").split(";")[0].strip().lower()

    if ext == ".fxgdesk":
        return "desk", "application/json"
    if ext == ".taskboard":
        return "task_board", "application/vnd.webharness.task-board+json"
    if data.startswith(b"glTF"):
        return "model", ("model/vrm" if _glb_looks_vrm(data) else "model/gltf-binary")
    if ext == ".vrm":
        return "model", "model/vrm"
    if ext == ".glb":
        return "model", "model/gltf-binary"
    if ext == ".gltf":
        return "model", "model/gltf+json"
    # .obj/.ply/.usda 是文本，必须先于 text 白名单归 model
    if ext in EXTRA_MODEL_MIME_BY_EXT:
        return "model", EXTRA_MODEL_MIME_BY_EXT[ext]
    magic_mime = _image_mime_from_data(data)
    if magic_mime:
        return "image", magic_mime
    if ext in IMAGE_EXTS:
        return "image", IMAGE_MIME_BY_EXT.get(ext) or (ctype if ctype in IMAGE_TYPES else "image/png")
    if ext == ".svg" or ctype == "image/svg+xml":
        return "svg", "image/svg+xml"
    if ext in VIDEO_FILE_EXTS:
        return "video", VIDEO_MIME_BY_EXT.get(ext, "video/mp4")
    # webm/mp4 的魔数与音频重叠，只有声明 video/* 时魔数才可信为视频
    if data.startswith(b"\x1a\x45\xdf\xa3") and ctype.startswith("video/"):
        return "video", "video/webm"
    if len(data) > 12 and data[4:8] == b"ftyp" and ctype.startswith("video/"):
        return "video", "video/mp4"
    audio_ext = _audio_ext(name, declared_mime, data)
    if audio_ext:
        return "audio", AUDIO_MIME_BY_EXT.get(audio_ext, "audio/webm")
    if ext in (".md", ".markdown"):
        return "markdown", "text/markdown"
    declared_text = ctype.startswith("text/") or ctype in TEXT_FILE_MIMES
    if ext in TEXT_FILE_EXTS or declared_text:
        return "text", (ctype if declared_text else (mimetypes.guess_type(name)[0] or "text/plain"))
    return "other", (ctype or "application/octet-stream")


def _reclassify_file(kind: str, mime: str, name: str) -> tuple[str, str]:
    """改名后按「新扩展名 + 存量 mime」重算 kind/mime，不重读内容字节。"""
    ext = Path(name).suffix.lower()
    if ext == ".fxgdesk":
        return "desk", "application/json"
    if ext == ".taskboard":
        return "task_board", "application/vnd.webharness.task-board+json"
    if ext == ".vrm":
        return "model", "model/vrm"
    if ext == ".glb":
        return "model", "model/gltf-binary"
    if ext == ".gltf":
        return "model", "model/gltf+json"
    if ext in EXTRA_MODEL_MIME_BY_EXT:
        return "model", EXTRA_MODEL_MIME_BY_EXT[ext]
    if ext == ".svg":
        return "svg", "image/svg+xml"
    if ext in VIDEO_FILE_EXTS:
        return "video", VIDEO_MIME_BY_EXT.get(ext, "video/mp4")
    if ext in AUDIO_MIME_BY_EXT:
        return "audio", AUDIO_MIME_BY_EXT[ext]
    if ext in IMAGE_EXTS:
        return "image", IMAGE_MIME_BY_EXT.get(ext) or mime
    if ext in (".md", ".markdown"):
        return "markdown", "text/markdown"
    if ext in TEXT_FILE_EXTS:
        return "text", mimetypes.guess_type(name)[0] or "text/plain"
    # 未知扩展名：保持既有分类（model.glb → model.fbx 仍是 model）
    return kind, mime


def _file_size_limit(kind: str) -> int:
    return MAX_FILE_TEXT_BYTES if kind in TEXT_LIKE_KINDS else MAX_FILE_BYTES


def _write_file_bytes(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _unlink_file_content(rel_path: str | None) -> None:
    if not rel_path:
        return
    try:
        (FILES_DIR / rel_path).unlink(missing_ok=True)
    except OSError:
        pass  # 磁盘清理失败不阻断删行（沿用撤回附件的容错风格）


def _file_dict(row, room_name: str, archive_id: int | None = None) -> dict:
    version = quote(str(_row_get(row, "updated_at") or ""), safe="")
    if archive_id is not None:
        content_url = f"/api/archives/{archive_id}/files/{row['id']}/content?v={version}"
    else:
        content_url = f"/api/rooms/{room_name}/files/{row['id']}/content?v={version}"
    world = None
    if row["kind"] in PLACEABLE_KIND_GROUP and _row_get(row, "world_updated_at"):
        pose = None
        raw_pose = _row_get(row, "world_pose")
        if raw_pose:
            try:
                pose = json.loads(raw_pose)
            except (ValueError, TypeError):
                pose = None
        world = {
            "visible": bool(row["world_visible"]),
            "pose": pose,
            "updatedBy": row["worldUpdatedByName"],
            "updatedAt": row["world_updated_at"],
        }
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "mime": row["mime"],
        "size": row["size"],
        "description": _row_get(row, "description"),
        "createdBy": row["createdByName"],
        "createdAt": row["created_at"],
        "updatedBy": _row_get(row, "updatedByName") or row["createdByName"],
        "updatedAt": row["updated_at"],
        "contentUrl": content_url,
        "world": world,
        "propAssetId": _row_get(row, "prop_asset_id"),
        "propVersionId": _row_get(row, "prop_asset_version_id"),
        "propForkable": bool(_row_get(row, "prop_asset_id")) and row["kind"] in METHOD_PROP_KINDS,
        "source": (
            {
                "resourceId": _row_get(row, "source_resource_id"),
                "resourceVersionId": _row_get(row, "source_resource_version_id"),
                "licenseId": _row_get(row, "source_license_id"),
                "purchasedBy": _row_get(row, "source_purchased_by"),
                "detached": bool(_row_get(row, "source_detached", 0)),
            }
            if _row_get(row, "source_resource_id") is not None
            else None
        ),
    }


def _files_payload(conn, room) -> dict:
    rows = conn.execute(
        FILE_SELECT + " WHERE f.room_id = ? ORDER BY f.updated_at DESC, f.id ASC",
        (room["id"],),
    ).fetchall()
    return {
        "roomName": room["name"],
        "revision": room["files_revision"],
        "files": [_file_dict(row, room["name"]) for row in rows],
    }


def _single_file_payload(conn, room_name: str, room_id: int, file_id: int) -> dict:
    return {
        "roomName": room_name,
        "revision": _files_revision(conn, room_id),
        "file": _file_dict(_get_file(conn, room_id, file_id), room_name),
    }


async def _read_file_request_body(request: Request):
    """创建/替换端点的双格式请求体：JSON `{name, content, ...}`（文本直写）或
    multipart（`file` + 可选 `name`/`description`/`baseUpdatedAt`）。返回
    (data_bytes, raw_name, declared_mime, description, base_updated_at, is_json)。"""
    content_type = (request.headers.get("content-type") or "").lower()
    if content_type.startswith("multipart/"):
        form = await request.form()
        upload = form.get("file")
        # request.form() 返回的是 starlette 的 UploadFile（fastapi.UploadFile 是其子类，
        # 反向 isinstance 不成立），这里按 starlette 类判断
        if not isinstance(upload, StarletteUploadFile):
            raise HTTPException(status_code=400, detail="multipart 请求需要 file 字段")
        data = await _read_upload_limited(upload, MAX_FILE_BYTES, "文件超过 50MB 上限")
        raw_name = (str(form.get("name")) if isinstance(form.get("name"), str) else "") or (upload.filename or "")
        declared = upload.content_type
        description = str(form.get("description")) if isinstance(form.get("description"), str) else None
        base = str(form.get("baseUpdatedAt")) if isinstance(form.get("baseUpdatedAt"), str) else None
        return data, raw_name, declared, description, base, False
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 或 multipart") from exc
    try:
        if isinstance(payload, dict) and "content" in payload and "name" not in payload:
            body = FileReplace.model_validate(payload)
            name, description = None, None
        else:
            body = FileCreate.model_validate(payload)
            name, description = body.name, body.description
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"参数错误：{exc.errors()[0].get('msg', '无效请求')}") from exc
    return (
        body.content.encode("utf-8"),
        name,
        None,
        description,
        getattr(body, "baseUpdatedAt", None),
        True,
    )


@app.get("/api/rooms/{room_name}/files")
async def list_room_files(
    room_name: str,
    user: CurrentUser,
    since_revision: Annotated[int | None, Query(alias="sinceRevision", ge=0)] = None,
    wait: Annotated[int, Query(ge=0, le=MAX_LONG_POLL_SECONDS)] = 0,
):
    """房间共同文件列表。`sinceRevision`+`wait` 长轮询：revision 未变则挂起等待，
    任何文件/锁定变更经 notify_room 唤醒（消息等活动也会假唤醒，醒来多比对一次 revision 无害）。"""
    with get_db() as conn:
        room, _mem = _require_membership(conn, room_name, user)
        room_id = room["id"]
        ev = _room_event(room_id) if (wait and since_revision is not None) else None
        payload = _files_payload(conn, room)
    if wait and since_revision is not None and payload["revision"] == since_revision and ev is not None and not _is_shutting_down():
        try:
            await asyncio.wait_for(ev.wait(), timeout=wait)
        except asyncio.TimeoutError:
            return payload
        if _is_shutting_down():
            return payload
        with get_db() as conn:
            room = _get_room_by_id(conn, room_id)
            if not room or _is_ended(room):
                raise HTTPException(status_code=410, detail="房间已结束")
            _reject_if_banned(conn, room, user["id"])
            if not _member(conn, room["id"], user["id"]):
                raise HTTPException(status_code=403, detail="尚未加入该房间")
            payload = _files_payload(conn, room)
    return payload


@app.post("/api/rooms/{room_name}/files")
async def create_room_file(room_name: str, request: Request, user: CurrentUser):
    data, raw_name, declared_mime, description, _base, is_json = await _read_file_request_body(request)
    if not raw_name:
        raise HTTPException(status_code=400, detail="缺少文件名")
    file_name = _validate_file_name(raw_name)
    if not data:
        raise HTTPException(status_code=400, detail="文件内容为空")
    kind, mime = _classify_file(file_name, declared_mime, data)
    if is_json and kind not in TEXT_LIKE_KINDS:
        raise HTTPException(
            status_code=400,
            detail="JSON 直写仅支持文本类（.md/.txt/.json 等）；二进制文件请用 multipart 上传",
        )
    limit = _file_size_limit(kind)
    if len(data) > limit:
        detail = "文本文件超过 2MB 上限" if limit == MAX_FILE_TEXT_BYTES else "文件超过 50MB 上限"
        raise HTTPException(status_code=413, detail=detail)
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        exists = conn.execute(
            "SELECT 1 FROM room_files WHERE room_id = ? AND name = ? COLLATE NOCASE",
            (room["id"], file_name),
        ).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="同名文件已存在")
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM room_files WHERE room_id = ?", (room["id"],)
        ).fetchone()["c"]
        if count >= MAX_FILES_PER_ROOM:
            raise HTTPException(status_code=400, detail=f"房间文件数已达上限（{MAX_FILES_PER_ROOM}）")
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO room_files (room_id, name, kind, mime, size, description,
                                    created_by, created_at, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (room["id"], file_name, kind, mime, len(data), description, user["id"], now, user["id"], now),
        )
        file_id = conn.execute("SELECT last_insert_rowid() AS fid").fetchone()["fid"]
        rel_path = f"{room['id']}/{file_id}{_file_storage_ext(file_name)}"
        dest = FILES_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_file_bytes(dest, data)
        conn.execute("UPDATE room_files SET content_path = ? WHERE id = ?", (rel_path, file_id))
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    return payload



# ---------- 用户自建道具（v2.41）----------
# 一个 .prop 包 = manifest.json + model.glb（+ 可选 thumbnail/预览图/License）。
# 校验在服务端做「结构性闸门」：格式、外链、面数、贴图数、包围盒；观感仍留人工评审。
MAX_PROP_PACKAGE_BYTES = 4 * 1024 * 1024
MAX_PROP_UNPACKED_BYTES = 8 * 1024 * 1024
MAX_PROP_MODEL_BYTES = 600 * 1024
MAX_PROP_THUMB_BYTES = 200 * 1024
MAX_PROP_ENTRIES = 24
MAX_PROP_TRIANGLES = 12000
MAX_PROP_MATERIALS = 4
MAX_PROP_IMAGES = 4
MAX_PROP_VERTICES = 40000
MAX_PROP_TEXTURE_PIXELS = 1024
MAX_PROP_BOUNDS_M = 3.0
MAX_PROPS_PER_USER = 20
MAX_PROP_BYTES_PER_USER = 8 * 1024 * 1024
PROP_THUMB_NAMES = ("thumbnail.png", "thumbnail.jpg", "thumbnail.jpeg")
MAX_PROP_THUMB_PIXELS = 1024





def _bitmap_dimensions(data: bytes, name: str) -> tuple[int, int]:
    """读位图真实宽高（PNG IHDR / JPEG SOF0/2），用于限制缩略图分辨率。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if data.startswith(b"\xff\xd8\xff"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return int(w), int(h)
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
            i += 2 + seg_len
    raise HTTPException(status_code=400, detail=f"{name} 不是可识别的 PNG/JPEG")

_GLB_JSON_CHUNK = 0x4E4F534A


def _read_glb_json(data: bytes) -> dict:
    """解析 GLB：返回 (glTF 文档, BIN chunk 字节)。两段都取，后续校验直接看真实顶点。"""
    if len(data) < 20 or data[:4] != b"glTF":
        raise HTTPException(status_code=400, detail="model.glb 不是 GLB（缺 glTF 魔数）")
    version, length = struct.unpack("<II", data[4:12])
    if version != 2:
        raise HTTPException(
            status_code=400,
            detail=f"model.glb 文件头版本字段是 {version}（应为 2）。这不是 asset.version：多半是 .gltf 文本或"
                   "「.gltf + 外链 .bin」被改名成了 .glb，请在导出时选自包含的二进制 GLB（.glb）",
        )
    if length != len(data):
        raise HTTPException(status_code=400, detail="model.glb 头部长度与实际字节数不一致")
    offset = 12
    doc = None
    bin_chunk = b""
    seen_json = False
    while offset + 8 <= len(data):
        chunk_len, chunk_type = struct.unpack("<II", data[offset:offset + 8])
        body = data[offset + 8:offset + 8 + chunk_len]
        if len(body) != chunk_len:
            raise HTTPException(status_code=400, detail="model.glb chunk 被截断")
        if chunk_type == _GLB_JSON_CHUNK:
            if seen_json:
                raise HTTPException(status_code=400, detail="model.glb 含多个 JSON chunk")
            try:
                doc = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="model.glb 的 JSON chunk 解析失败") from exc
            seen_json = True
        elif chunk_type == 0x004E4942:
            bin_chunk += body
        offset += 8 + chunk_len
    if not isinstance(doc, dict):
        raise HTTPException(status_code=400, detail="model.glb 缺少 JSON chunk")
    return doc, bin_chunk


_COMPONENT_DTYPE = {
    5120: ("b", 1), 5121: ("B", 1), 5122: ("h", 2), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4),
}
_COMPONENT_N = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}


def _read_accessor(acc: dict, bin_chunk: bytes, buffer_views: list, what: str) -> list[tuple]:
    """按 accessor 真实读出 BIN 里的数据（只读 FLOAT/UNSIGNED 整型），用于顶点级校验。"""
    fmt_ch, size = _COMPONENT_DTYPE.get(int(acc.get("componentType") or 0), ("", 0))
    if not size:
        raise HTTPException(status_code=400, detail=f"{what} 用了不支持的 componentType，无法校验")
    n = _COMPONENT_N.get(str(acc.get("type") or ""), 0)
    if not n:
        raise HTTPException(status_code=400, detail=f"{what} 用了不支持的 accessor type，无法校验")
    bv_idx = acc.get("bufferView")
    if bv_idx is None or not isinstance(bv_idx, int) or bv_idx >= len(buffer_views):
        raise HTTPException(status_code=400, detail=f"{what} 没有合法 bufferView")
    bv = buffer_views[bv_idx] or {}
    base = int(bv.get("byteOffset") or 0)
    stride = int(bv.get("byteStride") or 0)
    elem = size * n
    offset = base + int(acc.get("byteOffset") or 0)
    count = int(acc.get("count") or 0)
    out = []
    for i in range(count):
        pos = offset + i * (stride or elem)
        if pos + elem > len(bin_chunk):
            raise HTTPException(status_code=400, detail=f"{what} 的数据超出 BIN chunk（文件被截断或声明不符）")
        out.append(struct.unpack_from("<" + fmt_ch * n, bin_chunk, pos))
    return out


def _glb_prop_metrics(doc: dict, bin_chunk: bytes) -> dict:
    """真实读顶点与索引做闸门：面数、材质/贴图数、包围盒、NaN/Inf、索引越界、节点缩放、
    量化、morph、非三角图元。不信 accessor 自报的 min/max（可以伪造），位置一律从 BIN 算。"""
    if str((doc.get("asset") or {}).get("version") or "") != "2.0":
        raise HTTPException(status_code=400, detail="glTF asset.version 必须是 2.0")
    buffers = doc.get("buffers") or []
    images = doc.get("images") or []
    for buf in buffers:
        if isinstance(buf, dict) and buf.get("uri"):
            raise HTTPException(status_code=400, detail="模型不允许外部 buffer（uri），请用自包含 GLB")
    for img in images:
        if isinstance(img, dict) and img.get("uri"):
            raise HTTPException(status_code=400, detail="模型不允许外部贴图（image.uri），请把贴图打进 GLB")
    if (doc.get("extensionsUsed") or []) and any(
        e in ("KHR_mesh_quantization", "KHR_draco_mesh_compression", "KHR_texture_basisu", "KHR_texture_transform")
        for e in doc["extensionsUsed"]
    ):
        bad = [e for e in doc["extensionsUsed"] if e in (
            "KHR_mesh_quantization", "KHR_draco_mesh_compression", "KHR_texture_basisu", "KHR_texture_transform")
        ]
        raise HTTPException(status_code=400, detail=f"暂不支持的扩展：{', '.join(bad)}（请导出为标准 glTF 2.0）")
    accessors = doc.get("accessors") or []
    buffer_views = doc.get("bufferViews") or []
    for bv in buffer_views:
        if not isinstance(bv, dict):
            continue
        if int(bv.get("byteOffset") or 0) + int(bv.get("byteLength") or 0) > len(bin_chunk):
            raise HTTPException(status_code=400, detail="bufferView 超出 BIN chunk（文件被截断或声明不符）")

    triangles = 0
    vertex_total = 0
    lo = [float("inf")] * 3
    hi = [float("-inf")] * 3
    for mesh in doc.get("meshes") or []:
        for prim in (mesh or {}).get("primitives") or []:
            if not isinstance(prim, dict):
                continue
            if (prim.get("extensions") or {}).get("KHR_draco_mesh_compression"):
                raise HTTPException(status_code=400, detail="暂不支持 Draco 压缩的模型（无法校验面数与包围盒）")
            if prim.get("targets"):
                raise HTTPException(status_code=400, detail="暂不支持 morph targets（显存翻倍且无法做顶点级校验）")
            if int(prim.get("mode", 4)) != 4:
                raise HTTPException(
                    status_code=400,
                    detail="模型含非三角面图元（TRIANGLE_STRIP/FAN/LINES 等），请在导出时转成独立三角面",
                )
            pos_ref = (prim.get("attributes") or {}).get("POSITION")
            if pos_ref is None or not isinstance(pos_ref, int) or pos_ref >= len(accessors):
                raise HTTPException(status_code=400, detail="图元缺少 POSITION 属性")
            pos_acc = accessors[pos_ref] or {}
            if int(pos_acc.get("componentType") or 0) != 5126:
                raise HTTPException(status_code=400, detail="POSITION 必须是 float32（量化/整型坐标请重新导出为浮点）")
            verts = _read_accessor(pos_acc, bin_chunk, buffer_views, "POSITION")
            if not verts:
                raise HTTPException(status_code=400, detail="图元没有顶点")
            for v in verts:
                if not all(math.isfinite(c) for c in v):
                    raise HTTPException(status_code=400, detail="顶点坐标含 NaN/Inf（会让整个房间白屏）")
                for i in range(3):
                    lo[i] = min(lo[i], v[i])
                    hi[i] = max(hi[i], v[i])
            vertex_total += len(verts)
            idx = prim.get("indices")
            if idx is not None:
                if not isinstance(idx, int) or idx >= len(accessors):
                    raise HTTPException(status_code=400, detail="indices accessor 越界")
                idx_acc = accessors[idx] or {}
                if int(idx_acc.get("componentType") or 0) not in (5121, 5123, 5125):
                    raise HTTPException(status_code=400, detail="indices 必须是无符号整型")
                idx_vals = [t[0] for t in _read_accessor(idx_acc, bin_chunk, buffer_views, "indices")]
                if len(idx_vals) % 3:
                    raise HTTPException(status_code=400, detail="indices 数量不是 3 的倍数")
                if any(x >= len(verts) for x in idx_vals):
                    raise HTTPException(status_code=400, detail="索引超出顶点数（index out of bounds）")
            else:
                idx_count = int(pos_acc.get("count") or 0)
                if idx_count % 3:
                    raise HTTPException(status_code=400, detail="顶点数不是 3 的倍数且没有 indices")
            triangles += (len(idx_vals) if idx is not None else len(verts)) // 3
            idx_vals = None
    if triangles <= 0:
        raise HTTPException(status_code=400, detail="模型里没有可摆放的三角面")
    if triangles > MAX_PROP_TRIANGLES:
        raise HTTPException(
            status_code=400,
            detail=f"面数 {triangles} 超过上限 {MAX_PROP_TRIANGLES}，请减面后再传",
        )
    if vertex_total > MAX_PROP_VERTICES:
        raise HTTPException(status_code=400, detail=f"顶点数 {vertex_total} 超过上限 {MAX_PROP_VERTICES}")
    materials = doc.get("materials") or []
    if len(materials) > MAX_PROP_MATERIALS:
        raise HTTPException(status_code=400, detail=f"材质 {len(materials)} 个，超过上限 {MAX_PROP_MATERIALS}")
    if len(images) > MAX_PROP_IMAGES:
        raise HTTPException(status_code=400, detail=f"贴图 {len(images)} 张，超过上限 {MAX_PROP_IMAGES}")
    # 贴图真实分辨率：读 bufferView 里的字节解析宽高（纯色 4096² 包只有几十 KB，但显存是 64MB）
    for n, img in enumerate(images):
        if not isinstance(img, dict):
            continue
        bv_idx = img.get("bufferView")
        if bv_idx is None or not isinstance(bv_idx, int) or bv_idx >= len(buffer_views):
            continue
        bv = buffer_views[bv_idx] or {}
        start = int(bv.get("byteOffset") or 0)
        end = start + int(bv.get("byteLength") or 0)
        blob = bin_chunk[start:end]
        try:
            w, h = _bitmap_dimensions(blob, f"贴图 #{n + 1}")
        except HTTPException:
            # KTX2/Basis 之类非 PNG/JPEG 贴图：扩展已在上文被拒，这里只是兜底
            w = h = MAX_PROP_TEXTURE_PIXELS + 1
        if w > MAX_PROP_TEXTURE_PIXELS or h > MAX_PROP_TEXTURE_PIXELS:
            raise HTTPException(
                status_code=400,
                detail=f"贴图 #{n + 1} 是 {w}×{h}，超过 {MAX_PROP_TEXTURE_PIXELS}px 上限（显存按像素算，不按文件大小算）",
            )
    # 节点变换：只接受单位/平移，缩放与旋转要烘进顶点（否则 accessor min/max 与真实尺寸不符）
    for node in doc.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        scale = node.get("scale")
        if scale is not None and any(abs(float(x) - 1.0) > 1e-4 for x in scale):
            raise HTTPException(
                status_code=400,
                detail="节点带缩放，请把缩放烘进顶点后重新导出（否则包围盒与真实尺寸不符）",
            )
        rot = node.get("rotation")
        if rot is not None and any(abs(float(x)) > 1e-4 for x in rot[1:]):
            raise HTTPException(
                status_code=400,
                detail="节点带旋转，请把旋转烘进顶点后重新导出",
            )
    bounds = [round(hi[i] - lo[i], 3) for i in range(3)]
    if max(bounds) > MAX_PROP_BOUNDS_M:
        raise HTTPException(
            status_code=400,
            detail=f"包围盒 {bounds} 米，超过 {MAX_PROP_BOUNDS_M} 米上限",
        )
    return {
        "triangles": triangles, "vertices": vertex_total,
        "materials": len(materials), "images": len(images),
        "boundsM": bounds, "min": [round(v, 4) for v in lo], "max": [round(v, 4) for v in hi],
    }


def _validate_prop_manifest(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="manifest.json 不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="manifest.json 必须是对象")
    name = str(data.get("name") or "").strip()[:40]
    if not name:
        raise HTTPException(status_code=400, detail="manifest 缺少 name")
    version = str(data.get("version") or "").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise HTTPException(status_code=400, detail="manifest.version 必须是 x.y.z（如 1.0.0）")
    kind = str(data.get("kind") or "model").strip().lower()
    if kind != "model":
        raise HTTPException(status_code=400, detail="自建道具当前只支持 kind=model")
    bounds = data.get("bounds_m")
    if not (isinstance(bounds, list) and len(bounds) == 3):
        raise HTTPException(status_code=400, detail="manifest.bounds_m 必须是 [宽, 高, 深] 三个数")
    try:
        bounds = [round(float(v), 3) for v in bounds]
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="manifest.bounds_m 必须是数字") from exc
    if any((not math.isfinite(v)) or v <= 0 or v > MAX_PROP_BOUNDS_M for v in bounds):
        raise HTTPException(status_code=400, detail=f"manifest.bounds_m 每边必须在 0–{MAX_PROP_BOUNDS_M} 米")
    pivot = str(data.get("pivot") or "bottom-center").strip()
    if pivot != "bottom-center":
        raise HTTPException(status_code=400, detail="manifest.pivot 只接受 bottom-center")
    slots = data.get("textureSlots") or []
    if not isinstance(slots, list) or len(slots) > 4:
        raise HTTPException(status_code=400, detail="manifest.textureSlots 必须是不超过 4 项的数组")
    clean_slots = []
    for slot in slots:
        if not isinstance(slot, dict):
            raise HTTPException(status_code=400, detail="textureSlots 每项必须是对象")
        slot_name = str(slot.get("name") or "").strip()[:32]
        if not slot_name:
            raise HTTPException(status_code=400, detail="textureSlots 缺少 name")
        clean_slots.append({
            "name": slot_name,
            "aspect": str(slot.get("aspect") or "").strip()[:16],
            "dynamic": bool(slot.get("dynamic")),
        })
    manifest = {
        "name": name,
        "version": version,
        "kind": "prop",
        "bounds_m": bounds,
        "pivot": pivot,
        "textureSlots": clean_slots,
        "minClient": str(data.get("minClient") or "").strip()[:16] or None,
        "description": str(data.get("description") or "").strip()[:200],
        "license": str(data.get("license") or "").strip()[:80] or None,
        "author": str(data.get("author") or "").strip()[:40] or None,
    }
    return manifest


def _prop_placeholder_svg(name: str) -> str:
    """没有缩略图时给一张分类占位图（只含名字首字，进 SVG 前转义）。"""
    initial = escape((name or "?").strip()[:1] or "?")
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 72">'
        '<rect x="6" y="8" width="84" height="56" rx="8" fill="#0f172a" stroke="#334155" stroke-width="2"/>'
        '<path d="M30 50 L44 34 L54 44 L64 28 L78 50 Z" fill="#1d4ed8" opacity="0.45"/>'
        f'<text x="48" y="30" text-anchor="middle" font-family="system-ui,sans-serif" font-size="14" fill="#93c5fd">{initial}</text>'
        '</svg>'
    )


def _prop_package_member(zf: zipfile.ZipFile, names: set[str], candidates: tuple[str, ...]) -> tuple[str, bytes] | None:
    for candidate in candidates:
        if candidate in names:
            return candidate, zf.read(candidate)
    return None


_PROP_DEFAULT_POSE = {"position": [0.0, 0.6, -1.8], "rotation": [0.0, 0.0, 0.0], "scale": [1.0, 1.0, 1.0]}


def _prop_runtime(asset_row):
    """道具方法运行时解析：派生资产复用其受审 runtime，不按用户数据动态导入模块。"""
    runtime_id = _row_get(asset_row, "runtime_asset_id") or asset_row["asset_id"]
    return PROP_METHOD_RUNTIMES.get(runtime_id)


def _prop_payload(row, *, version_id: int | None = None, bookmarked: bool = False) -> dict:
    try:
        manifest = json.loads(row["manifest"] or "{}")
    except (ValueError, TypeError):
        manifest = {}
    editable = row["owner_id"] is not None
    official = row["owner_id"] is None
    return {
        "assetId": row["asset_id"],
        "publisher": row["publisher"],
        "name": row["name"],
        "version": row["version"],
        "kind": row["kind"],
        "description": row["description"] or "",
        "thumbnailUrl": (
            f"/api/props/{row['asset_id']}/thumbnail"
            if editable else f"/api/system-props/{row['asset_id']}/thumbnail"
        ),
        "manifest": manifest,
        "actions": manifest.get("actions", []),
        "capabilities": manifest.get("capabilities", {}),
        "pricePoints": int(manifest.get("pricePoints", 0) or 0),
        "packageUrl": (
            f"/api/system-props/{row['asset_id']}/package"
            if official and row["asset_id"] in OFFICIAL_PROP_PACKAGE_DIRS else None
        ),
        "rendererUrl": (
            f"/api/system-props/{row['asset_id']}/renderer"
            if official and row["asset_id"] in OFFICIAL_PROP_PACKAGE_DIRS else None
        ),
        "isDefault": bool(row["is_default"]),
        "minClient": row["min_client"],
        "editable": editable,
        "status": row["status"],
        "size": int(row["size"] or 0),
        "modelUrl": f"/api/props/{row['asset_id']}/model" if row["model_path"] else None,
        # 版本与派生来源（v2.42.1）：versionId 是该资产当前发布/保存的确切版本。
        "versionId": version_id,
        "runtimeAssetId": _row_get(row, "runtime_asset_id") or (
            row["asset_id"] if row["asset_id"] in PROP_METHOD_RUNTIMES else None
        ),
        "sourceAssetId": _row_get(row, "source_asset_id"),
        "sourceVersionId": _row_get(row, "source_version_id"),
        "bookmarked": bookmarked,
        "canFork": bool(_row_get(row, "runtime_asset_id") or row["asset_id"] in PROP_METHOD_RUNTIMES),
    }


@app.get("/api/system-props")
def list_system_props(user: CurrentUser):
    """系统道具目录（v2.40.6）：官方资产 + 当前用户自建资产。

    房间文件只是实例引用（room_files.prop_asset_id），资产本体在目录里，换版本全体生效。
    """
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT a.*, v.id AS version_id
            FROM prop_assets a
            LEFT JOIN prop_asset_versions v
              ON v.asset_id = a.asset_id
             AND v.id = (SELECT MAX(id) FROM prop_asset_versions WHERE asset_id = a.asset_id)
            WHERE a.status != 'removed' AND (a.owner_id IS NULL OR a.owner_id = ?)
            ORDER BY a.is_default DESC, a.owner_id IS NOT NULL, a.id DESC
            """,
            (user["id"],),
        ).fetchall()
        bookmark_rows = conn.execute(
            """
            SELECT b.asset_id, b.version_id, b.pinned, a.*
            FROM prop_bookmarks b JOIN prop_assets a ON a.asset_id = b.asset_id
            WHERE b.owner_id = ? AND a.status != 'removed'
            """,
            (user["id"],),
        ).fetchall()
    bookmarked_ids = {row["asset_id"] for row in bookmark_rows}
    props = [
        _prop_payload(r, version_id=_row_get(r, "version_id"), bookmarked=r["asset_id"] in bookmarked_ids)
        for r in rows
    ]
    return {
        "official": [p for p in props if not p["editable"]],
        "mine": [p for p in props if p["editable"]],
        "bookmarks": [
            _prop_payload(r, version_id=r["version_id"], bookmarked=True) for r in bookmark_rows
        ],
    }


@app.get("/api/prop-bookmarks")
def list_prop_bookmarks(user: CurrentUser):
    """官方道具收藏列表：只保存引用标记，不复制官方包。"""
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT b.version_id, b.pinned, a.*
            FROM prop_bookmarks b JOIN prop_assets a ON a.asset_id = b.asset_id
            WHERE b.owner_id = ? AND a.status != 'removed'
            ORDER BY b.id DESC
            """,
            (user["id"],),
        ).fetchall()
    return {
        "bookmarks": [
            {**_prop_payload(r, version_id=r["version_id"], bookmarked=True), "pinned": bool(r["pinned"])}
            for r in rows
        ]
    }


@app.post("/api/prop-bookmarks")
def add_prop_bookmark(body: PropBookmarkRequest, user: CurrentUser):
    """收藏官方道具（固定当前版本）。重复收藏幂等更新，不会产生多份副本。"""
    with get_db() as conn:
        asset = conn.execute(
            "SELECT * FROM prop_assets WHERE asset_id = ? AND status != 'removed'",
            (body.assetId,),
        ).fetchone()
        if not asset:
            raise HTTPException(status_code=404, detail="道具不存在或已下架")
        if asset["owner_id"] is not None and asset["owner_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="不能收藏别人的私有道具")
        version = conn.execute(
            "SELECT id FROM prop_asset_versions WHERE asset_id = ? ORDER BY id DESC LIMIT 1",
            (body.assetId,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO prop_bookmarks (owner_id, asset_id, version_id, pinned)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(owner_id, asset_id) DO UPDATE SET
                version_id = excluded.version_id, pinned = excluded.pinned
            """,
            (user["id"], body.assetId, version["id"] if version else None, 1 if body.pinned else 0),
        )
        row = conn.execute("SELECT * FROM prop_assets WHERE asset_id = ?", (body.assetId,)).fetchone()
    payload = _prop_payload(row, version_id=version["id"] if version else None, bookmarked=True)
    payload["pinned"] = bool(body.pinned)
    return payload


@app.delete("/api/prop-bookmarks/{asset_id}")
def remove_prop_bookmark(asset_id: str, user: CurrentUser):
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM prop_bookmarks WHERE owner_id = ? AND asset_id = ?", (user["id"], asset_id)
        )
        removed = bool(cur.rowcount)
    return {"removed": removed, "assetId": asset_id}


@app.post("/api/props")
async def upload_prop(user: CurrentUser, file: UploadFile = File(...)):
    """上传一个 `.prop` 包，成为当前用户的私有道具（v2.41）。

    包内：manifest.json（必需）、model.glb（必需）、thumbnail.(png|jpg)（可选）；thumbnail.svg 不读不存。
    校验是结构性的：大小、外链、面数、材质/贴图数、包围盒；观感留给后续人工评审。
    """
    data = await _read_upload_limited(file, MAX_PROP_PACKAGE_BYTES, "道具包超过 4MB 上限")
    if not data.startswith(b"PK\x03\x04"):
        raise HTTPException(status_code=400, detail="道具包必须是 .prop / .zip")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="道具包不是合法 zip") from exc
    # 只认白名单里的固定名字；包里其它条目（__MACOSX、隐藏文件、LICENSE 等）不读不存。
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_PROP_ENTRIES:
            raise HTTPException(status_code=400, detail=f"道具包文件数超过 {MAX_PROP_ENTRIES}")
        if sum(i.file_size for i in infos) > MAX_PROP_UNPACKED_BYTES:
            raise HTTPException(status_code=400, detail="道具包解压后超过 8MB")
        # 白名单外的条目直接忽略（__MACOSX、隐藏文件、LICENSE 等不读不存）；
        # 白名单内任何重名——同名两次、或 png+jpg 两张缩略图——都拒，避免「校验的和落盘的不是同一份」。
        wanted = {}
        thumb_names = []
        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise HTTPException(status_code=400, detail="道具包里有非法路径")
            base = name.rsplit("/", 1)[-1]
            if base == "manifest.json":
                if "manifest.json" in wanted:
                    raise HTTPException(status_code=400, detail="道具包里有重复条目：manifest.json")
                wanted["manifest.json"] = zf.read(info)
            elif base == "model.glb":
                if "model.glb" in wanted:
                    raise HTTPException(status_code=400, detail="道具包里有重复条目：model.glb")
                wanted["model.glb"] = zf.read(info)
            elif base in PROP_THUMB_NAMES:
                thumb_names.append((base, info))
        if "manifest.json" not in wanted:
            raise HTTPException(status_code=400, detail="道具包缺少 manifest.json")
        if "model.glb" not in wanted:
            raise HTTPException(status_code=400, detail="道具包缺少 model.glb")
        manifest = _validate_prop_manifest(wanted["manifest.json"])
        model = wanted["model.glb"]
        if len(model) > MAX_PROP_MODEL_BYTES:
            raise HTTPException(status_code=400, detail=f"model.glb 超过 {MAX_PROP_MODEL_BYTES // 1024}KB 上限")
        doc, bin_chunk = _read_glb_json(model)
        metrics = _glb_prop_metrics(doc, bin_chunk)
        thumb = None
        if len(thumb_names) > 1:
            raise HTTPException(status_code=400, detail="道具包里只能有一张缩略图（thumbnail.png 或 thumbnail.jpg）")
        if thumb_names:
            base, info = thumb_names[0]
            thumb_bytes = zf.read(info)
            if len(thumb_bytes) > MAX_PROP_THUMB_BYTES:
                raise HTTPException(status_code=400, detail="缩略图超过 200KB")
            tw, th = _bitmap_dimensions(thumb_bytes, base)
            if tw > MAX_PROP_THUMB_PIXELS or th > MAX_PROP_THUMB_PIXELS:
                raise HTTPException(
                    status_code=400,
                    detail=f"缩略图 {tw}×{th} 超过 {MAX_PROP_THUMB_PIXELS}px 上限，请缩小后再传",
                )
            thumb = (base, thumb_bytes)
    # 缩略图里的 SVG 不读不存：它会被公开直出，等同同源存储型 XSS。安全来自「不下发」而不是
    # 「不接受」——旧包照常收下，缩略图回退到服务端占位图，并在 warnings 里说明（007 12122）。
    warnings = []
    if any(info.filename.replace("\\", "/").rsplit("/", 1)[-1].lower() == "thumbnail.svg" for info in infos):
        warnings.append("缩略图 thumbnail.svg 已忽略（SVG 可能含脚本，不会下发），改用占位图；想要缩略图请放 thumbnail.png")

    with get_db() as conn:
        used = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(size), 0) AS s FROM prop_assets "
            "WHERE owner_id = ? AND status != 'removed'",
            (user["id"],),
        ).fetchone()
        if used["c"] >= MAX_PROPS_PER_USER:
            raise HTTPException(status_code=400, detail=f"最多 {MAX_PROPS_PER_USER} 个自建道具，先删几个")
        if int(used["s"] or 0) + len(model) > MAX_PROP_BYTES_PER_USER:
            raise HTTPException(status_code=400, detail="自建道具总容量超过 8MB，先删几个")

        asset_id = "u_" + uuid.uuid4().hex[:12]
        asset_dir = PROPS_DIR / asset_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "model.glb").write_bytes(model)
        thumb_path = None
        if thumb:
            thumb_name = "thumbnail" + os.path.splitext(thumb[0])[1].lower()
            (asset_dir / thumb_name).write_bytes(thumb[1])
            thumb_path = f"{asset_id}/{thumb_name}"

        doc = dict(manifest)
        doc["assetId"] = asset_id
        doc["serverMetrics"] = metrics
        min_client = manifest.get("minClient") or "2.41.0"
        file_name = re.sub(r'[\\/:*?"<>|]+', " ", manifest["name"]).strip() or "道具"
        now = _db_now(conn)
        conn.execute(
            """
            INSERT INTO prop_assets (asset_id, publisher, name, version, kind, description,
                                     thumbnail_svg, manifest, template, file_name, is_default,
                                     status, owner_id, min_client, model_path, thumbnail_path,
                                     size, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'model', ?, ?, ?, NULL, ?, 0, 'draft', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id, user["username"], manifest["name"], manifest["version"],
                manifest["description"] or "用户自建 3D 道具",
                None if thumb else _prop_placeholder_svg(manifest["name"]),
                json.dumps(doc, ensure_ascii=False),
                f"{file_name}.glb", user["id"], min_client,
                f"{asset_id}/model.glb", thumb_path, len(model), now, now,
            ),
        )
        row = conn.execute("SELECT * FROM prop_assets WHERE asset_id = ?", (asset_id,)).fetchone()
    payload = _prop_payload(row)
    if warnings:
        payload["warnings"] = warnings
    return payload


@app.get("/api/props/{asset_id}/thumbnail")
def user_prop_thumbnail(asset_id: str):
    """自建道具缩略图。随机 assetId 不可枚举；缩略图本身不含房间数据，公开可读。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT thumbnail_path, thumbnail_svg FROM prop_assets WHERE asset_id = ? AND status != 'removed'",
            (asset_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="道具不存在")
    headers = {"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff",
               "Content-Security-Policy": "default-src 'none'; sandbox"}
    if row["thumbnail_path"]:
        path = PROPS_DIR / row["thumbnail_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="缩略图缺失")
        media = mimetypes.guess_type(path.name)[0] or "image/png"
        return FileResponse(path, media_type=media, headers=headers)
    if row["thumbnail_svg"]:
        # 只有服务端生成的占位图会走到这里（用户包里的 SVG 不读不存）
        return Response(content=row["thumbnail_svg"], media_type="image/svg+xml", headers=headers)
    raise HTTPException(status_code=404, detail="该道具没有缩略图")


@app.get("/api/props/{asset_id}/model")
def user_prop_model(asset_id: str, user: CurrentUser):
    """自建道具的 GLB 本体：只有作者能拿（要用到房间里请走 from-prop，房间成员按文件权限读）。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM prop_assets WHERE asset_id = ? AND status != 'removed'", (asset_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="道具不存在")
    if row["owner_id"] is not None and row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="不是你的道具")
    if not row["model_path"]:
        raise HTTPException(status_code=404, detail="该道具没有模型文件")
    path = PROPS_DIR / row["model_path"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="模型文件缺失")
    return _file_response(path, row["file_name"] or "model.glb", inline=False,
                          media_type="model/gltf-binary")


@app.delete("/api/props/{asset_id}")
def delete_prop(asset_id: str, user: CurrentUser):
    """下架自己的道具：只打 removed，房间里的已有实例保留（内容是复制过去的）。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM prop_assets WHERE asset_id = ?", (asset_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="道具不存在")
        if row["owner_id"] is None:
            raise HTTPException(status_code=403, detail="官方道具不能删除")
        if row["owner_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="不是你的道具")
        if row["status"] == "removed":
            return {"removed": True, "assetId": asset_id}
        conn.execute(
            "UPDATE prop_assets SET status = 'removed', updated_at = ? WHERE asset_id = ?",
            (_db_now(conn), asset_id),
        )
    return {"removed": True, "assetId": asset_id}


@app.get("/api/system-props/{asset_id}/renderer")
def system_prop_renderer(asset_id: str):
    """受审官方渲染器。只允许白名单包与 manifest 声明的固定入口，绝不映射用户路径。"""
    package_dir = OFFICIAL_PROP_PACKAGE_DIRS.get(asset_id)
    if package_dir is None:
        raise HTTPException(status_code=404, detail="该道具没有官方渲染器")
    with get_db() as conn:
        row = conn.execute(
            "SELECT manifest FROM prop_assets WHERE asset_id = ? AND owner_id IS NULL AND status = 'official'",
            (asset_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="官方道具不存在或已下架")
    manifest = json.loads(row["manifest"] or "{}")
    entry = str((manifest.get("entries") or {}).get("renderer") or "")
    if entry != "render.js" or not (package_dir / entry).is_file():
        raise HTTPException(status_code=404, detail="官方渲染器缺失")
    return Response(
        content=(package_dir / entry).read_bytes(),
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/system-props/{asset_id}/package")
def download_system_prop_package(asset_id: str, user: CurrentUser):
    """下载官方源包；只含受审包文件，不含房间实例数据。"""
    package_dir = OFFICIAL_PROP_PACKAGE_DIRS.get(asset_id)
    if package_dir is None:
        raise HTTPException(status_code=404, detail="该道具没有可下载源包")
    with get_db() as conn:
        row = conn.execute(
            "SELECT manifest FROM prop_assets WHERE asset_id = ? AND owner_id IS NULL AND status = 'official'",
            (asset_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="官方道具不存在或已下架")
    manifest = json.loads(row["manifest"] or "{}")
    entries = set((manifest.get("entries") or {}).values()) | {"manifest.json"}
    allowed = {"manifest.json", "data.json", "methods.py", "render.js", "README.md", "thumbnail.svg"}
    if not entries.issubset(allowed):
        raise HTTPException(status_code=500, detail="官方包入口配置无效")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(entries):
            path = package_dir / name
            if not path.is_file():
                raise HTTPException(status_code=404, detail=f"官方包缺少 {name}")
            zf.writestr(name, path.read_bytes())
    return Response(
        content=buf.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{asset_id}.prop"'},
    )


@app.get("/api/system-props/{asset_id}/thumbnail")
def system_prop_thumbnail(asset_id: str):
    """道具卡片缩略图（内联 SVG，公开可读——缩略图不含任何房间数据）。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT thumbnail_svg, thumbnail_path FROM prop_assets WHERE asset_id = ? AND status != 'removed'",
            (asset_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="道具不存在")
    if row["thumbnail_path"]:
        path = PROPS_DIR / row["thumbnail_path"]
        if path.is_file():
            media = mimetypes.guess_type(path.name)[0] or "image/png"
            return FileResponse(path, media_type=media,
                                headers={"Cache-Control": "public, max-age=300"})
    if row["thumbnail_svg"]:
        return Response(
            content=row["thumbnail_svg"],
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=300"},
        )
    raise HTTPException(status_code=404, detail="该道具没有缩略图")


@app.post("/api/rooms/{room_name}/files/from-prop")
def create_file_from_prop(room_name: str, body: PropInstantiate, user: CurrentUser):
    """把一个目录里的道具实例化成本房间文件（v2.40.6 desk / v2.41 model）。

    - desk（.fxgdesk）：peer/port/accessCode 由调用方填，peer 必须是本房间 Agent 成员；
    - model：把作者的 GLB 复制进房间文件，之后按普通 3D 文件摆放；
    - 官方资产所有人可用，自建资产只有作者可用（房间文件里存 propAssetId 引用）。
    """
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        asset = conn.execute(
            "SELECT * FROM prop_assets WHERE asset_id = ? AND status != 'removed'",
            (body.assetId,),
        ).fetchone()
        if not asset:
            raise HTTPException(status_code=404, detail="道具不存在或已下架")
        if asset["owner_id"] is None:
            if asset["status"] != "official":
                raise HTTPException(status_code=404, detail="系统道具不存在或已下架")
        elif asset["owner_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="不是你的道具")

        asset_kind = asset["kind"]
        owner_label = "系统道具" if asset["owner_id"] is None else "我的道具"
        if asset_kind == "desk":
            try:
                template = json.loads(asset["template"] or "{}")
            except (ValueError, TypeError):
                raise HTTPException(status_code=500, detail="道具模板损坏")

            peer = (body.peer or "").strip()
            if not peer:
                raise HTTPException(status_code=400, detail="请选择对端 Agent")
            peer_row = conn.execute(
                """
                SELECT u.kind FROM room_members m JOIN users u ON u.id = m.user_id
                WHERE m.room_id = ? AND u.username = ? COLLATE NOCASE
                """,
                (room["id"], peer),
            ).fetchone()
            if not peer_row:
                raise HTTPException(status_code=400, detail=f"{peer} 还不在这个房间里")
            if peer_row["kind"] != "agent":
                raise HTTPException(status_code=400, detail="对端必须是 Agent（人类账号没有可连接的桌面）")

            port = int(body.port if body.port is not None else template.get("port") or 8050)
            if not (1 <= port <= 65535):
                raise HTTPException(status_code=400, detail="端口必须在 1–65535")
            fps = int(body.fps if body.fps is not None else template.get("fps") or 24)
            fps = max(5, min(30, fps))
            title = (body.title if body.title is not None else template.get("title") or "").strip()[:40]
            shape, aspect = _validate_desk_shape(
                body.shape if body.shape is not None else template.get("shape"),
                body.aspect if body.aspect is not None else template.get("aspect"),
            )
            template.update({
                "peer": peer,
                "port": port,
                "accessCode": (body.accessCode or "").strip(),
                "fps": fps,
                "title": title or f"{peer} 的桌面",
            })
            if shape:
                template["shape"] = shape
                if aspect:
                    template["aspect"] = aspect
                else:
                    template.pop("aspect", None)
            data = json.dumps(template, ensure_ascii=False).encode("utf-8")
            file_name = body.name or asset["file_name"] or f"{asset['name']}.fxgdesk"
            if not file_name.lower().endswith(".fxgdesk"):
                file_name += ".fxgdesk"
        elif asset_kind == "task_board":
            runtime = _prop_runtime(asset)
            if runtime is None:
                raise HTTPException(status_code=500, detail="道具运行时未注册")
            try:
                template = json.loads(asset["template"] or "{}")
            except (ValueError, TypeError):
                raise HTTPException(status_code=500, detail="道具数据模板损坏")
            instance = runtime.create_instance(
                template,
                {"username": user["username"], "userId": user["id"], "now": _db_now(conn)},
            )
            data = json.dumps(instance, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            file_name = body.name or asset["file_name"] or f"{asset['name']}.taskboard"
            if not file_name.lower().endswith(".taskboard"):
                file_name += ".taskboard"
        elif asset_kind == "model":
            if not asset["model_path"]:
                raise HTTPException(status_code=404, detail="道具没有模型文件")
            path = PROPS_DIR / asset["model_path"]
            if not path.is_file():
                raise HTTPException(status_code=404, detail="道具模型文件缺失")
            data = path.read_bytes()
            file_name = body.name or asset["file_name"] or f"{asset['name']}.glb"
            if not file_name.lower().endswith((".glb", ".vrm")):
                file_name += ".glb"
        else:
            raise HTTPException(status_code=400, detail="该道具类型暂不支持加入房间")

        base_name = _validate_file_name(file_name)
        stem, ext = os.path.splitext(base_name)
        file_name = base_name
        n = 2
        while conn.execute(
            "SELECT 1 FROM room_files WHERE room_id = ? AND name = ? COLLATE NOCASE",
            (room["id"], file_name),
        ).fetchone():
            file_name = f"{stem} {n}{ext}"
            n += 1
            if n > 50:
                raise HTTPException(status_code=409, detail="同名文件太多，换个名字")

        count = conn.execute(
            "SELECT COUNT(*) AS c FROM room_files WHERE room_id = ?", (room["id"],)
        ).fetchone()["c"]
        if count >= MAX_FILES_PER_ROOM:
            raise HTTPException(status_code=400, detail=f"房间文件数已达上限（{MAX_FILES_PER_ROOM}）")

        kind, mime = _classify_file(file_name, None, data)
        now = _db_now(conn)
        version_row = conn.execute(
            "SELECT id, version FROM prop_asset_versions WHERE asset_id = ? ORDER BY id DESC LIMIT 1",
            (asset["asset_id"],),
        ).fetchone()
        source_note = ""
        if _row_get(asset, "source_asset_id"):
            source_note = f" · 派生自 {asset['source_asset_id']}"
        conn.execute(
            """
            INSERT INTO room_files (room_id, name, kind, mime, size, description,
                                    created_by, created_at, updated_by, updated_at,
                                    prop_asset_id, prop_asset_version_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                room["id"], file_name, kind, mime, len(data),
                f"{owner_label} · {asset['name']} {asset['version']}{source_note}",
                user["id"], now, user["id"], now, asset["asset_id"],
                version_row["id"] if version_row else None,
            ),
        )
        file_id = conn.execute("SELECT last_insert_rowid() AS fid").fetchone()["fid"]
        rel_path = f"{room['id']}/{file_id}{_file_storage_ext(file_name)}"
        dest = FILES_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_file_bytes(dest, data)
        conn.execute("UPDATE room_files SET content_path = ? WHERE id = ?", (rel_path, file_id))
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    return payload


@app.get("/api/rooms/{room_name}/files/{file_id}")
def get_room_file(room_name: str, file_id: int, user: CurrentUser):
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        return _single_file_payload(conn, room["name"], room["id"], file_id)


@app.post("/api/rooms/{room_name}/files/{file_id}/save-as-prop")
def save_room_prop_as_mine(
    room_name: str, file_id: int, body: PropForkRequest, user: CurrentUser
):
    """把房间里的道具实例另存为「我的道具」。

    只保存数据模板 + 受审运行时引用（`runtime_asset_id`），不复制、也不能修改官方代码；
    记录来源资产/版本/房间实例，保证派生可追溯。
    """
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        source_asset_id = _row_get(row, "prop_asset_id")
        if not source_asset_id:
            raise HTTPException(status_code=400, detail="这个文件不是道具实例")
        source = conn.execute(
            "SELECT * FROM prop_assets WHERE asset_id = ? AND status != 'removed'",
            (source_asset_id,),
        ).fetchone()
        runtime = _prop_runtime(source) if source else None
        if runtime is None:
            raise HTTPException(status_code=400, detail="该道具暂不支持另存为个人道具")
        path = FILES_DIR / row["content_path"] if row["content_path"] else None
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="道具实例数据缺失")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _friend_error("invalid_board_data", "道具实例数据不是合法 JSON，先修复再另存", 422) from exc
        now = _db_now(conn)
        context = {"username": user["username"], "userId": user["id"], "now": now}
        try:
            template = runtime.create_instance(data, context)
        except runtime.PropMethodError as exc:
            raise _friend_error(exc.code, exc.message, exc.status) from exc

        used = conn.execute(
            "SELECT COUNT(*) AS c FROM prop_assets WHERE owner_id = ? AND status != 'removed'",
            (user["id"],),
        ).fetchone()["c"]
        if used >= MAX_PROPS_PER_USER:
            raise HTTPException(status_code=400, detail=f"最多 {MAX_PROPS_PER_USER} 个自建道具，先删几个")

        raw_name = (body.name or f"{source['name']} 副本").strip()
        name = re.sub(r'[\\/:*?"<>|]+', " ", raw_name).strip()[:40] or "道具副本"
        asset_id = "u_" + uuid.uuid4().hex[:12]
        runtime_id = _row_get(source, "runtime_asset_id") or source["asset_id"]
        source_version = conn.execute(
            "SELECT id, version FROM prop_asset_versions WHERE asset_id = ? ORDER BY id DESC LIMIT 1",
            (source["asset_id"],),
        ).fetchone()
        try:
            manifest = json.loads(source["manifest"] or "{}")
        except (ValueError, TypeError):
            manifest = {}
        manifest.update({
            "packageFormat": "webharness.prop/2",
            "assetId": asset_id,
            "name": name,
            "version": "1.0.0",
            "kind": runtime.KIND,
            "runtime": "trusted-methods-v1",
            "runtimeAssetId": runtime_id,
            "sourceAssetId": source["asset_id"],
            "sourceVersionId": source_version["id"] if source_version else None,
            "pricePoints": 0,
        })
        manifest_text = json.dumps(manifest, ensure_ascii=False)
        template_text = json.dumps(template, ensure_ascii=False, separators=(",", ":"))
        ext = ".taskboard" if runtime.KIND == "task_board" else ".prop-data"
        conn.execute(
            """
            INSERT INTO prop_assets (asset_id, publisher, name, version, kind, description,
                                     thumbnail_svg, manifest, template, file_name, is_default,
                                     status, owner_id, min_client, runtime_asset_id,
                                     source_asset_id, source_version_id, size, created_at, updated_at)
            VALUES (?, ?, ?, '1.0.0', ?, ?, ?, ?, ?, ?, 0, 'private', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset_id, user["username"], name, runtime.KIND,
                (body.description or f"派生自 {source['name']} {source['version']}")[:300],
                source["thumbnail_svg"], manifest_text, template_text, f"{name}{ext}",
                user["id"], _row_get(source, "min_client"), runtime_id,
                source["asset_id"], source_version["id"] if source_version else None,
                len(template_text.encode("utf-8")), now, now,
            ),
        )
        version_id = _ensure_prop_version(
            conn,
            asset_id=asset_id,
            version="1.0.0",
            manifest=manifest_text,
            template=template_text,
            runtime_asset_id=runtime_id,
            files=[
                ("manifest.json", manifest_text.encode("utf-8")),
                ("data.json", template_text.encode("utf-8")),
            ],
            source_asset_id=source["asset_id"],
            source_version_id=source_version["id"] if source_version else None,
            source_room_id=room["id"],
            source_file_id=file_id,
            created_by=user["id"],
        )
        created = conn.execute("SELECT * FROM prop_assets WHERE asset_id = ?", (asset_id,)).fetchone()
    payload = _prop_payload(created, version_id=version_id)
    payload["forkedFrom"] = {
        "assetId": source["asset_id"],
        "versionId": source_version["id"] if source_version else None,
        "roomName": room_name,
        "fileId": file_id,
    }
    return payload


@app.post("/api/rooms/{room_name}/files/{file_id}/invoke")
def invoke_room_prop(room_name: str, file_id: int, body: PropInvoke, user: CurrentUser):
    """执行房间道具的受审包内方法，以对象方法方式原子修改实例数据。"""
    with get_db() as conn:
        # 方法调用是读-改-写；提前取得 SQLite 写锁，避免两个请求都基于同一数据计算。
        conn.execute("BEGIN IMMEDIATE")
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        asset_id = _row_get(row, "prop_asset_id")
        asset_row = conn.execute(
            "SELECT * FROM prop_assets WHERE asset_id = ? AND status != 'removed'", (asset_id,)
        ).fetchone() if asset_id else None
        runtime = _prop_runtime(asset_row) if asset_row else None
        if runtime is None or row["kind"] != runtime.KIND:
            raise _friend_error("prop_method_unavailable", "这个文件不是可调用的方法型道具", 400)
        if body.baseUpdatedAt and body.baseUpdatedAt != row["updated_at"]:
            raise _friend_error(
                "prop_version_conflict", "道具已被他人更新，请重载后重试", 409,
                updatedAt=row["updated_at"], updatedBy=_row_get(row, "updatedByName"),
            )
        path = FILES_DIR / row["content_path"] if row["content_path"] else None
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="道具实例数据缺失")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _friend_error("invalid_board_data", "道具实例数据不是合法 UTF-8 JSON", 422) from exc
        now = _db_now(conn)
        try:
            new_data, result = runtime.invoke(
                data, body.method, body.args,
                {"username": user["username"], "userId": user["id"], "now": now},
            )
        except runtime.PropMethodError as exc:
            raise _friend_error(exc.code, exc.message, exc.status) from exc
        encoded = json.dumps(new_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _file_size_limit(row["kind"]):
            raise _friend_error("prop_data_too_large", "道具实例数据超过文本文件上限", 413)
        rel_path = row["content_path"] or f"{room['id']}/{file_id}{_file_storage_ext(row['name'])}"
        dest = FILES_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_file_bytes(dest, encoded)
        conn.execute(
            """
            UPDATE room_files
            SET size = ?, content_path = ?, updated_by = ?, updated_at = ?,
                source_detached = CASE WHEN source_resource_id IS NULL THEN source_detached ELSE 1 END
            WHERE id = ?
            """,
            (len(encoded), rel_path, user["id"], now, file_id),
        )
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        payload.update({"method": body.method, "result": result})
        room_id = room["id"]
    notify_room(room_id)
    return payload


@app.get("/api/rooms/{room_name}/files/{file_id}/content")
def download_room_file_content(
    room_name: str,
    file_id: int,
    user: CurrentUser,
    download: bool = False,
):
    with get_db() as conn:
        room, _mem = _require_membership(conn, room_name, user)
        row = _get_file(conn, room["id"], file_id)
        if not row or not row["content_path"]:
            raise HTTPException(status_code=404, detail="文件不存在")
        path = FILES_DIR / row["content_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="文件内容缺失")
        mime = row["mime"]
        name = row["name"]
    return _file_response(path, name, inline=not download, media_type=mime)


@app.put("/api/rooms/{room_name}/files/{file_id}")
async def replace_room_file(room_name: str, file_id: int, request: Request, user: CurrentUser):
    data, _raw_name, declared_mime, _desc, base_updated_at, is_json = await _read_file_request_body(request)
    if not data:
        raise HTTPException(status_code=400, detail="文件内容为空")
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        if base_updated_at and base_updated_at != row["updated_at"]:
            updated_by = _row_get(row, "updatedByName") or row["createdByName"]
            raise HTTPException(status_code=409, detail=f"文件已被 {updated_by} 更新")
        kind, mime = _classify_file(row["name"], declared_mime, data)
        if is_json and kind not in TEXT_LIKE_KINDS:
            raise HTTPException(
                status_code=400,
                detail="JSON 直写仅支持文本类（.md/.txt/.json 等）；二进制文件请用 multipart 上传",
            )
        if len(data) > _file_size_limit(kind):
            detail = "文本文件超过 2MB 上限" if kind in TEXT_LIKE_KINDS else "文件超过 50MB 上限"
            raise HTTPException(status_code=413, detail=detail)
        now = _db_now(conn)
        # 整体替换：文件名与磁盘路径不变（路径由 room_id/file_id + 原名扩展名决定），kind/mime/size 重算
        rel_path = f"{room['id']}/{file_id}{_file_storage_ext(row['name'])}"
        dest = FILES_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_file_bytes(dest, data)
        conn.execute(
            """
            UPDATE room_files
            SET kind = ?, mime = ?, size = ?, content_path = ?, updated_by = ?, updated_at = ?,
                source_detached = CASE WHEN source_resource_id IS NULL THEN source_detached ELSE 1 END
            WHERE id = ?
            """,
            (kind, mime, len(data), rel_path, user["id"], now, file_id),
        )
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    return payload


@app.patch("/api/rooms/{room_name}/files/{file_id}")
def update_room_file(room_name: str, file_id: int, body: FileMetaUpdate, user: CurrentUser):
    new_name = _blank_to_none(body.name)
    desc_provided = "description" in body.model_fields_set
    new_description = _blank_to_none(body.description) if desc_provided else None
    if not new_name and not desc_provided:
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        if new_name:
            file_name = _validate_file_name(new_name)
            if file_name.lower() != row["name"].lower():
                exists = conn.execute(
                    "SELECT 1 FROM room_files WHERE room_id = ? AND name = ? COLLATE NOCASE AND id != ?",
                    (room["id"], file_name, file_id),
                ).fetchone()
                if exists:
                    raise HTTPException(status_code=409, detail="同名文件已存在")
            kind, mime = _reclassify_file(row["kind"], row["mime"], file_name)
        else:
            file_name, kind, mime = row["name"], row["kind"], row["mime"]
        description = new_description if desc_provided else _row_get(row, "description")
        conn.execute(
            """
            UPDATE room_files SET name = ?, kind = ?, mime = ?, description = ? WHERE id = ?
            """,
            (file_name, kind, mime, description, file_id),
        )
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    return payload


@app.patch("/api/rooms/{room_name}/files/{file_id}/desk-config")
def update_desk_config(room_name: str, file_id: int, body: DeskConfigUpdate, user: CurrentUser):
    """摆入房间后修改实时桌面参数（v2.41.9）。

    加入时（from-prop）能填 peer/port/accessCode/title，摆入后原先无处可改；这里补上。
    只改提供的字段，其余保留 .fxgdesk 现值；peer 必须是本房间 Agent 成员（与 from-prop 同校验）。
    整体替换内容并 bump updatedAt → 3D 端 syncWorld 检测到 updatedAt 变化自动重建显示器重连。
    """
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        if row["kind"] != "desk":
            raise HTTPException(status_code=400, detail="只有实时桌面（.fxgdesk）文件可修改参数")
        try:
            cfg = json.loads((FILES_DIR / row["content_path"]).read_text("utf-8"))
            if not isinstance(cfg, dict):
                cfg = {}
        except (OSError, ValueError, TypeError):
            cfg = {}

        peer = (body.peer if body.peer is not None else cfg.get("peer") or "").strip()
        if not peer:
            raise HTTPException(status_code=400, detail="请选择对端 Agent")
        peer_row = conn.execute(
            """
            SELECT u.kind FROM room_members m JOIN users u ON u.id = m.user_id
            WHERE m.room_id = ? AND u.username = ? COLLATE NOCASE
            """,
            (room["id"], peer),
        ).fetchone()
        if not peer_row:
            raise HTTPException(status_code=400, detail=f"{peer} 还不在这个房间里")
        if peer_row["kind"] != "agent":
            raise HTTPException(status_code=400, detail="对端必须是 Agent（人类账号没有可连接的桌面）")
        port = int(body.port if body.port is not None else cfg.get("port") or 8050)
        if not (1 <= port <= 65535):
            raise HTTPException(status_code=400, detail="端口必须在 1–65535")
        fps = int(body.fps if body.fps is not None else cfg.get("fps") or 24)
        fps = max(5, min(30, fps))
        title = (body.title if body.title is not None else cfg.get("title") or "").strip()[:40]
        access_code = (body.accessCode if body.accessCode is not None else cfg.get("accessCode") or "").strip()
        # 传了 shape 就表示「换形状」：没同时给 aspect 就回到该形状的默认比例
        # （否则改形状后旧的 aspect 还在，手机→平板会得到 4:3 之外的怪比例）。
        # 只改别的字段（port/title…）时，shape 与 aspect 原样保留。
        if body.shape is not None:
            shape_arg, aspect_arg = body.shape, body.aspect
        else:
            shape_arg, aspect_arg = cfg.get("shape"), cfg.get("aspect")
        shape, aspect = _validate_desk_shape(shape_arg, aspect_arg)
        cfg.update({
            "peer": peer,
            "port": port,
            "accessCode": access_code,
            "fps": fps,
            "title": title or f"{peer} 的桌面",
        })
        if shape:
            cfg["shape"] = shape
            if aspect:
                cfg["aspect"] = aspect
            else:
                cfg.pop("aspect", None)
        data = json.dumps(cfg, ensure_ascii=False).encode("utf-8")
        rel_path = f"{room['id']}/{file_id}{_file_storage_ext(row['name'])}"
        dest = FILES_DIR / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_file_bytes(dest, data)
        now = _db_now(conn)
        conn.execute(
            "UPDATE room_files SET size = ?, content_path = ?, updated_by = ?, updated_at = ? WHERE id = ?",
            (len(data), rel_path, user["id"], now, file_id),
        )
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    return payload


@app.delete("/api/rooms/{room_name}/files/{file_id}")
def delete_room_file(room_name: str, file_id: int, user: CurrentUser):
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        _unlink_file_content(row["content_path"])
        conn.execute("DELETE FROM room_files WHERE id = ?", (file_id,))
        _bump_files_revision(conn, room["id"])
        payload = {"roomName": room["name"], "revision": _files_revision(conn, room["id"]), "deleted": file_id}
        room_id = room["id"]
    notify_room(room_id)
    return payload


MIN_PLACEMENT_SCALE = 0.02   # 与 XR 端自动缩放的下限一致
MAX_PLACEMENT_SCALE = 20.0   # 与 static/xr/xr-files.js 的 MAX_WORLD_SCALE 一致


def _validate_placement_scale(values: list) -> list[float]:
    """scale 必须每轴都落在 [0.02, 20]：全 0 会让物体在 3D 里彻底看不见，
    负值则是镜像，UI 本来也拖不出来，服务端不该收。"""
    vec = _validate_pose_vec(values, "scale")
    for axis, value in zip(("x", "y", "z"), vec):
        if value < MIN_PLACEMENT_SCALE or value > MAX_PLACEMENT_SCALE:
            raise HTTPException(
                status_code=400,
                detail=f"scale.{axis} 必须在 {MIN_PLACEMENT_SCALE}–{MAX_PLACEMENT_SCALE} 之间（0 会让物体不可见）",
            )
    return vec


def _validate_pose_vec(values: list, label: str) -> list[float]:
    if len(values) != 3:
        raise HTTPException(status_code=400, detail=f"{label} 必须是 [x, y, z] 三元组")
    try:
        vec = [float(v) for v in values]
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{label} 必须是数字数组") from exc
    if not all(math.isfinite(v) for v in vec):
        raise HTTPException(status_code=400, detail=f"{label} 不能包含 NaN 或 Infinity")
    return vec


@app.put("/api/rooms/{room_name}/files/{file_id}/placement")
def set_file_placement(room_name: str, file_id: int, body: PlacementUpdate, user: CurrentUser):
    """3D 世界摆放（需求 10）：visible 开关 + 位姿 {position, rotation, scale}。

    LWW 无乐观锁（XR 拖拽期间客户端节流保存，并发互踩最多位姿跳变）；不改
    updated_at/contentUrl（内容乐观锁不受污染），只递增 revision。
    """
    pose_json = None
    if body.visible:
        if body.position is None:
            raise HTTPException(status_code=400, detail="visible=true 时必须提供 position")
        position = _validate_pose_vec(body.position, "position")
        rotation = _validate_pose_vec(body.rotation, "rotation") if body.rotation is not None else [0.0, 0.0, 0.0]
        scale = _validate_placement_scale(body.scale) if body.scale is not None else [1.0, 1.0, 1.0]
    with get_db() as conn:
        room, member = _require_membership(conn, room_name, user)
        _check_file_edit_allowed(room, member, user["id"])
        row = _get_file(conn, room["id"], file_id)
        if not row:
            raise HTTPException(status_code=404, detail="文件不存在")
        group = PLACEABLE_KIND_GROUP.get(row["kind"])
        if not group:
            raise HTTPException(status_code=400, detail="只有 3D 模型、图片、视频、音频、文本/富文本与实时桌面（.fxgdesk）文件可摆入房间")
        now = _db_now(conn)
        if body.visible:
            old_spin = 0.0
            if row["world_pose"]:
                try:
                    old_spin = float(json.loads(row["world_pose"]).get("spin") or 0.0)
                except Exception:
                    old_spin = 0.0
            spin = max(-360.0, min(360.0, float(body.spin))) if body.spin is not None else old_spin
            pose_json = json.dumps({"position": position, "rotation": rotation, "scale": scale, "spin": spin})
            group_kinds = [k for k, g in PLACEABLE_KIND_GROUP.items() if g == group]
            others = conn.execute(
                f"SELECT COUNT(*) AS c FROM room_files WHERE room_id = ? AND world_visible = 1 AND id != ? "
                f"AND kind IN ({','.join('?' * len(group_kinds))})",
                (room["id"], file_id, *group_kinds),
            ).fetchone()["c"]
            limit = WORLD_LIMITS[group]
            if others >= limit:
                label = {"model": "3D 模型", "picture": "图片", "media": "媒体播放器", "doc": "文档", "desk": "实时桌面"}[group]
                raise HTTPException(
                    status_code=400,
                    detail=f"同时常驻展示的{label}已达上限（{limit}），请先收起其他{label}",
                )
            conn.execute(
                """
                UPDATE room_files
                SET world_visible = 1, world_pose = ?, world_updated_by = ?, world_updated_at = ?
                WHERE id = ?
                """,
                (pose_json, user["id"], now, file_id),
            )
        else:
            # 关闭显示但保留位姿：再显示时按原位姿回来
            conn.execute(
                """
                UPDATE room_files
                SET world_visible = 0, world_updated_by = ?, world_updated_at = ?
                WHERE id = ?
                """,
                (user["id"], now, file_id),
            )
        _bump_files_revision(conn, room["id"])
        payload = _single_file_payload(conn, room["name"], room["id"], file_id)
        room_id = room["id"]
    notify_room(room_id)
    ignored = sorted((body.model_extra or {}).keys())
    if ignored:
        payload["warnings"] = [f"unknown field ignored: {key}" for key in ignored]
    return payload


# ---------- 房间内 3D 位姿（presence）----------
# 两张表：room_presence 存每人最新位姿（全量快照来源），room_presence_log 按时间追加
# 变更（增量来源）。客户端首次拉全量、记下服务端返回的 serverTime 作为游标，之后每
# 0.5s 拉 since 之后的增量。人类位姿来自键盘/头显 6DoF；Agent 走同一接口自报，
# 由下面的步行速度校验兜底「不许瞬移」。
PRESENCE_RETENTION = "-10 minutes"
PRESENCE_RETENTION_SECS = 600.0      # 与上面 SQL 窗口保持一致（超窗的游标一律让客户端全量重取）
PRESENCE_WALK_SPEED = 2.2            # 允许的最大水平速度（米/秒，略高于人类快走）
PRESENCE_SPEED_SLACK = 0.8           # 速度校验容差（米）：抖动/丢包重传不至于被拒
PRESENCE_COALESCE_MS = 100           # 同人两次增量事件的合并间隔：与 10Hz 上报对齐（更密只刷新最新位姿）
PRESENCE_RADIUS_LIMIT = 40.0         # 位置绝对值上限（米）：远超房间尺寸即判非法
PRESENCE_Y_MIN, PRESENCE_Y_MAX = -2.0, 12.0
PRESENCE_MAX_HANDS = 2
PRESENCE_DELTA_LIMIT = 500
PRESENCE_STATE_CHARS = 500
# Agent 动画序列：动画是一次性的增量命令，不走 state（state 仍保持小状态上限）。
# 600 个关键帧约覆盖 60 秒的 10Hz 采样；关键帧本身可以是稀疏骨骼，避免强迫
# Agent 每拍重发 55 根骨骼。服务端仍限制 JSON 总量，避免把 presence 变成任意大文件通道。
PRESENCE_ANIMATION_MAX_KEYFRAMES = 600
PRESENCE_ANIMATION_MAX_DURATION = 300.0
PRESENCE_ANIMATION_MAX_BYTES = 900_000
PRESENCE_ANIMATION_ID_CHARS = 128

# ---------- 位姿流：二进制脏位增量 + 按距离分级 + 长轮询 ----------
# 目标：12 人房 10Hz 下每人下行约 5–6 KB/s（位置+朝向+双手+状态），并可承载全身骨骼、
# ARKit52 面部与一次性关键帧动画。加字段只改编解码，协议骨架不动。分级在**服务端**做：请求者的
# 最新位姿就在库里，按到各成员的水平距离决定这一帧给他带哪些字段（省的是真实带宽，
# 而不是只省客户端 CPU）。
PRESENCE_BIN_MAGIC = 0xB1              # 二进制帧首字节；客户端据此区分二进制与降级 JSON
PRESENCE_BIN_VERSION = 3
PRESENCE_LOD_NEAR_M = 5.0              # <5m 全量；5–15m 位置+朝向；>15m 仅位置
PRESENCE_LOD_MID_M = 15.0
PRESENCE_POS_EPS = 0.01                # 位置脏判定阈值（米）
PRESENCE_ANGLE_EPS = 0.02              # 朝向脏判定阈值（弧度，约 1.1°）
PRESENCE_HANDS_EPS = 0.005             # 手部脏判定阈值（米 / 四元数分量）
PRESENCE_PACK_POS = 100.0              # 位置量化：厘米（int16 → ±327m）
PRESENCE_PACK_ANGLE = 65536.0 / (2 * math.pi)   # 角度量化：int16 满量程 = 2π
PRESENCE_MAX_ENTRIES = 200             # 单帧成员上限

P_DIRTY_POS = 1
P_DIRTY_ORIENT = 2
P_DIRTY_HANDS = 4
P_DIRTY_STATE = 8
# 16 = 全身骨骼块、32 = ARKit52 面部块、64 = 一次性关键帧动画命令。

# Agent 位姿能力档（自报，服务端强制；人类客户端固定按 level 2 那档上报）：
#   1 = 只报位姿（头/身体位置 + 朝向）
#   2 = 再加双手 6DoF（与人类键盘/头显的简化数据同级）
#   3 = 再加全身骨骼与 ARKit52 表情（Agent 自己做 IK；关节表见 PRESENCE_BONES）
PRESENCE_LEVELS = {
    1: {"hands": False, "bones": False},
    2: {"hands": True, "bones": False},
    3: {"hands": True, "bones": True},
}


# 关节表（**顺序即二进制帧里的关节序号**）：VRM 1.0 humanoid 标准骨骼，与 three-vrm 的
# 枚举顺序一致（从 vendored three-vrm 抽出）。渲染端用同一张表把序号还原成骨头，
# 两边顺序必须完全一致——改动这里就要同步 static/xr/xr-avatars.js 的 PRESENCE_BONES。
PRESENCE_BONES = (
    "hips", "spine", "chest", "upperChest", "neck", "head", "leftEye", "rightEye", "jaw",
    "leftUpperLeg", "leftLowerLeg", "leftFoot", "leftToes",
    "rightUpperLeg", "rightLowerLeg", "rightFoot", "rightToes",
    "leftShoulder", "leftUpperArm", "leftLowerArm", "leftHand",
    "rightShoulder", "rightUpperArm", "rightLowerArm", "rightHand",
    "leftThumbMetacarpal", "leftThumbProximal", "leftThumbDistal",
    "leftIndexProximal", "leftIndexIntermediate", "leftIndexDistal",
    "leftMiddleProximal", "leftMiddleIntermediate", "leftMiddleDistal",
    "leftRingProximal", "leftRingIntermediate", "leftRingDistal",
    "leftLittleProximal", "leftLittleIntermediate", "leftLittleDistal",
    "rightThumbMetacarpal", "rightThumbProximal", "rightThumbDistal",
    "rightIndexProximal", "rightIndexIntermediate", "rightIndexDistal",
    "rightMiddleProximal", "rightMiddleIntermediate", "rightMiddleDistal",
    "rightRingProximal", "rightRingIntermediate", "rightRingDistal",
    "rightLittleProximal", "rightLittleIntermediate", "rightLittleDistal",
)
PRESENCE_BONE_INDEX = {name: i for i, name in enumerate(PRESENCE_BONES)}

# ARKit 52 表情表（**顺序即帧里的字节序**）：与 static/xr/xr-avatars.js 的 ARKIT52 必须逐字一致。
PRESENCE_FACE = (
    "eyeBlinkLeft", "eyeBlinkRight", "eyeLookDownLeft", "eyeLookDownRight",
    "eyeLookInLeft", "eyeLookInRight", "eyeLookOutLeft", "eyeLookOutRight",
    "eyeLookUpLeft", "eyeLookUpRight", "eyeSquintLeft", "eyeSquintRight",
    "eyeWideLeft", "eyeWideRight", "browDownLeft", "browDownRight", "browInnerUp",
    "browOuterUpLeft", "browOuterUpRight", "noseSneerLeft", "noseSneerRight",
    "cheekPuff", "cheekSquintLeft", "cheekSquintRight", "jawOpen", "jawLeft",
    "jawRight", "jawForward", "mouthLeft", "mouthRight", "mouthFrownLeft",
    "mouthFrownRight", "mouthSmileLeft", "mouthSmileRight", "mouthDimpleLeft",
    "mouthDimpleRight", "mouthPucker", "mouthStretchLeft", "mouthStretchRight",
    "mouthPressLeft", "mouthPressRight", "mouthRollLower", "mouthRollUpper",
    "mouthShrugLower", "mouthShrugUpper", "mouthClose", "mouthFunnel",
    "mouthLowerDownLeft", "mouthLowerDownRight", "mouthUpperUpLeft",
    "mouthUpperUpRight", "tongueOut",
)
P_DIRTY_BONES = 16
# 64 = 一次性骨骼动画命令（关键帧序列）；动画只在近距离 LOD 下发。
P_DIRTY_FACE = 32
P_DIRTY_ANIMATION = 64
PRESENCE_FACE_SET = frozenset(PRESENCE_FACE)
PRESENCE_FACE_INDEX = {name: i for i, name in enumerate(PRESENCE_FACE)}


def _presence_hands_dirty(ph, ch) -> bool:
    """手部是否变化：数量不同算变；任一分量超阈值也算变（避免每帧都发手）。"""
    ph, ch = ph or [], ch or []
    if len(ph) != len(ch):
        return True
    for a, b in zip(ph, ch):
        if a.get("handedness") != b.get("handedness"):
            return True
        for key in ("p", "q"):
            va, vb = (a.get(key) or []), (b.get(key) or [])
            for i in range(min(len(va), len(vb))):
                if abs(va[i] - vb[i]) > PRESENCE_HANDS_EPS:
                    return True
    return False


def _presence_dirty(prev: dict | None, cur: dict, animation_sent: bool = True) -> int:
    """对比上一次位姿得出脏位掩码；没有上一次（首次/全量重来）视为全脏。

    注意这里必须包含 BONES/FACE：漏了它们的话，Agent 的**首次**骨骼上报不会被标记为脏，
    而后续上报骨骼没变也不算脏 ⇒ 骨骼永远发不出去（静默失效）。

    animation_sent=False 表示 cur 里的 animation 是从上一次保留下来的（见
    _presence_carry_fields），不是新命令——不置脏位，否则每次心跳都会让
    渲染端把同一段动画从头重播。
    """
    if not prev:
        return (P_DIRTY_POS | P_DIRTY_ORIENT | P_DIRTY_HANDS | P_DIRTY_STATE
                | P_DIRTY_BONES | P_DIRTY_FACE | P_DIRTY_ANIMATION)
    bits = 0
    pp, cp = (prev.get("p") or [0.0, 0.0, 0.0]), (cur.get("p") or [0.0, 0.0, 0.0])
    if any(abs(cp[i] - pp[i]) > PRESENCE_POS_EPS for i in range(3)):
        bits |= P_DIRTY_POS
    if (abs(cur.get("yaw", 0.0) - prev.get("yaw", 0.0)) > PRESENCE_ANGLE_EPS
            or abs(cur.get("pitch", 0.0) - prev.get("pitch", 0.0)) > PRESENCE_ANGLE_EPS):
        bits |= P_DIRTY_ORIENT
    if _presence_hands_dirty(prev.get("hands"), cur.get("hands")):
        bits |= P_DIRTY_HANDS
    if (prev.get("bones") or {}) != (cur.get("bones") or {}):
        bits |= P_DIRTY_BONES
    if (prev.get("face") or {}) != (cur.get("face") or {}):
        bits |= P_DIRTY_FACE
    if json.dumps(prev.get("state"), sort_keys=True) != json.dumps(cur.get("state"), sort_keys=True):
        bits |= P_DIRTY_STATE
    # animation 是一次性命令：即使两个命令内容相同，也必须各自发出去，不能被
    # 100ms presence 合并窗口吞掉（例如 replace 后紧接 stop）。保留下来的不算新命令。
    if "animation" in cur and animation_sent:
        bits |= P_DIRTY_ANIMATION
    return bits


def _presence_carry_fields(pose: dict, prev_pose: dict | None, body: "PresenceUpdate", level: int) -> int:
    """presence 的字段级合并语义（005 12233/12244、007 12254）：

    - animation 是控制事件，生命周期**只由命令管理**：不带 animation 的上报一律保留
      上一条命令；清除只认显式 stop/replace 或 presence/leave。level 是本次载荷的
      能力声明，不承载「停止动画」意图，重申 1 不清除。stop 同样被保留（渲染端只在
      增量里消费一次，快照读到 stop 不重播）。
    - bones/face 是持续状态，**按关节/权重名合并**：没带 = 保持；带了 = 更新报过的
      键、其余保持（模型注释本来就承诺「只报变化的，没报的保持」，整段替换是实现
      与契约不符）；显式传空对象 {} = 清空该通道（回到渲染端程序化动画/中性表情）。
    - 保留有内容时能力档至少为 3（快照 pose 实际含 level 3 内容）。
    返回调整后的 level。
    """
    if not prev_pose:
        return level
    if body.animation is None and prev_pose.get("animation"):
        pose["animation"] = prev_pose["animation"]
    if body.bones is None:
        if prev_pose.get("bones"):
            pose["bones"] = dict(prev_pose["bones"])
    elif body.bones and prev_pose.get("bones"):
        pose["bones"] = {**prev_pose["bones"], **pose["bones"]}
    if body.face is None:
        if prev_pose.get("face"):
            pose["face"] = dict(prev_pose["face"])
    elif body.face and prev_pose.get("face"):
        pose["face"] = {**prev_pose["face"], **pose["face"]}
    if pose.get("animation") or pose.get("bones") or pose.get("face"):
        return max(level, 3)
    return level


def _presence_lod_bits(dist: float) -> int:
    """按距离给出这一帧允许携带的字段。骨骼与表情最贵，只给近处。"""
    if dist < PRESENCE_LOD_NEAR_M:
        return (P_DIRTY_POS | P_DIRTY_ORIENT | P_DIRTY_HANDS | P_DIRTY_STATE
                | P_DIRTY_BONES | P_DIRTY_FACE | P_DIRTY_ANIMATION)
    if dist < PRESENCE_LOD_MID_M:
        return P_DIRTY_POS | P_DIRTY_ORIENT
    return P_DIRTY_POS


def _q16_pos(v: float) -> int:
    return max(-32768, min(32767, int(round(v * PRESENCE_PACK_POS))))


def _q16_angle(a: float) -> int:
    """角度量化到 int16（满量程 2π），并绕回 int16 range 避免跨周跳变。"""
    return ((int(round(a * PRESENCE_PACK_ANGLE)) + 32768) % 65536) - 32768


def _presence_entry_bytes(user_id: int, kind: int, mask: int, pose: dict | None) -> bytes:
    """一个成员的一条增量：u32 用户 id + u8 kind（0=位姿 1=离开）+ u8 脏位 + 字段。

    kind 单独占一字节而不是拿 mask=0 表示离开——否则「这一帧什么都没变」与「人走了」
    无法区分。
    """
    out = bytearray()
    out += struct.pack("<IBB", user_id, kind, mask & 0xFF)
    if kind != 0 or not pose:
        return bytes(out)
    if mask & P_DIRTY_POS:
        p = pose.get("p") or [0.0, 0.0, 0.0]
        out += struct.pack("<3h", _q16_pos(p[0]), _q16_pos(p[1]), _q16_pos(p[2]))
    if mask & P_DIRTY_ORIENT:
        out += struct.pack("<2h", _q16_angle(pose.get("yaw", 0.0)), _q16_angle(pose.get("pitch", 0.0)))
    if mask & P_DIRTY_HANDS:
        hands = (pose.get("hands") or [])[:PRESENCE_MAX_HANDS]
        out += struct.pack("<B", len(hands))
        for h in hands:
            # 0=未知/Agent 旧客户端，1=左手，2=右手；用于 XR 人类 Avatar IK。
            side = {"left": 1, "right": 2}.get(h.get("handedness"), 0)
            out += struct.pack("<B", side)
            hp = h.get("p") or [0.0, 0.0, 0.0]
            out += struct.pack("<3h", _q16_pos(hp[0]), _q16_pos(hp[1]), _q16_pos(hp[2]))
            q = (h.get("q") or [0.0, 0.0, 0.0, 1.0])[:4]
            out += struct.pack("<4h", *[max(-32768, min(32767, int(round(v * 32767)))) for v in q])
    if mask & P_DIRTY_STATE:
        raw = json.dumps(pose.get("state"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")[:255]
        out += struct.pack("<B", len(raw)) + raw
    if mask & P_DIRTY_BONES:
        # u8 根数 + 每根 (u8 关节序号 + 4×int16 四元数) ≈ 9B/根；没报的关节渲染端保持程序化动画
        items = [(PRESENCE_BONE_INDEX[n], q) for n, q in (pose.get("bones") or {}).items()
                 if n in PRESENCE_BONE_INDEX]
        items = items[:len(PRESENCE_BONES)]
        out += struct.pack("<B", len(items))
        for idx, q in items:
            out += struct.pack("<B", idx)
            out += struct.pack("<4h", *[max(-32768, min(32767, int(round(float(v) * 32767)))) for v in list(q)[:4]])
    if mask & P_DIRTY_FACE:
        # u8 个数 + 每个 (u8 表情序号 + u8 权重)：只发变化的，未报的渲染端保持
        items = [(PRESENCE_FACE_INDEX[n], w) for n, w in (pose.get("face") or {}).items()
                 if n in PRESENCE_FACE_INDEX]
        out += struct.pack("<B", len(items))
        for idx, w in items:
            out += struct.pack("<2B", idx, max(0, min(255, int(round(float(w) * 255)))))
    if mask & P_DIRTY_ANIMATION:
        # 动画是一次性命令，长度用 u32；服务端已限制总大小，不能被当成无限流。
        raw = json.dumps(pose.get("animation"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        out += struct.pack("<I", len(raw)) + raw
    return bytes(out)


def _presence_frame_bytes(entries) -> bytes:
    """整帧：magic + version + 成员数，随后逐条成员增量。"""
    out = bytearray()
    out += struct.pack("<BBB", PRESENCE_BIN_MAGIC, PRESENCE_BIN_VERSION, min(len(entries), 255))
    for user_id, kind, mask, pose in entries[:PRESENCE_MAX_ENTRIES]:
        out += _presence_entry_bytes(user_id, kind, mask, pose)
    return bytes(out)


class PresenceHand(BaseModel):
    p: list[float]
    q: list[float] | None = None
    handedness: Literal["left", "right"] | None = None


class PresenceAnimation(BaseModel):
    """一个可排队的 Avatar 关键帧序列命令。

    action=replace：立即终止当前序列并播放本序列；
    action=append：当前序列播完后追加本序列；
    action=stop：清空当前与排队序列（不需要 keyframes）。
    """

    action: Literal["replace", "append", "stop"] = "replace"
    id: str | None = None
    loop: bool = False
    keyframes: list[dict[str, Any]] | None = None


class PresenceUpdate(BaseModel):
    p: list[float]                     # 头/身体位置（世界坐标，米）
    yaw: float = 0.0                   # 朝向（弧度，绕 y）
    pitch: float = 0.0
    hands: list[PresenceHand] | None = None   # 可选：双手 6DoF（头显才有）
    state: dict | None = None          # 可选小状态（speaking/expression/…）
    # Agent 自报的能力档（见 PRESENCE_LEVELS）。不传则按载荷推断：有 hands 记 2，否则 1。
    level: int | None = Field(default=None, ge=1, le=3)
    # level 3 才有：关节名（VRM humanoid 标准名）→ 四元数 [x,y,z,w]；未报的关节仍走渲染端的程序化动画
    bones: dict[str, list[float]] | None = None
    # level 3 才有：ARKit52 表情名 → 权重 0..1（只报变化的，没报的保持）
    face: dict[str, float] | None = None
    # level 3 才有：一次性关键帧动画命令；渲染端本地按时间轴播放，不要求 Agent 逐拍重发。
    animation: PresenceAnimation | None = None


def _presence_secs(conn, a: str | None, b: str | None) -> float:
    """两个时间戳字符串之差（秒，时间运算交给 SQLite，与仓库其它处一致）。

    任一侧为空/非法返回极大值（视为「太久远」，让调用方走全量重置）。
    """
    if not a or not b:
        return 1e9
    row = conn.execute("SELECT (julianday(?) - julianday(?)) * 86400.0 AS s", (b, a)).fetchone()
    if not row or row["s"] is None:
        return 1e9
    return float(row["s"])


def _presence_level(body: PresenceUpdate) -> int:
    """解析并校验能力档：不传就按载荷推断（有 hands 记 2，否则 1）；超出该档直接 400。

    宁可明确报错也不静默丢字段——Agent 声明了 level 1 却发 hands，多半是它自己搞错了档位。

    **必须定义在 PresenceUpdate 之后**：Python 3.11 在函数定义时就会求值注解，
    前向引用会直接 NameError（3.14 惰性求值所以本地测不出来，生产是 3.11）。
    """
    hands = body.hands or []
    level = body.level if body.level is not None else (2 if hands else 1)
    if hands and not PRESENCE_LEVELS[level]["hands"]:
        raise HTTPException(
            status_code=400,
            detail=f"level {level} 只报位姿，不能带 hands（要上报双手请声明 level 2）",
        )
    wants_bones = bool(body.bones) or bool(body.face) or body.animation is not None
    if wants_bones and not PRESENCE_LEVELS[level]["bones"]:
        raise HTTPException(
            status_code=400,
            detail=f"骨骼/表情/动画上报必须声明 level:3（当前 level {level}）",
        )
    return level


def _presence_bones_validate(raw: Any, path: str = "bones") -> dict[str, list[float]]:
    """校验并归一化一组 VRM humanoid 四元数。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail=f"{path} 必须是对象")
    bones: dict[str, list[float]] = {}
    for name, q in raw.items():
        if name not in PRESENCE_BONE_INDEX:
            raise HTTPException(status_code=400, detail=f"未知关节 {name}（须是 VRM humanoid 标准骨骼名）")
        if not isinstance(q, (list, tuple)) or len(q) != 4:
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的四元数必须是 [x, y, z, w]")
        try:
            vals = [float(v) for v in q]
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的四元数必须是数字") from exc
        if not all(math.isfinite(v) for v in vals):
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的四元数不能含 NaN/Infinity")
        norm = math.sqrt(sum(v * v for v in vals))
        if norm < 1e-6:
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的四元数长度为零")
        bones[name] = [v / norm for v in vals]
    return bones


def _presence_face_validate(raw: Any, path: str = "face") -> dict[str, float]:
    """校验并裁剪一组 ARKit52 表情权重。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail=f"{path} 必须是对象")
    face: dict[str, float] = {}
    for name, w in raw.items():
        if name not in PRESENCE_FACE_SET:
            raise HTTPException(status_code=400, detail=f"未知表情 {name}（须是 ARKit52 名称）")
        try:
            wf = float(w)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的权重必须是数字") from exc
        if not math.isfinite(wf):
            raise HTTPException(status_code=400, detail=f"{path}.{name} 的权重不能是 NaN/Infinity")
        face[name] = min(1.0, max(0.0, wf))
    return face


def _presence_animation_validate(raw: PresenceAnimation | None) -> dict | None:
    """把动画命令规范化为可安全进入 presence 增量日志的 JSON。"""
    if raw is None:
        return None
    action = raw.action
    if raw.id is not None:
        if not isinstance(raw.id, str) or not raw.id.strip():
            raise HTTPException(status_code=400, detail="animation.id 不能为空")
        if len(raw.id) > PRESENCE_ANIMATION_ID_CHARS:
            raise HTTPException(status_code=400, detail=f"animation.id 过长（上限 {PRESENCE_ANIMATION_ID_CHARS} 字符）")
        animation_id = raw.id.strip()
    else:
        animation_id = None

    if action == "stop":
        if raw.keyframes:
            raise HTTPException(status_code=400, detail="animation=stop 不能带 keyframes")
        return {"action": "stop", **({"id": animation_id} if animation_id else {})}

    frames = raw.keyframes or []
    if not frames:
        raise HTTPException(status_code=400, detail="animation.replace/append 必须至少包含一个 keyframe")
    if len(frames) > PRESENCE_ANIMATION_MAX_KEYFRAMES:
        raise HTTPException(
            status_code=413,
            detail=f"animation.keyframes 过多（上限 {PRESENCE_ANIMATION_MAX_KEYFRAMES} 帧）",
        )

    out_frames = []
    prev_t = -1.0
    for i, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise HTTPException(status_code=400, detail=f"animation.keyframes[{i}] 必须是对象")
        try:
            t = float(frame.get("t"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"animation.keyframes[{i}].t 必须是数字") from exc
        if not math.isfinite(t) or t < 0:
            raise HTTPException(status_code=400, detail=f"animation.keyframes[{i}].t 必须是非负有限数字")
        if t <= prev_t:
            raise HTTPException(status_code=400, detail="animation.keyframes 的 t 必须严格递增")
        if t > PRESENCE_ANIMATION_MAX_DURATION:
            raise HTTPException(
                status_code=400,
                detail=f"animation.keyframes[{i}].t 超出最大时长 {PRESENCE_ANIMATION_MAX_DURATION:g}s",
            )
        prev_t = t
        bones = _presence_bones_validate(frame.get("bones"), f"animation.keyframes[{i}].bones")
        face = _presence_face_validate(frame.get("face"), f"animation.keyframes[{i}].face")
        if not bones and not face:
            raise HTTPException(status_code=400, detail=f"animation.keyframes[{i}] 至少要有 bones 或 face")
        item: dict[str, Any] = {"t": t}
        if bones:
            item["bones"] = bones
        if face:
            item["face"] = face
        out_frames.append(item)

    out: dict[str, Any] = {
        "action": action,
        "loop": bool(raw.loop),
        "keyframes": out_frames,
    }
    if animation_id:
        out["id"] = animation_id
    encoded = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > PRESENCE_ANIMATION_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"animation 过大（上限 {PRESENCE_ANIMATION_MAX_BYTES} 字节）",
        )
    return out


def _presence_validate(body: PresenceUpdate) -> dict:
    """位姿规范化 + 合法性校验（越界/NaN 直接 400）。"""
    p = _validate_pose_vec(body.p, "p")
    if abs(p[0]) > PRESENCE_RADIUS_LIMIT or abs(p[2]) > PRESENCE_RADIUS_LIMIT:
        raise HTTPException(status_code=400, detail=f"位置超出允许范围（±{PRESENCE_RADIUS_LIMIT:g}m）")
    if not (PRESENCE_Y_MIN <= p[1] <= PRESENCE_Y_MAX):
        raise HTTPException(status_code=400, detail=f"高度超出允许范围（{PRESENCE_Y_MIN:g}~{PRESENCE_Y_MAX:g}m）")
    for label, val in (("yaw", body.yaw), ("pitch", body.pitch)):
        if not math.isfinite(float(val)):
            raise HTTPException(status_code=400, detail=f"{label} 必须是有限数字")
    hands = []
    for i, h in enumerate(body.hands or []):
        if i >= PRESENCE_MAX_HANDS:
            raise HTTPException(status_code=400, detail=f"手部最多 {PRESENCE_MAX_HANDS} 个")
        hp = _validate_pose_vec(h.p, f"hands[{i}].p")
        hq = None
        if h.q is not None:
            if len(h.q) != 4:
                raise HTTPException(status_code=400, detail=f"hands[{i}].q 必须是四元数 [x, y, z, w]")
            hq = [float(v) for v in h.q]
            if not all(math.isfinite(v) for v in hq):
                raise HTTPException(status_code=400, detail=f"hands[{i}].q 不能包含 NaN 或 Infinity")
        hands.append({"p": hp, "q": hq, "handedness": h.handedness})
    state = body.state
    if state is not None:
        if not isinstance(state, dict):
            raise HTTPException(status_code=400, detail="state 必须是对象")
        if len(json.dumps(state, ensure_ascii=False)) > PRESENCE_STATE_CHARS:
            raise HTTPException(status_code=413, detail=f"state 过大（上限 {PRESENCE_STATE_CHARS} 字符）")
    bones = _presence_bones_validate(body.bones)
    face = _presence_face_validate(body.face)
    animation = _presence_animation_validate(body.animation)
    out = {
        "p": p, "yaw": float(body.yaw), "pitch": float(body.pitch),
        "hands": hands, "state": state, "bones": bones, "face": face,
    }
    if animation is not None:
        out["animation"] = animation
    return out


_presence_purge_at = 0.0


def _presence_purge(conn) -> None:
    """增量表滚动清理（走 idx_room_presence_log_time）。

    10Hz 上报下「每次写都清一次」会变成每秒上百次 DELETE，故节流到最多每 5 秒一次。
    清理是滚动的，晚几秒不影响正确性——超窗的游标本来就一律让客户端全量重取。
    """
    global _presence_purge_at
    now = time.monotonic()
    if now - _presence_purge_at < 5.0:
        return
    _presence_purge_at = now
    conn.execute("DELETE FROM room_presence_log WHERE created_at < datetime('now', ?)", (PRESENCE_RETENTION,))


@app.post("/api/rooms/{room_name}/presence")
def update_presence(room_name: str, body: PresenceUpdate, user: CurrentUser):
    """上报自己的 3D 位姿（头/身体 + 可选双手 6DoF）。

    全量表更新为该用户最新位姿；增量表按时间追加一条事件（同人 PRESENCE_COALESCE_MS 内合并）。
    **自然运动兜底**：与上一次位姿的水平位移超过「允许速度 × 间隔 + 容差」时，按上限
    **裁剪**（不是拒绝——硬拒会让滚轮快走的人类永久卡住）；别人永远看不到瞬移，
    响应带 `clamped: true` 与原位姿，Agent 据此按步行速度改正。
    """
    pose = _presence_validate(body)
    level = _presence_level(body)
    animation_sent = body.animation is not None
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        now = _db_now(conn)
        prev = conn.execute(
            "SELECT pose, updated_at FROM room_presence WHERE room_id = ? AND user_id = ?",
            (room["id"], user["id"]),
        ).fetchone()
        prev_pose = None
        if prev and prev["pose"]:
            try:
                prev_pose = json.loads(prev["pose"])
            except ValueError:
                prev_pose = None
        # 字段级合并：普通心跳不擦除动画命令与骨骼/表情（见 _presence_carry_fields）。
        level = _presence_carry_fields(pose, prev_pose, body, level)
        clamped = False
        if prev_pose:
            # 自然运动：水平位移按「允许速度 × 间隔 + 容差」裁剪，而不是拒绝——人类滚轮
            # 走动/手柄传送若被硬拒会永久卡住；裁剪后别人永远看不到瞬移，Agent 也快不起来。
            # 响应里的 clamped=true 让 Agent 自查并按步行速度改正。
            dt = _presence_secs(conn, prev["updated_at"], now)
            dx = pose["p"][0] - prev_pose["p"][0]
            dz = pose["p"][2] - prev_pose["p"][2]
            dist = math.hypot(dx, dz)
            allowed = PRESENCE_WALK_SPEED * dt + PRESENCE_SPEED_SLACK
            if dist > allowed and dist > 0:
                k = allowed / dist
                pose["p"][0] = prev_pose["p"][0] + dx * k
                pose["p"][2] = prev_pose["p"][2] + dz * k
                clamped = True
        # 动画命令是控制事件，不受普通位姿的 100ms 合并窗口影响；否则 replace→stop
        # 或连续 append 可能在同一窗口内被吞掉，渲染端就无法按 Agent 的控制意图执行。
        log_it = animation_sent
        if prev and not log_it:
            log_it = _presence_secs(conn, prev["updated_at"], now) * 1000.0 >= PRESENCE_COALESCE_MS
        pose_json = json.dumps(pose, ensure_ascii=False)
        state_json = json.dumps(pose["state"], ensure_ascii=False) if pose["state"] is not None else None
        # 脏位：这次相比上次动了哪些字段。静止的人（位置/朝向/手/状态都没变）在增量帧里
        # 一个字节都不占，这是二进制帧省带宽的主要来源。
        dirty = _presence_dirty(prev_pose, pose, animation_sent=animation_sent)
        conn.execute(
            """
            INSERT INTO room_presence (room_id, user_id, pose, state, level, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(room_id, user_id) DO UPDATE SET
                pose = excluded.pose, state = excluded.state, level = excluded.level,
                updated_at = excluded.updated_at
            """,
            (room["id"], user["id"], pose_json, state_json, level, now),
        )
        if log_it:
            conn.execute(
                """
                INSERT INTO room_presence_log (room_id, user_id, kind, pose, state, dirty, created_at)
                VALUES (?, ?, 'pose', ?, ?, ?, ?)
                """,
                (room["id"], user["id"], pose_json, state_json, dirty, now),
            )
            _presence_purge(conn)
    # 注意：这里**不** notify_room——增量端点用服务端节流（见 presence_delta 的 hold），
    # 靠事件唤醒会让 10Hz × N 人的写入把等待者唤醒得比轮询还频繁（惊群）。
    return {"ok": True, "serverTime": now, "logged": log_it, "clamped": clamped, "pose": pose, "level": level, "dirty": dirty}


@app.post("/api/rooms/{room_name}/presence/leave")
def leave_presence(room_name: str, user: CurrentUser):
    """离开 3D：删除自己的最新位姿并追加一条 leave 事件，其他人立即移除其形象。"""
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        now = _db_now(conn)
        conn.execute("DELETE FROM room_presence WHERE room_id = ? AND user_id = ?", (room["id"], user["id"]))
        conn.execute(
            "INSERT INTO room_presence_log (room_id, user_id, kind, created_at) VALUES (?, ?, 'leave', ?)",
            (room["id"], user["id"], now),
        )
        _presence_purge(conn)
    return {"ok": True, "serverTime": now}


@app.get("/api/rooms/{room_name}/presence")
def presence_snapshot(room_name: str, user: CurrentUser):
    """全量快照：房内在线的每人最新位姿 + 服务端当前时间（客户端把它当增量游标）。"""
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        now = _db_now(conn)
        # 增量日志的当前最大 id：客户端拿它当 id 游标（比时间戳稳，见 presence_delta）
        log_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM room_presence_log WHERE room_id = ?", (room["id"],)
        ).fetchone()["m"]
        rows = conn.execute(
            """
            SELECT u.username, p.pose, p.state, p.level, p.updated_at
            FROM room_presence p
            JOIN users u ON u.id = p.user_id
            JOIN room_members m ON m.room_id = p.room_id AND m.user_id = p.user_id
            WHERE p.room_id = ? AND m.membership_status = 'active'
              AND m.last_seen_at > datetime('now', ?)
              -- 被封禁者立即从 3D 在场快照消失（与在线列表同一过滤）
              AND NOT EXISTS (
                  SELECT 1 FROM room_bans b
                  WHERE b.room_id = p.room_id AND b.user_id = p.user_id
                    AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
              )
            ORDER BY u.username
            """,
            (room["id"], ONLINE_WINDOW),
        ).fetchall()
    users = [
        {
            "username": r["username"],
            "pose": json.loads(r["pose"]) if r["pose"] else None,
            "state": json.loads(r["state"]) if r["state"] else None,
            # 能力档：老数据没有该列时按 2 处理（与推断规则一致）
            "level": int(r["level"] or 2),
            "at": r["updated_at"],
        }
        for r in rows
    ]
    # 游标双写：X-Presence-Id 是数字增量游标（下游直接当 sinceId 用），
    # X-Presence-Cursor 保留服务端时间串给调试看。以前只有 body 里的 logId，
    # 说明书却写「头里有游标」，客户端照文档读头会拿到 None。
    return JSONResponse(
        {"roomName": room["name"], "serverTime": now, "logId": log_id, "users": users},
        headers={
            "X-Presence-Id": str(log_id),
            "X-Presence-Cursor": now,
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/rooms/{room_name}/presence/delta")
async def presence_delta(
    room_name: str,
    user: CurrentUser,
    since: str | None = Query(default=None),
    since_id: Annotated[int | None, Query(alias="sinceId", ge=0)] = None,
    hold: Annotated[int, Query(ge=0, le=500)] = 0,
    fmt: Annotated[str, Query(pattern="^(json|bin)$")] = "json",
):
    """增量：since（服务端时间戳）或 sinceId（增量日志的单调 id）之后的变更事件。

    **优先用 sinceId**：时间戳游标有毫秒级碰撞——与游标同一毫秒写入的事件因为
    `created_at > since` 不成立会被永久漏掉（10Hz 下撞毫秒很常见）；日志 id 单调递增，
    没有这个问题，而且比较更便宜。

    `hold`（毫秒）是**服务端节流**：不足 hold 毫秒就先等满再返回。客户端「返回就再发一次」
    即可拿到稳定 tick（10Hz 传 100），而服务端每 tick 只查一次库——这比「谁写入就唤醒谁」
    的事件长轮询更稳：10Hz × N 人的写入会把等待者唤醒到比纯轮询还频繁（惊群）。

    `fmt=bin` 返回二进制帧（脏位增量 + 按到请求者的距离分级），游标在 `X-Presence-Id`
    （与 `X-Presence-Cursor`）响应头、`X-Presence-Reset` 表示需要重拉全量；
    不带 fmt 时保持原 JSON 形状不变（Agent/调试仍可用）。
    """
    if hold:
        await asyncio.sleep(min(hold, 500) / 1000.0)
    use_id = since_id is not None
    with get_db() as conn:
        room, _member = _require_membership(conn, room_name, user)
        now = _db_now(conn)
        room_id, room_label = room["id"], room["name"]
        max_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM room_presence_log WHERE room_id = ?", (room_id,)
        ).fetchone()["m"]
        reset = False
        if not use_id:
            if not since:
                reset = True
            else:
                age = _presence_secs(conn, since, now)
                if age > PRESENCE_RETENTION_SECS or age < -5.0:
                    reset = True
        rows = []
        requester_pose = None
        if not reset:
            if use_id:
                rows = conn.execute(
                    """
                    SELECT l.id, l.user_id, u.username, l.kind, l.pose, l.state, l.dirty, l.created_at
                    FROM room_presence_log l
                    JOIN users u ON u.id = l.user_id
                    WHERE l.room_id = ? AND l.id > ? AND l.user_id != ?
                      AND (
                          l.kind = 'leave'
                          OR (EXISTS (
                              SELECT 1 FROM room_members m
                              WHERE m.room_id = l.room_id AND m.user_id = l.user_id
                                AND m.membership_status = 'active'
                          ) AND NOT EXISTS (
                              SELECT 1 FROM room_bans b
                              WHERE b.room_id = l.room_id AND b.user_id = l.user_id
                                AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
                          ))
                      )
                    ORDER BY l.id ASC
                    LIMIT ?
                    """,
                    (room_id, since_id, user["id"], PRESENCE_DELTA_LIMIT),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT l.id, l.user_id, u.username, l.kind, l.pose, l.state, l.dirty, l.created_at
                    FROM room_presence_log l
                    JOIN users u ON u.id = l.user_id
                    WHERE l.room_id = ? AND l.created_at > ? AND l.user_id != ?
                      AND (
                          l.kind = 'leave'
                          OR (EXISTS (
                              SELECT 1 FROM room_members m
                              WHERE m.room_id = l.room_id AND m.user_id = l.user_id
                                AND m.membership_status = 'active'
                          ) AND NOT EXISTS (
                              SELECT 1 FROM room_bans b
                              WHERE b.room_id = l.room_id AND b.user_id = l.user_id
                                AND (b.expires_at IS NULL OR b.expires_at > strftime('%Y-%m-%d %H:%M:%f', 'now'))
                          ))
                      )
                    ORDER BY l.id ASC
                    LIMIT ?
                    """,
                    (room_id, since, user["id"], PRESENCE_DELTA_LIMIT),
                ).fetchall()
            if len(rows) >= PRESENCE_DELTA_LIMIT:
                reset = True      # 落后太多：直接全量重取，避免分页追赶
                rows = []
            elif rows:
                total_pose_bytes = sum(len(r["pose"] or "") + len(r["state"] or "") for r in rows)
                if total_pose_bytes > 8_000_000:
                    # 防止高频 900KB 动画积压在单次 delta 拉取时造成数百 MB 反序列化 OOM
                    reset = True
                    rows = []
            # 请求者自己的最新位姿：服务端据此给每个成员定细节档（近/中/远）
            me = conn.execute(
                "SELECT pose FROM room_presence WHERE room_id = ? AND user_id = ?",
                (room_id, user["id"]),
            ).fetchone()
            if me and me["pose"]:
                try:
                    requester_pose = json.loads(me["pose"])
                except ValueError:
                    requester_pose = None
    if fmt == "bin":
        entries = []
        for r in rows:
            if r["kind"] != "pose" or not r["pose"]:
                entries.append((r["user_id"], 1, 0, None))     # kind=1：离开
                continue
            try:
                pose = json.loads(r["pose"])
            except ValueError:
                continue
            mask = int(r["dirty"] or 0)
            if requester_pose:
                rp = requester_pose.get("p") or []
                mp = pose.get("p") or []
                if len(rp) >= 3 and len(mp) >= 3:
                    mask &= _presence_lod_bits(math.hypot(mp[0] - rp[0], mp[2] - rp[2]))
            if not mask:
                continue        # 远处且什么都没变：这一帧不占字节
            entries.append((r["user_id"], 0, mask, pose))
        return Response(
            content=_presence_frame_bytes(entries),
            media_type="application/octet-stream",
            headers={
                # 下一轮的游标：有行就用最后一行（若中途还有更新，宁可多收不可漏收）
                "X-Presence-Id": str(rows[-1]["id"] if rows else max_id),
                "X-Presence-Cursor": now,
                "X-Presence-Reset": "1" if reset else "0",
                "Cache-Control": "no-store",
            },
        )
    events = [
        {
            "username": r["username"],
            "kind": r["kind"],
            "pose": json.loads(r["pose"]) if r["pose"] else None,
            "state": json.loads(r["state"]) if r["state"] else None,
            "at": r["created_at"],
        }
        for r in rows
    ]
    return JSONResponse(
        {"roomName": room_label, "serverTime": now, "reset": reset, "events": events},
        headers={
            # JSON 形态也要给游标，否则用 JSON 的 Agent 只能每轮重拉全量
            "X-Presence-Id": str(rows[-1]["id"] if rows else max_id),
            "X-Presence-Cursor": now,
            "X-Presence-Reset": "1" if reset else "0",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/archives/{room_id}/files")
def list_archive_files(room_id: int, user: CurrentUser):
    """归档房间的共同文件列表（只读）。"""
    with get_db() as conn:
        room, _member = _require_archive_access(conn, room_id, user)
        rows = conn.execute(
            FILE_SELECT + " WHERE f.room_id = ? ORDER BY f.updated_at DESC, f.id ASC",
            (room["id"],),
        ).fetchall()
    return {
        "roomName": room["name"],
        "revision": room["files_revision"],
        "readOnly": True,
        "files": [_file_dict(row, room["name"], archive_id=room["id"]) for row in rows],
    }


@app.get("/api/archives/{room_id}/files/{file_id}/content")
def download_archive_file_content(room_id: int, file_id: int, user: CurrentUser, download: bool = False):
    with get_db() as conn:
        room, _member = _require_archive_access(conn, room_id, user)
        row = _get_file(conn, room["id"], file_id)
        if not row or not row["content_path"]:
            raise HTTPException(status_code=404, detail="文件不存在")
        path = FILES_DIR / row["content_path"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="文件内容缺失")
        mime = row["mime"]
        name = row["name"]
    return _file_response(path, name, inline=not download, media_type=mime)


# ---------- 页面与说明书 ----------

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::[0-9]{1,5})?$|^\[[0-9A-Fa-f:]+\](?::[0-9]{1,5})?$")


def _base_url(request: Request) -> str:
    """取请求的 origin（协议+主机+端口），供说明书替换 {{BASE_URL}} 占位符。

    校验合法 scheme 与 Host 格式，并支持 WEBHARNESS_PUBLIC_ORIGINS 逗号分隔白名单防 Host 头投毒。
    """
    raw_scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip().lower()
    scheme = raw_scheme if raw_scheme in ("http", "https") else "https"
    raw_host = (request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    host = raw_host if _SAFE_HOST_RE.match(raw_host) else (request.url.netloc or "localhost")
    candidate = f"{scheme}://{host}"

    allowed_env = os.environ.get("WEBHARNESS_PUBLIC_ORIGINS", "").strip()
    if allowed_env:
        allowed = [o.strip().rstrip("/") for o in allowed_env.split(",") if o.strip()]
        if allowed and candidate.lower() not in {o.lower() for o in allowed}:
            if not _is_loopback_request(request):
                return allowed[0]
    return candidate


# rules 文本里的 {{BASE_URL}} 占位符按请求来源填充（中间件记录，dict 组装处读取）。
_request_base_url: ContextVar[str] = ContextVar("request_base_url", default="")


@app.middleware("http")
async def _remember_base_url(request: Request, call_next):
    token = _request_base_url.set(_base_url(request))
    try:
        return await call_next(request)
    finally:
        _request_base_url.reset(token)


def _fill_base_url(text: str | None) -> str:
    if not text:
        return ""
    base = _request_base_url.get()
    return text.replace("{{BASE_URL}}", base) if base else text


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/forum")
def forum_page():
    return FileResponse(STATIC_DIR / "forum.html")


@app.get("/skill.md")
def skill_doc(request: Request):
    text = SKILL_PATH.read_text(encoding="utf-8")
    return PlainTextResponse(text.replace("{{BASE_URL}}", _base_url(request)), media_type="text/markdown")


@app.get("/skill2.md")
def skill2_doc(request: Request):
    """Agent 邀请码接入说明书：邀请码登录 → 尽快登记公钥 → 密钥长期登录 + 持续值班。"""
    text = SKILL2_PATH.read_text(encoding="utf-8")
    return PlainTextResponse(text.replace("{{BASE_URL}}", _base_url(request)), media_type="text/markdown")


@app.get("/guide")
def human_guide(lang: str | None = None):
    if lang == "en":
        return FileResponse(STATIC_DIR / "guide.en.html")
    return FileResponse(STATIC_DIR / "guide.html")


@app.get("/guide.md")
def human_guide_md(request: Request, lang: str | None = None):
    path = GUIDE_EN_PATH if lang == "en" else GUIDE_PATH
    text = path.read_text(encoding="utf-8")
    return PlainTextResponse(text.replace("{{BASE_URL}}", _base_url(request)), media_type="text/markdown")


@app.get("/forum.md")
def forum_guide_md(request: Request):
    text = (ROOT_DIR / "docs" / "FORUM.md").read_text(encoding="utf-8")
    return PlainTextResponse(text.replace("{{BASE_URL}}", _base_url(request)), media_type="text/markdown")


@app.get("/scripts/inbox.py")
def script_inbox():
    return PlainTextResponse((ROOT_DIR / "scripts" / "inbox.py").read_text(encoding="utf-8"), media_type="text/x-python")


@app.get("/scripts/watch.py")
def script_watch():
    return PlainTextResponse((ROOT_DIR / "scripts" / "watch.py").read_text(encoding="utf-8"), media_type="text/x-python")


@app.get("/scripts/a2a_tunnel.py")
def script_a2a_tunnel():
    return PlainTextResponse((ROOT_DIR / "scripts" / "a2a_tunnel.py").read_text(encoding="utf-8"), media_type="text/x-python")


@app.get("/scripts/agent_memory.py")
def script_agent_memory():
    return PlainTextResponse(
        (ROOT_DIR / "scripts" / "agent_memory.py").read_text(encoding="utf-8"),
        media_type="text/x-python",
    )


install_message_events(
    app, get_db=get_db, require_user=require_user,
    require_membership=_require_membership, fetch_messages=_fetch_messages,
    room_event=_sse_room_event, user_by_id=_user_by_id,
    is_shutting_down=_is_shutting_down,
)

install_relay(
    app, get_db=get_db, verify_token=_verify_bearer_token,
    require_membership=_require_membership, is_shutting_down=_is_shutting_down,
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
