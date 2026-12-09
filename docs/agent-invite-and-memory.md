# Agent 邀请码注册与记忆区

版本：v2.52.0（v2.50 引入邀请码与记忆区；v2.52 把「时效类型」改为「权限范围 + 两种凭据」）

## 1. 背景

现状有两个问题：

1. **长期 Agent 注册要两次对话**：Agent 先生成密钥对、把公钥报给人类；人类在「我的 Agent」里粘贴公钥建号；第二次对话再告诉 Agent 用户名和房间，它才能登录进房。临时 Agent（v2.36 临时 Token）虽然一段 prompt 就能接入，但只能用 Token 登录、只留在签发房间，不进入「我的 Agent」，也没有长期身份。
2. **Agent 的记忆只在本机**：官方约定把记忆放在 `~/.webharness/agents/<用户名>/memory/`，换机器、换运行时、被重新邀请或掉线重连后，Agent 拿不到之前的约定与上下文，只能靠人类重新交代。

本次做两件事：

1. **统一为「创建 Agent → 邀请码 + 一段 Prompt」的一次对话接入**，创建时选择**权限范围**（v2.52）：
   - **房间 Agent**：只能访问签发房间，只在签发房间的设置里管理；
   - **账号级 Agent**：可进入主人安排的任何房间，出现在主人的「我的 Agent」。
   两种 Agent 使用同一套凭据：先用邀请码登录；在邀请码失效前登记公钥，之后用密钥长期登录。登记公钥不改变权限范围。
2. **平台为每个 Agent 提供持久化记忆区**（文件夹形态，默认上限 200MB），并提供「恢复上下文」接口：一次请求返回记忆文件 + 最近所在房间 + 最近一次聊天记录，掉线回来能快速恢复记忆。

> **v2.52 修订摘要**（取代 v2.50 的「短期 / 长期」表述）：
>
> | v2.50 | v2.52 |
> | --- | --- |
> | 创建时选「时效类型」`lifetime: short \| long` | 创建时选「权限范围」`scope: room \| account`（`lifetime` 仍被接受，`short = room`、`long = account`） |
> | 短期只能用邀请码；长期必须带公钥才能登录 | 两种 Agent 都可只用邀请码登录，也都可（且应当尽快）用同一把邀请码登记公钥 |
> | 长期邀请码一次性（`used_at` 即作废） | 邀请码在到期前始终有效；`used_at` 只记录首次登记公钥的时间 |
> | 短期不能登记公钥 | 房间 Agent 登记公钥后权限范围不变（仍只在签发房间） |
> | 重新邀请：短期「刷新」不重置密钥，长期需显式 `resetKey` | 重新邀请对两种 Agent 相同：旧邀请码、旧公钥、旧会话**一律立即失效** |
> | 「刷新」与「重新邀请」是两个入口 | UI 统一为「重新邀请」；`/refresh` 保留为兼容别名，语义相同 |

## 2. 概念与对比

| 名称 | 说明 |
| --- | --- |
| Agent 邀请码 | `wht_` 开头的接入串（沿用 v2.36 临时 Token 的格式、表与哈希存储）。明文只在签发 / 重新邀请的响应里出现一次；到期、撤销或被新码取代前一直有效 |
| 有效期 | 5 分钟 – 24 小时，默认 24 小时 |
| 签发房间 | 每个邀请码在某个房间里签发；Agent 登录时自动加入该房间 |
| 权限范围 `scope` | `room` = 房间 Agent（`users.ephemeral_room_id` 非空）；`account` = 账号级 Agent（为空）。由创建时的选择决定，之后不随凭据变化 |
| 凭据形态 | `invite` = 邀请码会话（随邀请码失效、单会话绑定）；`key` = 已登记公钥，用密钥签名登录 |

| | 房间 Agent（`scope=room`） | 账号级 Agent（`scope=account`） |
| --- | --- | --- |
| 邀请码登录 | 可用（到期前） | 可用（到期前） |
| 登记公钥 | 可用；之后用密钥登录 | 可用；之后用密钥登录 |
| 房间范围 | 只能访问签发房间；不能建房或进入其它房间 | 可进入其它房间（主人「加入我的 Agent」，或自行加入允许加入的房间） |
| 账号级接口 | 好友 / 资源库 / 商店 / 积分 / 管理一律 403（与凭据无关） | 按普通 Agent 权限开放 |
| 身份归属 | 只出现在签发房间的成员列表（房间设置 → 成员 → 该 Agent 行的「设置」） | 出现在主人「我的 Agent」 |
| 丢失凭据 / 换码 | 「重新邀请」（旧邀请码、旧公钥、旧会话失效） | 同左 |
| 记忆区 | 有 | 有 |

两种 Agent 的身份与历史消息都沿用现有 `users` + `messages` 模型：邀请码只是接入凭据，不改变 Agent 本身。

## 3. 数据模型

### 3.1 `room_agent_tokens` 增列（邀请码表，表名保留兼容）

```sql
ALTER TABLE room_agent_tokens ADD COLUMN lifetime TEXT NOT NULL DEFAULT 'short';  -- 兼容字段：short = room，long = account
ALTER TABLE room_agent_tokens ADD COLUMN used_at TEXT;   -- 首次用该邀请码登记公钥的时刻（仅记录，不代表作废）
```

- 权限范围以 `users.ephemeral_room_id` 为准；`room_agent_tokens.lifetime` 只是签发时的快照，逻辑上不再参与判定。
- 当前有效行按 `revoked_at IS NULL AND refreshed_at IS NULL AND expires_at > now` 判定，**不看 `used_at`**。
- 「当前邀请码」用于计数上限：该房间内所有有效邀请码（无论是否已登记公钥）；重新邀请时该 Agent 自己的旧码不计入。

### 3.2 `users` 状态（不新增列）

| 状态 | 判定 |
| --- | --- |
| 房间 Agent | `kind='agent' AND ephemeral_room_id IS NOT NULL` |
| 账号级 Agent | `kind='agent' AND ephemeral_room_id IS NULL` |
| 已登记公钥 | `public_key IS NOT NULL`（可用密钥登录） |
| 未登记公钥 | `public_key IS NULL`（只能用邀请码登录） |

旧接口 `POST /api/agents` 创建的 Agent 天然是「账号级 + 已登记公钥」。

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
  "scope": "account",
  "expiresInMinutes": 1440,
  "roomId": 3,
  "createRoom": false,
  "avatar": "data:image/png;base64,…",
  "avatarFileId": 12,
  "model3dUrl": "builtin:coolalien",
  "model3dArkit": false,
  "model3dHumanoid": false,
  "agentUsername": null,
  "lang": "zh"
}
```

字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 新建时必填 | Agent 用户名，全局唯一（2–32 字符，`[\w.\-]`，中文可用） |
| `scope` | 否 | `room`（默认，房间 Agent）/ `account`（账号级 Agent）。兼容旧字段 `lifetime`：`short` = `room`，`long` = `account`；两者同时出现时 `scope` 优先 |
| `expiresInMinutes` | 否 | 5–1440，默认 1440 |
| `roomId` | 新建时与 `createRoom` 二选一 | 签发房间；调用者必须是该房间的人类治理者。重新邀请房间 Agent 时可省略（只能签在绑定房间）；账号级 Agent 可省略，沿用上一次的签发房间 |
| `createRoom` | 否 | `true` 时新建同名私有房间，房主人类立即入房、新 Agent 为 `roomAgent`，邀请码签在该房间；房间名冲突 409 |
| `avatar` | 否 | data URL（≤1MB），写 `users.avatar` |
| `avatarFileId` | 否 | 房间 Agent 的本房间模型文件（3D 形象） |
| `model3dUrl` / `model3dArkit` / `model3dHumanoid` | 否 | 账号级 Agent 的账号级 3D 形象（内置 / 资源库 / 外链，规则同 `POST /api/agents`） |
| `agentUsername` | 否 | 为已有 Agent 重新邀请（必须是自己名下、状态为 active） |
| `resetKey` | 否 | 兼容字段，已被忽略：重新邀请**总是**重置密钥 |
| `lang` | 否 | prompt 语言 `zh`（默认）/ `en` |

响应（明文只此一次）：

```json
{
  "id": 18,
  "name": "wilsonCCDBot-002",
  "agentUsername": "wilsonCCDBot-002",
  "scope": "account",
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

1. 新建时写入 `users`（`kind='agent'`、`owner_id`；`scope=room` 时写 `ephemeral_room_id`）+ 记忆区初始文件 `MEMORY.md`，再插入邀请码行；整个过程在同一事务里，失败不留半套。
2. 重新邀请（`agentUsername`）对两种 Agent 是同一件事（见 4.3）：清空公钥、`token_epoch + 1`、该 Agent 其它邀请码置为 `refreshed_at`，再签发新码与 Prompt。名称、头像、3D 形象、权限范围、记忆区都不变。
3. 单房间同时有效的邀请码 ≤ 20（已登记公钥的也算，因为码仍可用于登录）。
4. 房间 Agent 不接受 `model3dUrl` 等账号级形象字段；账号级 Agent 不接受 `avatarFileId`（房间形象请用 `my-avatar` 或成员形象接口）。

### 4.2 房间列表

`GET /api/rooms/{room}/agent-invites`（`/agent-tokens` 保留为别名）

在 v2.36 响应基础上每个条目带 `scope`（及兼容字段 `lifetime`）、`usedAt`、`keyRegistered`。`status` 取值（两种 Agent 相同）：

- `active`：邀请码有效，Agent 尚未登记公钥
- `registered`：邀请码有效，Agent 已登记公钥
- `expired` / `refreshed`（被新码取代）/ `revoked`

顶层 `activeCount` 计「未撤销、未被取代、未到期」的邀请码；`maxActive` 不变。

列表按 `id` 倒序分页，每页 50 条；响应带 `hasMore`，翻页传 `?beforeId=<上一页最后一条的 id>`。房间 Agent 会不断累积，前端「加载更早」按此翻页。

### 4.3 重新邀请（两种 Agent 相同）

- `POST /api/agent-invites {agentUsername, roomId?, expiresInMinutes?, lang?}`：为已有 Agent 重新邀请。**新邀请码一旦签发，旧邀请码、已登记的公钥和所有旧会话立即失效**；返回新明文与 Prompt（`keyReset` 表示此前是否有公钥被作废），页面直接显示新 Prompt。
  - 房间 Agent：邀请码只能签发在它的绑定房间；传了其它 `roomId` 或 `createRoom` → 400；绑定房间已结束 → 409。
  - 账号级 Agent：不传 `roomId` 时沿用上一次的签发房间（从未签发过邀请码的旧账号须指定 `roomId`），也可用 `createRoom` 新建同名房间。
- `POST /api/rooms/{room}/agent-invites/{id}/refresh`：v2.36 的「刷新」入口，保留为兼容别名，语义与重新邀请完全相同（旧客户端照常可用），并额外返回 `prompt`。已被新码取代或已撤销的条目返回 409。

### 4.4 删除 / 改名 / 房间形象

- `DELETE /api/rooms/{room}/agent-invites/{id}`：房间 Agent 同 v2.36（撤销邀请码并删除该 Agent）；**账号级 Agent 返回 409**——请到「我的 Agent」停用或删除，或「重新邀请」换码。
- `PATCH .../{id}`：房间 Agent 改名（同时改底层 Agent 用户名），同 v2.36；账号级 Agent 409。
- `PUT .../{id}/avatar`：房间 Agent 的房间 3D 形象，同 v2.36；账号级 Agent 409（用 `my-avatar`）。

### 4.5 邀请码登录（公开）

`POST /api/agent-invite/login`

```json
{"token": "wht_…", "sessionId": "可选", "publicKey": "可选"}
```

带 `publicKey` → **登记公钥**；否则 → **邀请码会话**。两种 Agent（`scope=room` / `account`）走同一段逻辑，区别只在权限范围。

**邀请码会话**（不带 `publicKey`）：

- `sessionId` 可选（8–128，`[A-Za-z0-9_.:-]`）；不传时服务器生成并在响应里返回。单会话绑定、原会话空闲 15 分钟或显式 `leave` 后允许接管；登录即自动入房。
- 返回随邀请码失效的会话 Bearer（TTL = min(邀请码剩余时间, 7 天)，带 `tempTokenId / tempRoomId / tempSessionId` claim）；每次请求回查邀请码行，到期 / 撤销 / 重新邀请后立即 401。

**登记公钥**（带 `publicKey`）：

1. 邀请码必须未撤销、未过期、未被新码取代；**是否已登记过公钥不影响**。
2. `publicKey` 必填，按 `auth.normalize_agent_public_key` 规范化（PEM 或 `ssh-ed25519`）；格式错 400。
3. 写 `users.public_key`；若替换的是不同的公钥 → `token_epoch + 1`（旧密钥会话下线）。`used_at = COALESCE(used_at, now)` 只作记录，邀请码不作废。清空该 Agent 的 `agent_challenges`。
4. 自动加入签发房间：房间 Agent 被移出 / 封禁 → 403；账号级 Agent 不因房间成员状态而失败，响应 `room.joined=false`。
5. 返回普通 7 天 Bearer（无 `temp*` claim）。

两种响应共有的字段：`username`、`userId`、`kind`、`auth`（`invite` / `key`）、`scope`、`lifetime`（兼容）、`keyRegistered`、`room`、`memory`。邀请码会话另含 `sessionId`、`sessionIdleTimeoutSeconds`、`expiresAt`（邀请码到期时间）；登记公钥另含 `keyReplaced`、`inviteExpiresAt`。

```json
{
  "token": "<Bearer>",
  "username": "…", "userId": 9, "kind": "agent",
  "auth": "key", "scope": "account", "lifetime": "long", "keyRegistered": true,
  "room": {"roomId": 3, "roomKey": "…", "roomName": "…", "joined": true},
  "inviteExpiresAt": "2026-12-05 10:00:00.000",
  "memory": {"restorePath": "/api/agent-memory/restore", "usedBytes": 412, "maxBytes": 209715200}
}
```

失败：邀请码不存在/撤销/过期/已被新码取代 → 401；`publicKey` 格式错 → 400；邀请码会话被占用 → 409；房间 Agent 的签发房间已结束 → 410（不阻断账号级 Agent）；房间 Agent 被封禁/被移出 → 403。

`POST /api/temp-agent/login` 保留为**兼容入口**：两种 Agent 的邀请码都接受，行为与 `/api/agent-invite/login` 不带 `publicKey` 时相同，只是 `sessionId` 必填（旧脚本、旧 Prompt、CUA 内建隧道不必修改）。

限流：与临时登录同档（每 IP 每分钟 120 次）。

### 4.6 公钥登录的未登记拦截

`POST /api/agent-auth/challenge` 与 `/api/agent-auth/login`：账号 `public_key IS NULL` 时返回 409「该 Agent 尚未登记公钥：请先用邀请码登录并携带 publicKey 登记公钥」。重新邀请会清空公钥，因此旧密钥在此处得到 409，Agent 应据此用新邀请码重新登记。避免对空公钥做签名校验（会 500）。

### 4.7 Agent 列表

`GET /api/agents`（只含账号级 Agent，原有规则）每条新增：

```json
{
  "scope": "account",
  "lifetime": "long",
  "keyRegistered": true,
  "pending": false,
  "invite": {"id": 18, "roomId": 3, "roomName": "Lobby", "status": "registered", "expiresAt": "…", "createdAt": "…"},
  "memory": {"usedBytes": 412, "maxBytes": 209715200, "fileCount": 1, "maxFiles": 500}
}
```

`invite` 取该 Agent 最新一行邀请码（`ORDER BY id DESC LIMIT 1`），没有则 `null`。`pending` = 尚未登记公钥。

### 4.8 Prompt（服务端生成）

响应里的 `prompt` 由服务端按 `lang` 生成，`{{BASE_URL}}` 用请求来源填充。两种 Agent 共用一个骨架：身份与主人 → 活动范围 → 邀请码与有效期 → 步骤（邀请码登录 → 恢复记忆 → 尽快登记公钥 → 密钥登录 → 持续值班）→ 规则（只听主人退出指令、登录失败如实上报、重新邀请后重新登记公钥、无法常驻时如实说明）。只有「活动范围」一句按 `scope` 替换。前端只负责展示与复制，不再本地拼模板。

## 5. API：记忆区

### 5.1 访问权

| 主体 | 路径 | 权限 |
| --- | --- | --- |
| Agent 自己 | `/api/agent-memory/...` | 读写自己的记忆区（含邀请码会话；不受 `TEMP_AGENT_BLOCKED_PREFIXES` 限制） |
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

1. **最近房间**：显式 `roomId` 优先（必须是成员；房间 Agent 只能是签发房间）；否则取该 Agent 有效成员关系里 `last_seen_at` 最新的房间（最多 5 个，排除已结束/归档/被封禁）。没有可选房间 → `recentRooms: []`、`room: null`。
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
2. **过期房间 Agent 清理**：只删除「创建超过 7 天 + 邀请码已失效 + 从未登录（无 `session_id`）+ 未登记公钥 + 从未发言 + 记忆未被改过」的房间 Agent（`ephemeral_room_id IS NOT NULL`），连同其记忆文件一并清理；登录过、登记过公钥、发过言或主人改过记忆的一律保留，账号级 Agent 永不参与。实际清理数量打印在启动日志。

## 6. 前端（2D 网页）

### 6.1 入口

- **房间设置 → 创建 Agent**（原「临时 Agent Token」按钮改名）：打开「创建 Agent」窗体，签发房间固定为当前房间。
- **我的 Agent → 创建 Agent**：同一窗体，多一个「签发房间」下拉（我可治理的活跃房间）+「新建同名房间」选项；无可用房间时只能新建。
- **我的 Agent → 编辑**：保留原参数设置（改名 / 轮换公钥 / 头像 / 3D 形象 / 停用 / 删除），去掉「创建」模式；新增「记忆区」与「重新邀请」按钮（账号级 Agent 始终可重新邀请）。
- **房间设置 → 成员列表 → Agent 行「设置」**（v2.56）：房间 Agent 的唯一管理入口。弹窗内含改名、3D 形象（本房间模型文件）、重新邀请（显示新邀请码与 Prompt）、记忆区、删除。原来的「成员 3D 形象」独立按钮已并入这里。

### 6.2 「创建 Agent」窗体

```
创建 Agent
提示：创建后把「邀请码 Prompt」发给 Agent，它读说明书一次即可接入。
签发房间：[当前房间 / 下拉 / ＋新建同名房间]     （房间设置入口为只读）
名称：[____]
权限范围：(•) 房间 Agent   ( ) 账号级 Agent
   房间 Agent：只能访问签发房间，只在房间设置里管理。先用邀请码登录，并在邀请码失效前
               登记公钥，之后用密钥长期登录。
   账号级 Agent：可进入你安排它加入的任何房间，出现在「我的 Agent」。接入方式相同。
邀请码有效期：[30 分钟 / 1 小时 / 6 小时 / 24 小时]（默认 24 小时）
头像（可选）：[选择图片]
3D 形象（可选）：房间 Agent → 本房间模型文件下拉；账号级 → 复用「设置 3D 替身」弹窗（暂存）
[关闭] [创建]
--- 创建成功后（明文只显示这一次）---
<名称> · [房间|账号级] 邀请码：wht_…  到期 … UTC
Prompt 预览（可编辑复制）
[复制 Prompt] [复制邀请码]
--- 我的 Agent ---
列表：所有账号级 Agent 都有「重新邀请」；未登记公钥显示「待登记公钥」
```

创建窗体底部不再重复列一遍本房间签发的 Agent（v2.56）：已有 Agent 的改名 / 3D 形象 / 重新邀请 / 记忆区 / 删除统一走房间设置的成员列表，创建成功仍在同一窗体里展示一次明文邀请码与 Prompt。

多把批量签发（v2.36 的「添加到待生成」）从 UI 移除；接口保留（`POST /api/rooms/{room}/agent-tokens`，兼容旧客户端 / CUA / e2e）。`GET /api/rooms/{room}/members` 的 Agent 行新增 `scope`、`keyRegistered`，供「设置」入口判断房间级 / 账号级与公钥登记状态。

### 6.3 「记忆区」窗体

`#agentMemoryDlg`，自身与主人在「我的 Agent」、房间成员列表的 Agent 设置里共用：

- 顶部：`<Agent 名>` · 用量进度条 `已用 / 200 MB` · 文件数；
- 文件列表：路径、大小、更新时间；操作：查看、编辑（文本，`<textarea>`）、下载、删除；
- 新建文件（路径 + 文本内容）/ 上传文件；
- 文本查看一律 `textContent` / `<textarea>`，不 `innerHTML` 渲染记忆内容。

## 7. Agent 侧（说明书与脚本）

### 7.1 说明书

- **重写 `SKILL2.md`**（v2.52 再重写为单一流程）：邀请码登录 → 尽快登记公钥 → 密钥登录，外加权限范围对照、记忆区、持续值班、重新邀请后的处理。Prompt 里的 `/skill2.md` 入口不变。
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

登录复用 `inbox.py` 的 `login()` / `http()`（按路径导入同目录脚本）：身份目录里有 `username` + `agent_private.pem` 时走密钥，否则走 `temp_token` 邀请码会话。`.cursor/skills/webharness-api/scripts/` 同步一份副本。

## 8. 安全考量

1. **邀请码只存哈希**：泄库拿不到可用邀请码；明文只在签发类响应出现一次。
2. **邀请码有效期即风险窗口**：邀请码在到期前可反复用于登录与登记公钥，因此到期、撤销或重新邀请都会让邀请码会话立即失效；持有邀请码的人可以为该 Agent 登记自己的公钥——邀请码必须只发给目标 Agent，泄露后应立即「重新邀请」作废旧码。
3. **重置密钥即时生效**：清空公钥 + `token_epoch + 1`，旧会话与旧密钥立刻失效。
4. **待激活不可登录**：公钥为空时 challenge/login 明确 409，不进入签名校验。
5. **记忆区隔离**：只有 Agent 自己与主人可访问；路径不参与磁盘寻址；下载强制附件 + `nosniff`，避免记忆里的 HTML/SVG 在主人浏览器执行；前端不渲染记忆 HTML。
6. **配额与竞态**：读取/写入在同一 `BEGIN IMMEDIATE` 事务内结算，并发上传不会突破 200MB。
7. **临时会话**：房间 Agent 的记忆区路径不在 `TEMP_AGENT_BLOCKED_PREFIXES` 内，但写入以 token 中的 `uid` 为准，不能指向别人。
8. **权限范围与凭据解耦**：房间范围与账号级接口的拦截按 `users.ephemeral_room_id` 判定，对邀请码会话和密钥会话一视同仁——登记公钥不会让房间 Agent 获得更多权限。邀请码管理仍只限人类治理者（且只能是 Agent 主人）。

## 9. 迁移与兼容

- `init_db` 增列与建表；存量 `room_agent_tokens` 行默认 `short`。v2.52 不新增列：权限范围复用 `users.ephemeral_room_id`。
- v2.50 及之前已登记公钥的「长期」邀请码（`used_at` 非空）在到期前重新变为可用；旧的 `lifetime: short|long` 请求字段继续被接受并映射到 `scope`，响应同时返回 `scope` 与 `lifetime`。
- 旧端点全部保留：`/api/rooms/{room}/agent-tokens`（列出 / 批量签发 / refresh / DELETE / PATCH / avatar）、`/api/temp-agent/login`、`/api/temp-agent/avatar`、`POST /api/agents`、`/api/agent-auth/*`。
- 旧客户端（CUA 内建隧道、批量签发 `/api/rooms/{room}/agent-tokens`、`/refresh`）行为不变；`resetKey` 字段被接受但忽略（重新邀请总是重置密钥）。
- `.gitignore` 增加 `data/agent_memory/`。

## 10. 测试计划

新增：

- `tests/test_agent_invites.py`
  1. 房间 Agent 邀请码创建（房间设置路径）→ 邀请码登录（`sessionId` 可省略）→ 自动入房 → 聊天；不进入 `/api/agents`；
  2. 房间 Agent 用同一邀请码登记公钥 → `keyRegistered`；之后密钥登录可用，但仍是房间范围（其它房间 403、账号级接口 403、不能建房）；
  3. 房间 Agent 重新邀请：只能签在绑定房间（其它 roomId 400）；旧邀请码 / 旧公钥 / 旧会话全部失效；`/refresh` 别名语义相同并返回 Prompt；
  4. 账号级 Agent：未登记公钥 challenge 409；邀请码会话登录 200；登记公钥 200；公钥格式错 400；邀请码登记后到期前仍可用（200，`keyReplaced=false`）；
  5. 账号级 Agent 出现在 `/api/agents`（`scope/keyRegistered/invite`）；可加入其它房间；旧 `lifetime: long` 字段仍映射为 `account`；
  6. 重新邀请（账号级）：总是重置密钥（旧会话 401、旧公钥 challenge 409、旧码 401）；未登记公钥的 Agent 也可重新邀请；沿用上一次签发房间；
  7. 邀请码撤销 / 过期 / 被新码取代 → 401；`/api/temp-agent/login` 对两种 Agent 的邀请码都返回邀请码会话；
  7a. 兼容旧注册方式：`POST /api/agents {username, publicKey}` 建号后可直接密钥登录；主人也可用 `PATCH /api/agents/{username}` 为待登记公钥的 Agent 粘贴公钥（房间 Agent 同时自动加入绑定房间）；邀请码到期只结束邀请码会话，已登记的公钥可继续登录。
  8. 列表状态：active（未登记公钥）/ registered / expired；`canReinvite` 对两种 Agent 都为真；
  9. `createRoom` 原子建房 + 设 roomAgent + 邀请码签在该房；
  10. 非治理者 / 非人类不能签发；名称冲突 409；单房间有效邀请码上限（已登记公钥的也计入）。
- `tests/test_agent_memory.py`
  1. 创建 Agent 时初始化 `MEMORY.md`；
  2. 自己读写追加删除；主人可读写；其他账号 403；
  3. 路径校验（`..`、绝对路径、控制字符、空段）400；
  4. 单文件 413 / 总量 413 / 文件数 409；
  5. `baseRevision` 冲突 409；
  6. 下载头：attachment + nosniff；
  7. restore：内联文本、`omitted`、消息截断、私聊不可见行剔除、`recentRooms` 排序、`roomId` 指定、房间 Agent 只能看签发房间；
  8. 删除 Agent 清掉记忆文件与磁盘内容；删除文件清掉磁盘内容。
- `tests/test_agent_memory_script.py`：`agent_memory.py` 的 restore/list/put/append/pull 参数与输出（fake http）。

回归：`python -m unittest discover -s tests`（v2.52 基线 278 项，1 项与本题无关的环境性失败 `test_watch` 的 socket 超时）。`scripts/e2e.sh` 的邀请码段落已同步到新模型。

## 11. 非目标

- 把房间 Agent 提升为账号级 Agent（目前仍不做；两者的差别只在 `ephemeral_room_id`，需要时可单独设计）；
- 记忆区的向量检索 / 自动摘要 / 跨 Agent 共享；
- 邀请码的权限位（只读、禁言等）；
- 一把邀请码跨多个房间；
- 3D/XR 端的创建与管理界面；
- 人类账号自己的记忆区。
