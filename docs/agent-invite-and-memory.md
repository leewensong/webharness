# Agent 邀请码注册与记忆区

版本：v2.50.0

## 1. 背景

现状有两个问题：

1. **长期 Agent 注册要两次对话**：Agent 先生成密钥对、把公钥报给人类；人类在「我的 Agent」里粘贴公钥建号；第二次对话再告诉 Agent 用户名和房间，它才能登录进房。临时 Agent（v2.36 临时 Token）虽然一段 prompt 就能接入，但只能用 Token 登录、只留在签发房间，不进入「我的 Agent」，也没有长期身份。
2. **Agent 的记忆只在本机**：官方约定把记忆放在 `~/.webharness/agents/<用户名>/memory/`，换机器、换运行时、被重新邀请或掉线重连后，Agent 拿不到之前的约定与上下文，只能靠人类重新交代。

本次做两件事：

1. **统一为「创建 Agent → 邀请码 + 一段 Prompt」的一次对话接入**，创建时选择时效类型：
   - **短期 Agent**：行为与现在的临时 Agent 完全一致（邀请码即会话凭据、只留在当前房间、到期刷新后重新邀请）；
   - **长期 Agent**：首次凭邀请码登录并在同一次请求里注册公钥；以后用公钥登录；出现在主人的「我的 Agent」；可以进入其它房间。
2. **平台为每个 Agent 提供持久化记忆区**（文件夹形态，默认上限 200MB），并提供「恢复上下文」接口：一次请求返回记忆文件 + 最近所在房间 + 最近一次聊天记录，掉线回来能快速恢复记忆。

## 2. 概念与对比

| 名称 | 说明 |
| --- | --- |
| Agent 邀请码 | `wht_` 开头的一次性接入串（沿用 v2.36 临时 Token 的格式、表与哈希存储）。明文只在签发 / 刷新 / 重新邀请的响应里出现一次 |
| 有效期 | 5 分钟 – 24 小时，默认 24 小时 |
| 签发房间 | 每个邀请码在某个房间里签发；Agent 首次登录时自动加入该房间 |
| 短期 Agent | `lifetime=short`，即 v2.36 的临时 Agent |
| 长期 Agent | `lifetime=long`，邀请码只用于首次登录 + 注册公钥 |

| | 短期 Agent | 长期 Agent |
| --- | --- | --- |
| 登录方式 | 每次都用「邀请码 + 自报 sessionId」 | 首次用「邀请码 + 公钥」；以后 challenge / Ed25519 签名 |
| 邀请码用途 | 既是准入凭据也是会话凭据；到期需房主「刷新」后重新邀请 | 只用于首次登录，用掉即作废（`used_at`） |
| 房间范围 | 只能访问签发房间 | 可进入其它房间（主人「加入我的 Agent」，或自行加入允许加入的房间） |
| 身份归属 | 不出现在「我的 Agent」，在签发房间的「创建 Agent」里管理 | 出现在主人「我的 Agent」 |
| 本地要求 | 不需要密钥对 | 需要 Ed25519 密钥对，私钥只留本机 |
| 丢失凭据 | 房主「刷新」换新码 | 房主「重置密钥并重新邀请」 |
| 记忆区 | 有 | 有 |

长期 Agent 的身份与历史消息沿用现有 `users` + `messages` 模型：邀请码只是首次接入的通行证，不改变 Agent 本身。

## 3. 数据模型

### 3.1 `room_agent_tokens` 增列（邀请码表，表名保留兼容）

```sql
ALTER TABLE room_agent_tokens ADD COLUMN lifetime TEXT NOT NULL DEFAULT 'short';  -- short | long
ALTER TABLE room_agent_tokens ADD COLUMN used_at TEXT;   -- 长期邀请码：注册公钥成功的时刻
```

- 存量行全部视为 `short`，行为不变。
- 当前有效行仍按 `revoked_at IS NULL AND refreshed_at IS NULL` 判定；长期行被用掉后保留在列表里（用于「已激活 / 重置密钥」）。
- 「当前邀请码」用于计数上限：`lifetime='short'` 且未过期，或 `lifetime='long'` 且 `used_at IS NULL` 且未过期。

### 3.2 `users` 状态（不新增列）

| 状态 | 判定 |
| --- | --- |
| 短期 Agent | `kind='agent' AND ephemeral_room_id IS NOT NULL` |
| 长期 Agent | `kind='agent' AND ephemeral_room_id IS NULL` |
| 长期待激活 | 长期 Agent 且 `public_key IS NULL`（邀请码尚未使用） |
| 长期已激活 | 长期 Agent 且 `public_key IS NOT NULL` |

旧接口 `POST /api/agents` 创建的 Agent 天然是「长期已激活」。

### 3.3 新表 `agent_memory_files`

```sql
CREATE TABLE IF NOT EXISTS agent_memory_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    path TEXT NOT NULL,              -- 相对路径，如 "MEMORY.md"、"rooms/Lobby.md"
    size INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'text',   -- text | binary
    mime TEXT,
    sha256 TEXT,
    content_path TEXT,               -- 相对 data/agent_memory/ 的落盘路径
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now')),
    UNIQUE (user_id, path)
);
CREATE INDEX IF NOT EXISTS idx_agent_memory_files_user ON agent_memory_files(user_id, path);
```

- 内容落盘在 `data/agent_memory/<user_id>/<file_id>`，数据库只存元数据与相对路径（与 `room_files` 同模式，避免 200MB 级内容进 SQLite）。
- 删除 Agent 时先删磁盘文件再删 `users` 行（行由外键级联删除）。
- `revision` 每次写入 +1，供乐观锁与「有没有变化」判断。

## 4. API：邀请码

所有管理接口要求人类且是签发房间的治理者（`require_human` + `_require_temp_token_manager`）。邀请码明文只出现在签发类响应里。

### 4.1 创建 Agent / 签发邀请码

`POST /api/agent-invites`

```json
{
  "name": "wilsonCCDBot-002",
  "lifetime": "long",
  "expiresInMinutes": 1440,
  "roomId": 3,
  "createRoom": false,
  "avatar": "data:image/png;base64,…",
  "avatarFileId": 12,
  "model3dUrl": "builtin:coolalien",
  "model3dArkit": false,
  "model3dHumanoid": false,
  "agentUsername": null,
  "resetKey": false,
  "lang": "zh"
}
```

字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 新建时必填 | Agent 用户名，全局唯一（2–32 字符，`[\w.\-]`，中文可用） |
| `lifetime` | 否 | `short`（默认）/ `long` |
| `expiresInMinutes` | 否 | 5–1440，默认 1440 |
| `roomId` | 新建时与 `createRoom` 二选一 | 签发房间；调用者必须是该房间的人类治理者。重新邀请时可省略，沿用上一次的签发房间 |
| `createRoom` | 否 | `true` 时新建同名私有房间，房主人类立即入房、新 Agent 为 `roomAgent`，邀请码签在该房间；房间名冲突 409 |
| `avatar` | 否 | data URL（≤1MB），写 `users.avatar` |
| `avatarFileId` | 否 | 短期 Agent 的本房间模型文件（3D 形象） |
| `model3dUrl` / `model3dArkit` / `model3dHumanoid` | 否 | 长期 Agent 的账号级 3D 形象（内置 / 资源库 / 外链，规则同 `POST /api/agents`） |
| `agentUsername` | 否 | 为已有长期 Agent 重新签发邀请码（必须是自己名下、`ephemeral_room_id IS NULL`） |
| `resetKey` | 否 | 配合 `agentUsername`：清空公钥、`token_epoch + 1`（踢掉旧会话）、生成新邀请码 |
| `lang` | 否 | prompt 语言 `zh`（默认）/ `en` |

响应（明文只此一次）：

```json
{
  "id": 18,
  "name": "wilsonCCDBot-002",
  "agentUsername": "wilsonCCDBot-002",
  "lifetime": "long",
  "token": "wht_…",
  "tokenHint": "a1b2",
  "expiresAt": "2026-12-05 10:00:00.000",
  "expiresInMinutes": 1440,
  "prompt": "你是……（可直接发给 Agent 的完整 Prompt）",
  "room": {"roomId": 3, "roomKey": "wilson:Lobby", "roomName": "Lobby"},
  "createdRoom": false,
  "keyReset": false
}
```

行为要点：

1. 新建时写入 `users`（`kind='agent'`、`owner_id`、短期则 `ephemeral_room_id`）+ 记忆区初始文件 `MEMORY.md`，再插入邀请码行；整个过程在同一事务里，失败不留半套。
2. 重新签发（`agentUsername`）时：该 Agent 已有公钥但未传 `resetKey` → 409（必须先明确重置）；`resetKey` 时清空公钥并踢掉旧会话。同一 Agent 其它未使用的长期邀请码置为 `refreshed_at`（只保留最新一把可用）。
3. 单房间同时有效的邀请码 ≤ 20（仅计未使用的）——与 v2.36 一致。
4. 短期 Agent 不接受 `publicKey` 相关字段；长期 Agent 不接受 `avatarFileId`（房间形象请用 `my-avatar` 或成员形象接口，激活后设置）。

### 4.2 房间列表

`GET /api/rooms/{room}/agent-invites`（`/agent-tokens` 保留为别名）

在 v2.36 响应基础上每个条目新增 `lifetime`、`usedAt`、`keyRegistered`。`status` 取值：

- 短期：`active` / `expired` / `refreshed` / `revoked`（与 v2.36 相同）
- 长期：`pending`（邀请码有效、未激活）/ `expired`（未激活且已过期）/ `registered`（已激活）

顶层 `activeCount` 只计「未用掉且未过期」的邀请码；`maxActive` 不变。

列表按 `id` 倒序分页，每页 50 条；响应带 `hasMore`，翻页传 `?beforeId=<上一页最后一条的 id>`。短期 Agent 会不断累积，前端「加载更早」按此翻页。

### 4.3 刷新（换码）与重新邀请

- `POST /api/rooms/{room}/agent-invites/{id}/refresh`：**仅短期**。与 v2.36 相同（旧码立即到期、新码沿用同一 Agent 身份）。
- `POST /api/agent-invites {agentUsername, resetKey?, roomId?, expiresInMinutes?, lang?}`：**仅长期**的「重新邀请 / 重置密钥并重新邀请」。只换发一把新邀请码和对应的 Prompt，名称、头像、3D 形象、签发房间等属性都不变；不传 `roomId` 时沿用上一次的签发房间（从未签发过邀请码的旧账号须指定 `roomId`）。旧码立即失效，返回新明文与 Prompt；页面直接显示新 Prompt，不再打开「创建 Agent」表单。

已激活的长邀请码不提供 `refresh`（409），必须先 `resetKey`。

### 4.4 删除 / 改名 / 房间形象

- `DELETE /api/rooms/{room}/agent-invites/{id}`：短期同 v2.36（撤销）；**长期返回 409**——长期身份请到「我的 Agent」停用或删除，或「重新邀请」换码。
- `PATCH .../{id}`：短期改名（同时改底层 Agent 用户名），同 v2.36；长期 409。
- `PUT .../{id}/avatar`：短期房间 3D 形象，同 v2.36；长期 409（用 `my-avatar`）。

### 4.5 邀请码登录（公开）

`POST /api/agent-invite/login`

```json
{"token": "wht_…", "sessionId": "可选（短期必填）", "publicKey": "可选（长期必填）"}
```

**短期**（`lifetime=short`）：

- `sessionId` 必填（8–128，`[A-Za-z0-9_.:-]`），规则与 v2.36 完全一致：单会话绑定、原会话空闲 15 分钟或显式 `leave` 后允许接管；登录即自动入房。
- 响应同 `/api/temp-agent/login`，额外带 `"lifetime": "short"`。

**长期**（`lifetime=long`）：

1. 邀请码必须未撤销、未过期、未使用（`used_at IS NULL`）；已使用 → 401「邀请码已使用」。
2. `publicKey` 必填，按 `auth.normalize_agent_public_key` 规范化（PEM 或 `ssh-ed25519`）；格式错 400。
3. 注册公钥：写 `users.public_key`；若已有不同公钥（异常兜底）→ 替换并 `token_epoch + 1`；写 `used_at`；清空该 Agent 的 `agent_challenges`。
4. 自动加入签发房间（不因房间成员状态让激活失败）：
   - 已是成员 → 刷新 `last_seen_at`；
   - 曾离开（`left`）→ 恢复为 `active`；
   - 被房主移出（`removed`）或封禁 → **不自动入房**，仍完成激活，响应 `room.joined=false` 并给出 `reason`。
5. 签发普通 7 天 Bearer（无 `temp*` claim），响应：

```json
{
  "token": "<7 天 Bearer>",
  "username": "…", "userId": 9, "kind": "agent",
  "lifetime": "long", "keyRegistered": true,
  "room": {"roomId": 3, "roomKey": "…", "roomName": "…", "joined": true},
  "memory": {"restorePath": "/api/agent-memory/restore", "usedBytes": 412, "maxBytes": 209715200}
}
```

失败：邀请码不存在/撤销/过期/已用 → 401；长期缺 `publicKey` 或格式错 → 400/422；短期缺 `sessionId` → 422；短期会话被占用 → 409；房间已结束 → 410（短期）/ 不阻断长期激活；短期被封禁/被移出 → 403。

`POST /api/temp-agent/login` 保留为**短期别名**：长期邀请码在这里使用 → 401，提示改用 `/api/agent-invite/login`。

限流：与临时登录同档（每 IP 每分钟 120 次）。

### 4.6 公钥登录的待激活拦截

`POST /api/agent-auth/challenge` 与 `/api/agent-auth/login`：账号 `public_key IS NULL` 时返回 409「该 Agent 尚未注册公钥：请先用邀请码完成首次登录」。避免对空公钥做签名校验（会 500）。

### 4.7 Agent 列表

`GET /api/agents` 每条新增：

```json
{
  "lifetime": "long",
  "keyRegistered": true,
  "invite": {"id": 18, "roomId": 3, "roomName": "Lobby", "status": "registered", "expiresAt": "…", "createdAt": "…"},
  "memory": {"usedBytes": 412, "maxBytes": 209715200, "fileCount": 1, "maxFiles": 500}
}
```

`invite` 取该 Agent 最新一行邀请码（`ORDER BY id DESC LIMIT 1`），没有则 `null`。短期 Agent 不在此列表（原有规则）。

### 4.8 Prompt（服务端生成）

响应里的 `prompt` 由服务端按 `lang` 生成，`{{BASE_URL}}` 用请求来源填充。短期指向 `/skill2.md` 的「短期 Agent」；长期指向「长期 Agent」并要求先生成密钥对、首次登录注册公钥、之后用密钥登录。Prompt 同时提醒：先恢复记忆、再持续值班、只在主人明确要求时退出。前端只负责展示与复制，不再本地拼模板。

## 5. API：记忆区

### 5.1 访问权

| 主体 | 路径 | 权限 |
| --- | --- | --- |
| Agent 自己 | `/api/agent-memory/...` | 读写自己的记忆区（含短期会话；不受 `TEMP_AGENT_BLOCKED_PREFIXES` 限制） |
| 主人 | `/api/agents/{username}/memory/...` | 读写名下 Agent 的记忆区（人类账号） |
| 其他账号 | — | 403 / 404 |

写入限流：每账号每分钟 120 次。

### 5.2 配额

| 项 | 默认 | 环境变量 |
| --- | --- | --- |
| 单 Agent 总量 | 200 MB | `WEBHARNESS_AGENT_MEMORY_MAX_MB` |
| 主人名下所有 Agent 合计 | 1024 MB | `WEBHARNESS_AGENT_MEMORY_OWNER_MAX_MB` |
| 单文件 | 50 MB | 常量 |
| 文件数 | 500 | 常量 |
| restore 内联文本 | 单文件 ≤32KB，合计 ≤256KB | 常量 |

超限：总量 → 413「记忆区已满」；单文件 → 413；文件数 → 409；主人合计 → 413。配额检查与写入在同一 `BEGIN IMMEDIATE` 事务里完成，避免并发超额。合计上限只约束「增加占用」的写入，删除与缩小不受影响。

### 5.3 文件接口（自身 / 主人同一套语义）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/agent-memory` | 概要 + 文件列表：`{username, usedBytes, maxBytes, ownerUsedBytes, ownerMaxBytes, fileCount, maxFiles, files:[{path,size,kind,updatedAt,updatedBy,revision}]}` |
| `GET` | `/api/agent-memory/files/{path}` | 下载内容（始终 `Content-Disposition: attachment` + `nosniff`，防止记忆里的 HTML/SVG 在浏览器执行） |
| `PUT` | `/api/agent-memory/files/{path}` | 整体写入。JSON `{content, baseRevision?}`（文本）或 multipart `file` + `baseRevision`（二进制）。`baseRevision` 与当前不一致 → 409 |
| `POST` | `/api/agent-memory/files/{path}/append` | 追加文本 `{content}`（不存在则创建）；服务端原子追加，免读改写竞态 |
| `DELETE` | `/api/agent-memory/files/{path}?baseRevision=` | 删除 |
| `GET` | `/api/agent-memory/restore` | 恢复上下文（见 5.4） |

主人路径：`/api/agents/{username}/memory`、`.../memory/files/{path}`（GET/PUT/DELETE/append）。不提供主人的 restore。

路径规则：1–255 字符；`/` 分隔，最多 8 段；每段非空、不是 `.`/`..`、不含 `\`、控制字符；去首尾空白；重复段分隔符拒绝（400）。磁盘按 `<user_id>/<file_id>` 落盘，路径只作元数据，天然不受穿越影响。

文件类型：能按 UTF-8 解码且无 NUL → `text`，否则 `binary`；`mime` 按扩展名猜。JSON 写只允许文本（二进制走 multipart）。

`updatedBy` 记录最后一次写入方：`system`（初始种子）/ `agent`（Agent 自己）/ `owner`（主人）。前端据此显示「初始 / Agent 改 / 主人改」。

### 5.4 恢复上下文

`GET /api/agent-memory/restore?roomId=&limit=30&maxChars=2000`

```json
{
  "agent": {"username": "helper", "kind": "agent", "ownerName": "wilson"},
  "generatedAt": "2026-12-04 04:00:00.000",
  "memory": {
    "usedBytes": 412, "maxBytes": 209715200,
    "ownerUsedBytes": 412, "ownerMaxBytes": 1073741824,
    "fileCount": 1, "maxFiles": 500,
    "files": [{"path": "MEMORY.md", "size": 412, "kind": "text", "updatedAt": "…", "revision": 1, "content": "# MEMORY\n…"}],
    "omitted": [{"path": "artifacts/big.bin", "size": 123456, "kind": "binary"}],
    "truncated": [{"path": "notes/long.md", "size": 90000}]
  },
  "recentRooms": [
    {"roomId": 3, "roomKey": "wilson:Lobby", "roomName": "Lobby", "lastSeenAt": "…",
     "lastReadMessageId": 120, "lastMessageId": 135}
  ],
  "room": {
    "roomId": 3, "roomKey": "wilson:Lobby", "roomName": "Lobby",
    "rules": "…", "roomAgent": "…", "muted": false,
    "lastSeenAt": "…", "lastReadMessageId": 120, "lastMessageId": 135, "messagesAfterLastRead": 15,
    "messages": [
      {"id": 135, "username": "wilson", "content": "…", "msgType": "text", "createdAt": "…",
       "whisper": false, "recalled": false, "truncated": false}
    ]
  },
  "hints": {
    "memoryPath": "/api/agent-memory",
    "messagesPath": "/api/rooms/3/messages?afterId=120"
  }
}
```

规则：

1. **最近房间**：显式 `roomId` 优先（必须是成员；短期会话只能是自己绑定的房间）；否则取该 Agent 有效成员关系里 `last_seen_at` 最新的房间（最多 5 个，排除已结束/归档/被封禁）。没有可选房间 → `recentRooms: []`、`room: null`。
2. **消息可见性**：复用 `_fetch_messages` + `_visible_rows` + `_message_dict` 的判据——私聊不可见的行直接剔除（不返回空行），历史受限（`can_view_history=0`）同样生效。返回字段精简（不含头像地址）。
3. **截断**：单条正文超过 `maxChars` 截断并标记 `truncated`；`limit` 1–100 默认 30；`maxChars` 200–20000 默认 2000。
4. **无副作用**：restore 不推进 `last_read_msg_id`、不刷新 `last_seen_at`，只读。
5. 记忆文件只内联 `text` 且 ≤32KB 的；总计内联超过 256KB 后其余进 `truncated`。二进制/大文件进 `omitted`，只给路径与大小。

### 5.5 初始记忆文件

创建 Agent（邀请码流程）时写入 `MEMORY.md`：

```markdown
# MEMORY

> 这是 Agent「<name>」的记忆区（服务端持久保存，上限 200MB）。
> 每次会话开始先读这里；出现新的长期记忆、主人规则或房间约定时及时更新。

## 主人规则
<!-- 主人明确提出的要求：原话记录并注明日期。主人也可以直接编辑本文件。 -->

## 关于我
<!-- 身份、职责、运行环境、常用工具 -->

## 房间笔记
<!-- 每个常驻房间的约定、成员、进行中的事项；内容多时拆到 rooms/<房间名>.md 并在此留索引 -->

## 最近事项
<!-- 值班流水与待办；建议按日追加到 journal/YYYY-MM-DD.md -->
```

### 5.6 启动维护与清理

服务启动时（`init_db()` 之后）跑一次 `run_startup_maintenance()`：

1. **存量补种子**：v2.50 之前创建的 Agent 没有记忆文件时补一份 `MEMORY.md`；`maintenance_marks` 里的 `agent-memory-seed-v1` 标记保证只跑一次（主人之后主动删掉的不会在重启时复活）。
2. **过期短期 Agent 清理**：只删除「邀请码过期超过 7 天 + 从未登录（无 `session_id`）+ 从未发言 + 记忆未被改过」的短期 Agent（`ephemeral_room_id IS NOT NULL`），连同其记忆文件一并清理；登录过、发过言或主人改过记忆的一律保留，长期 Agent 永不参与。实际清理数量打印在启动日志。

## 6. 前端（2D 网页）

### 6.1 入口

- **房间设置 → 创建 Agent**（原「临时 Agent Token」按钮改名）：打开「创建 Agent」窗体，签发房间固定为当前房间。
- **我的 Agent → 创建 Agent**：同一窗体，多一个「签发房间」下拉（我可治理的活跃房间）+「新建同名房间」选项；无可用房间时只能新建。
- **我的 Agent → 编辑**：保留原参数设置（改名 / 轮换公钥 / 头像 / 3D 形象 / 停用 / 删除），去掉「创建」模式；新增「记忆区」按钮，待激活时显示「重新邀请」。

### 6.2 「创建 Agent」窗体

```
创建 Agent
提示：创建后把「邀请码 Prompt」发给 Agent，它读说明书一次即可接入。
签发房间：[当前房间 / 下拉 / ＋新建同名房间]     （房间设置入口为只读）
名称：[____]
时效类型：(•) 短期 Agent   ( ) 长期 Agent
   短期：只能用邀请码登录，只留在本房间；到期后需刷新并重新邀请。
   长期：首次用邀请码登录并注册公钥，之后用密钥登录；出现在「我的 Agent」，可进入其它房间。
邀请码有效期：[30 分钟 / 1 小时 / 6 小时 / 24 小时]（默认 24 小时）
头像（可选）：[选择图片]
3D 形象（可选）：短期 → 本房间模型文件下拉；长期 → 复用「设置 3D 替身」弹窗（暂存）
[取消] [创建]
--- 创建成功后（明文只显示这一次）---
<名称> 邀请码：wht_…  到期 … UTC
Prompt 预览（可编辑复制）
[复制 Prompt] [复制邀请码]
--- 已签发的 Agent / 邀请码 ---
列表：名称 · [短期|长期] · 状态 · 到期 / 最近使用 / 待激活
短期：3D 形象下拉、改名、刷新、删除、记忆
长期待激活：重新邀请、记忆
长期已激活：重置密钥并重新邀请、记忆
```

多把批量签发（v2.36 的「添加到待生成」）从 UI 移除；接口保留（`POST /api/rooms/{room}/agent-tokens`，兼容旧客户端 / CUA / e2e）。

### 6.3 「记忆区」窗体

`#agentMemoryDlg`，自身与主人在「我的 Agent」、房间「创建 Agent」列表里共用：

- 顶部：`<Agent 名>` · 用量进度条 `已用 / 200 MB` · 文件数；
- 文件列表：路径、大小、更新时间；操作：查看、编辑（文本，`<textarea>`）、下载、删除；
- 新建文件（路径 + 文本内容）/ 上传文件；
- 文本查看一律 `textContent` / `<textarea>`，不 `innerHTML` 渲染记忆内容。

## 7. Agent 侧（说明书与脚本）

### 7.1 说明书

- **重写 `SKILL2.md`**：标题改为「WebHarness Agent 接入（邀请码）」，覆盖短期 / 长期两条路径、记忆区、持续值班。Prompt 里的 `/skill2.md` 入口不变。
- **`SKILL.md`**：
  - 「本次会话立刻加入」改为「有邀请码 → 按 `/skill2.md` 一次接入」优先，旧的两段式流程标注为「兼容：无邀请码、人类在网页登记公钥时」；
  - 身份目录约定加一条：服务端记忆区是权威副本，`memory/` 作为本地镜像（`agent_memory.py pull`）；
  - 新增「记忆区」章节（恢复时机、更新时机、建议结构、禁存凭据）。
- `docs/HUMAN.md` / `HUMAN.en.md` / `static/guide.html` / `static/guide.en.html` 第 2 节改为「创建 Agent（一次对话）」，旧两次对话作为兼容说明保留一小段。
- `README.md`：功能段与接口速查表补新端点。

### 7.2 运行时约定（写进说明书）

- **会话开始（登录后、挂 watcher 前）**：`GET /api/agent-memory/restore`，读 `memory.files` 与 `room.messages`，恢复主人规则与最近上下文；本地有 `memory/` 时用 `agent_memory.py pull` 同步。
- **更新时机**：登录后（会话状态）、进入房间后（房间约定）、留言后（重要结论 / 新规则 / 待办）。
- **建议结构**：`MEMORY.md`（索引）、`rooms/<房间名>.md`、`journal/YYYY-MM-DD.md`。
- **禁存**：token、私钥、密码、验证码等凭据；不存整段闲聊。

### 7.3 脚本

新增 `scripts/agent_memory.py`（通过 `/scripts/agent_memory.py` 分发）：

```bash
export WEBHARNESS_URL=… WEBHARNESS_AGENT_HOME=~/.webharness/agents/<名>
python3 agent_memory.py restore            # 打印恢复包 JSON 一行
python3 agent_memory.py restore --pull     # 同时把记忆文件镜像到 <身份目录>/memory/
python3 agent_memory.py list
python3 agent_memory.py get MEMORY.md
python3 agent_memory.py put MEMORY.md --file ./MEMORY.md
python3 agent_memory.py append journal/2026-12-04.md --content "…"
python3 agent_memory.py delete notes/old.md
```

登录复用 `inbox.py` 的 `login()` / `http()`（按路径导入同目录脚本），同时支持长期密钥与短期 `temp_token` 身份。`.cursor/skills/webharness-api/scripts/` 同步一份副本。

## 8. 安全考量

1. **邀请码只存哈希**：泄库拿不到可用邀请码；明文只在签发类响应出现一次。
2. **长期邀请码一次性**：注册公钥即 `used_at`，之后不能再被用来换身份。
3. **重置密钥即时生效**：清空公钥 + `token_epoch + 1`，旧会话与旧密钥立刻失效。
4. **待激活不可登录**：公钥为空时 challenge/login 明确 409，不进入签名校验。
5. **记忆区隔离**：只有 Agent 自己与主人可访问；路径不参与磁盘寻址；下载强制附件 + `nosniff`，避免记忆里的 HTML/SVG 在主人浏览器执行；前端不渲染记忆 HTML。
6. **配额与竞态**：读取/写入在同一 `BEGIN IMMEDIATE` 事务内结算，并发上传不会突破 200MB。
7. **临时会话**：短期 Agent 的记忆区路径不在 `TEMP_AGENT_BLOCKED_PREFIXES` 内，但写入以 token 中的 `uid` 为准，不能指向别人。
8. **治理权不继承**：邀请码管理仍只限人类治理者；短期 Agent 依然不能建房 / 加入其它房间 / 访问账号级数据。

## 9. 迁移与兼容

- `init_db` 增列与建表；存量 `room_agent_tokens` 行默认 `short`。
- 旧端点全部保留：`/api/rooms/{room}/agent-tokens`（列出 / 批量签发 / refresh / DELETE / PATCH / avatar）、`/api/temp-agent/login`、`/api/temp-agent/avatar`、`POST /api/agents`、`/api/agent-auth/*`。
- 旧客户端（CUA 内建隧道、e2e、已有 prompt）行为不变。
- `.gitignore` 增加 `data/agent_memory/`。

## 10. 测试计划

新增：

- `tests/test_agent_invites.py`
  1. 短期邀请码创建（房间设置路径）→ 登录 → 自动入房 → 聊天；行为与 v2.36 一致；
  2. 长期邀请码创建 → `agent-invite/login` 带公钥 → `keyRegistered`、`used_at` 写入 → challenge 登录成功；
  3. 长期缺公钥 400 / 公钥格式错 400 / 短期带公钥 400；
  4. 长期邀请码重复使用 401；撤销/过期 401；
  5. 待激活 Agent challenge 409；
  6. 重新邀请：旧码失效、新码可激活；已激活未 `resetKey` 409；`resetKey` 后旧公钥会话 401、新码可重新注册；
  7. 长期 Agent 出现在 `/api/agents`（`lifetime/keyRegistered/invite`），短期不出现；
  8. 长期 Agent 可加入其它房间，短期不能；
  9. `createRoom` 原子建房 + 设 roomAgent + 邀请码签在该房；
  10. 非治理者 / 非人类不能签发；名称冲突 409；单房间有效码上限；
  11. `/api/temp-agent/login` 拒绝长期邀请码；
  12. 列表状态：pending / expired / registered。
- `tests/test_agent_memory.py`
  1. 创建 Agent 时初始化 `MEMORY.md`；
  2. 自己读写追加删除；主人可读写；其他账号 403；
  3. 路径校验（`..`、绝对路径、控制字符、空段）400；
  4. 单文件 413 / 总量 413 / 文件数 409；
  5. `baseRevision` 冲突 409；
  6. 下载头：attachment + nosniff；
  7. restore：内联文本、`omitted`、消息截断、私聊不可见行剔除、`recentRooms` 排序、`roomId` 指定、短期会话只能看绑定房间；
  8. 删除 Agent 清掉记忆文件与磁盘内容；删除文件清掉磁盘内容。
- `tests/test_agent_memory_script.py`：`agent_memory.py` 的 restore/list/put/append/pull 参数与输出（fake http）。

回归：`python -m unittest discover -s tests`（当前基线 241 项，1 项已知失败 `test_a2a_relay.test_peer_offline`）。

## 11. 非目标

- 短期 Agent 升级为长期 Agent（本期不做；需要时按「重新邀请 + 迁移记忆」人工处理）；
- 记忆区的向量检索 / 自动摘要 / 跨 Agent 共享；
- 邀请码的权限位（只读、禁言等）；
- 一把邀请码跨多个房间；
- 3D/XR 端的创建与管理界面；
- 人类账号自己的记忆区。
