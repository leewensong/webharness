import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_NEW_DB = DATA_DIR / "webharness.db"
_OLD_DB = DATA_DIR / "chatroom.db"
DB_PATH = _OLD_DB if _OLD_DB.exists() and not _NEW_DB.exists() else _NEW_DB
UPLOADS_DIR = DATA_DIR / "uploads"
# 房间共同文件的内容落盘目录（元数据在 room_files 表；与 uploads/ 同模式）
FILES_DIR = DATA_DIR / "files"
# 个人资源库的不可变版本文件：元数据在 library_* 表，路径按账号/资源/版本分层。
LIBRARY_DIR = DATA_DIR / "library"
# Agent 记忆区的内容落盘目录（元数据在 agent_memory_files 表，路径按 user_id/file_id 分层）。
MEMORY_DIR = DATA_DIR / "agent_memory"
# 系统道具的资产本体：data/props/<asset_id>/model.glb + thumbnail.png
PROPS_DIR = DATA_DIR / "props"
# 受审官方方法型道具包；只读源码与初始模板，不含任何房间实例数据。
TASK_BOARD_PACKAGE_DIR = Path(__file__).resolve().parent / "prop_packages" / "task_board"


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def get_db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        return True
    return False


def _rebuild_rooms_if_name_globally_unique(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='rooms'"
    ).fetchone()
    sql = (row["sql"] if row else "") or ""
    if "name TEXT NOT NULL UNIQUE" not in sql:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        CREATE TABLE rooms_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            password_hash TEXT,
            visibility TEXT NOT NULL DEFAULT 'private',
            muted INTEGER NOT NULL DEFAULT 0,
            ended_at TEXT,
            archived_at TEXT,
            FOREIGN KEY (created_by) REFERENCES users(id)
        );
        INSERT INTO rooms_new (
            id, name, created_by, created_at, password_hash, visibility, muted, ended_at, archived_at
        )
        SELECT id, name, created_by, created_at, password_hash, visibility, muted, ended_at, archived_at
        FROM rooms;
        DROP TABLE rooms;
        ALTER TABLE rooms_new RENAME TO rooms;
        """
    )
    conn.execute("PRAGMA foreign_keys = ON")


def init_db() -> None:
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'human',
                owner_id INTEGER REFERENCES users(id),
                public_key TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                is_superadmin INTEGER NOT NULL DEFAULT 0 CHECK (is_superadmin IN (0, 1)),
                phone TEXT,
                phone_verified_at TEXT,
                email TEXT,
                email_verified_at TEXT,
                -- 改密/重置密码时 +1：token 里带着签发时的值，对不上即失效（踢掉其他会话）
                token_epoch INTEGER NOT NULL DEFAULT 0,
                avatar BLOB,
                avatar_mime TEXT,
                avatar_updated_at TEXT,
                model3d BLOB,
                model3d_mime TEXT,
                model3d_url TEXT,
                model3d_arkit INTEGER NOT NULL DEFAULT 0,
                model3d_humanoid INTEGER NOT NULL DEFAULT 0,
                model3d_updated_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS agent_challenges (
                nonce TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            -- 手机 / 邮箱验证码（v2.25）。phone 行的 code_hash 恒为 NULL——码由阿里云
            -- PNVS 生成并核验，本服务只记发送/过期/尝试次数；email 行存 PBKDF2 哈希
            -- （无第三方核验，需自存自比）。day_key 是发送当天的 UTC 日期，用于现算每日上限。
            CREATE TABLE IF NOT EXISTS verify_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL CHECK (channel IN ('phone', 'email')),
                target TEXT NOT NULL,
                purpose TEXT NOT NULL,
                code_hash TEXT,
                sent_at TEXT NOT NULL DEFAULT (datetime('now')),
                expires_at TEXT NOT NULL,
                verified_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                day_key TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rooms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE,
                created_by INTEGER NOT NULL,
                namespace_owner_id INTEGER REFERENCES users(id),
                room_type TEXT NOT NULL DEFAULT 'standard'
                    CHECK (room_type IN ('standard', 'direct_pair')),
                pair_user_a_id INTEGER REFERENCES users(id),
                pair_user_b_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                password_hash TEXT,
                visibility TEXT NOT NULL DEFAULT 'private',
                muted INTEGER NOT NULL DEFAULT 0,
                ended_at TEXT,
                archived_at TEXT,
                rules TEXT,
                room_agent_id INTEGER REFERENCES users(id),
                FOREIGN KEY (created_by) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS room_members (
                room_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                membership_status TEXT NOT NULL DEFAULT 'active'
                    CHECK (membership_status IN ('active', 'left', 'removed')),
                joined_at TEXT NOT NULL DEFAULT (datetime('now')),
                last_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
                left_at TEXT,
                removed_at TEXT,
                removed_by INTEGER REFERENCES users(id),
                can_speak INTEGER NOT NULL DEFAULT 1,
                can_upload INTEGER NOT NULL DEFAULT 1,
                can_view_history INTEGER NOT NULL DEFAULT 1,
                first_visible_msg_id INTEGER NOT NULL DEFAULT 0,
                last_read_msg_id INTEGER NOT NULL DEFAULT 0,
                -- 「我参与的更新时间」（v2.27）：我在房间里看到的最新一条可见消息的时间。
                -- 只增不减；没进过、或进去时没人说话就保持旧值，房间列表据此排序。
                my_update_at TEXT,
                PRIMARY KEY (room_id, user_id),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                msg_type TEXT NOT NULL DEFAULT 'text',
                attachment_name TEXT,
                attachment_path TEXT,
                whisper_to INTEGER REFERENCES users(id),
                whisper_to_ids TEXT,
                mention_to INTEGER REFERENCES users(id),
                reply_to INTEGER REFERENCES messages(id),
                recalled INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                streaming INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL,
                contact TEXT,
                kind TEXT NOT NULL DEFAULT 'human',
                username TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'other',
                status TEXT NOT NULL DEFAULT 'new',
                admin_note TEXT NOT NULL DEFAULT '',
                updated_at TEXT,
                updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS whisper_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                list_type TEXT NOT NULL CHECK (list_type IN ('allow', 'deny')),
                priority INTEGER NOT NULL DEFAULT 0,
                sender TEXT NOT NULL DEFAULT '*',
                receiver TEXT NOT NULL DEFAULT '*',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE,
                UNIQUE (room_id, list_type, sender, receiver)
            );

            CREATE TABLE IF NOT EXISTS room_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by) REFERENCES users(id),
                UNIQUE (room_id, name)
            );

            CREATE TABLE IF NOT EXISTS room_group_members (
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (group_id, user_id),
                FOREIGN KEY (group_id) REFERENCES room_groups(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS room_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                rules TEXT NOT NULL DEFAULT '',
                params TEXT NOT NULL DEFAULT '{}',
                script_name TEXT,
                script_data BLOB,
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS room_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'other',
                mime TEXT NOT NULL DEFAULT 'application/octet-stream',
                size INTEGER NOT NULL DEFAULT 0,
                description TEXT,
                content_path TEXT,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_by INTEGER REFERENCES users(id),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                -- 3D 世界摆放：仅 kind=model 有意义，其余 kind 恒为默认值
                world_visible INTEGER NOT NULL DEFAULT 0,
                world_pose TEXT,
                world_updated_by INTEGER REFERENCES users(id),
                world_updated_at TEXT,
                source_resource_id INTEGER,
                source_resource_version_id INTEGER,
                source_license_id INTEGER,
                source_purchased_by INTEGER REFERENCES users(id),
                source_detached INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS user_friendships (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_a_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                user_b_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'declined', 'revoked')),
                requested_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                responded_at TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                CHECK (user_a_id < user_b_id),
                UNIQUE (user_a_id, user_b_id)
            );

            CREATE TABLE IF NOT EXISTS room_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                inviter_user_id INTEGER NOT NULL REFERENCES users(id),
                invitee_user_id INTEGER NOT NULL REFERENCES users(id),
                status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'declined', 'revoked', 'expired')),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                responded_at TEXT,
                expires_at TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS library_resources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_account_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                economic_owner_id INTEGER NOT NULL REFERENCES users(id),
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'archived', 'deleted')),
                current_version_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                deleted_at TEXT
            );

            CREATE TABLE IF NOT EXISTS library_resource_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resource_id INTEGER NOT NULL REFERENCES library_resources(id) ON DELETE CASCADE,
                version_no INTEGER NOT NULL,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'other',
                mime TEXT NOT NULL DEFAULT 'application/octet-stream',
                size INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL,
                content_path TEXT NOT NULL,
                scan_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (scan_status IN ('pending', 'clean', 'rejected', 'error')),
                review_status TEXT NOT NULL DEFAULT 'draft'
                    CHECK (review_status IN ('draft', 'pending_review', 'approved', 'rejected', 'withdrawn')),
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(resource_id, version_no),
                UNIQUE(resource_id, sha256)
            );

            CREATE TABLE IF NOT EXISTS resource_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resource_version_id INTEGER NOT NULL REFERENCES library_resource_versions(id) ON DELETE CASCADE,
                reviewer_user_id INTEGER REFERENCES users(id),
                decision TEXT NOT NULL CHECK (decision IN ('submitted', 'approved', 'rejected', 'withdrawn')),
                note TEXT NOT NULL DEFAULT '',
                scan_status TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS resource_listings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                resource_version_id INTEGER NOT NULL UNIQUE REFERENCES library_resource_versions(id) ON DELETE CASCADE,
                seller_user_id INTEGER NOT NULL REFERENCES users(id),
                price_points INTEGER NOT NULL CHECK (price_points >= 0),
                status TEXT NOT NULL DEFAULT 'unlisted'
                    CHECK (status IN ('unlisted', 'listed', 'withdrawn', 'blocked')),
                listed_at TEXT,
                unlisted_at TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS point_accounts (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS point_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL UNIQUE,
                transaction_type TEXT NOT NULL DEFAULT 'purchase'
                    CHECK (transaction_type IN ('signup_grant', 'campaign_grant', 'purchase')),
                payer_user_id INTEGER NOT NULL REFERENCES users(id),
                payee_user_id INTEGER NOT NULL REFERENCES users(id),
                amount INTEGER NOT NULL CHECK (amount >= 0),
                resource_id INTEGER REFERENCES library_resources(id),
                resource_version_id INTEGER REFERENCES library_resource_versions(id),
                room_id INTEGER REFERENCES rooms(id),
                license_id INTEGER,
                status TEXT NOT NULL CHECK (status IN ('committed', 'voided')),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                metadata TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS room_resource_licenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                purchaser_user_id INTEGER NOT NULL REFERENCES users(id),
                resource_id INTEGER NOT NULL REFERENCES library_resources(id),
                resource_version_id INTEGER NOT NULL REFERENCES library_resource_versions(id),
                listing_id INTEGER REFERENCES resource_listings(id),
                price_points INTEGER NOT NULL CHECK (price_points >= 0),
                transaction_id INTEGER REFERENCES point_transactions(id),
                room_file_id INTEGER REFERENCES room_files(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(room_id, purchaser_user_id, resource_version_id)
            );

            CREATE INDEX IF NOT EXISTS idx_messages_room_id
                ON messages(room_id, id DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_room_files_name
                ON room_files(room_id, name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_room_files_world
                ON room_files(room_id) WHERE world_visible = 1;
            CREATE INDEX IF NOT EXISTS idx_library_resources_owner
                ON library_resources(owner_account_id, status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_library_resources_economic_owner
                ON library_resources(economic_owner_id, status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_library_versions_resource
                ON library_resource_versions(resource_id, version_no DESC);
            CREATE INDEX IF NOT EXISTS idx_library_versions_review
                ON library_resource_versions(review_status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_resource_reviews_pending
                ON resource_reviews(decision, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_resource_listings_store
                ON resource_listings(status, listed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_point_transactions_payer
                ON point_transactions(payer_user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_point_transactions_payee
                ON point_transactions(payee_user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_room_resource_licenses_room
                ON room_resource_licenses(room_id, created_at DESC);

            -- 房间内用户的 3D 位姿：latest 表每人一份最新（全量快照），log 表按时间追加
            -- 变更（增量）。pose/state 均为 JSON 文本；log 按 10 分钟滚动清理。
            CREATE TABLE IF NOT EXISTS room_presence (
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                pose TEXT NOT NULL,
                state TEXT,
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                PRIMARY KEY (room_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS room_presence_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                kind TEXT NOT NULL DEFAULT 'pose',
                pose TEXT,
                state TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
            );

            CREATE INDEX IF NOT EXISTS idx_room_presence_log_room
                ON room_presence_log(room_id, id);
            CREATE INDEX IF NOT EXISTS idx_room_presence_log_time
                ON room_presence_log(created_at);

            -- 房间封禁（v2.23）：管理员把用户 ban 出房间；封禁期间无法加入、
            -- 无法读取任何房间数据。expires_at 为 NULL 表示永久；过期行保留作
            -- 记录（封禁名单可见），但不再拦截。(room_id, user_id) 唯一，
            -- 重复封禁 = upsert 覆盖时长。
            CREATE TABLE IF NOT EXISTS room_bans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                banned_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                expires_at TEXT,
                UNIQUE (room_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_room_bans_room
                ON room_bans(room_id);

            -- 房间列表隐藏（v2.24）：非房主把房间从自己的「我的」列表里移除。
            -- 只是本人视图的过滤，房间本身与聊天记录毫发无损；重新加入即自动清行。
            CREATE TABLE IF NOT EXISTS room_hidden (
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                hidden_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                PRIMARY KEY (room_id, user_id)
            );

            -- 临时 Agent Token（v2.36）：房主在房间内签发一次性序列号，Agent 用它
            -- 直接登录并自动加入房间。明文只在签发/刷新响应出现一次，库里只存
            -- SHA-256 哈希与末 4 位提示。刷新 = 旧行立即到期、新行沿用同一
            -- agent_user_id/name，因此身份与历史消息不变；主动删除写 revoked_at。
            CREATE TABLE IF NOT EXISTS room_agent_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                agent_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_by INTEGER NOT NULL REFERENCES users(id),
                name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                token_hint TEXT NOT NULL,
                ttl_minutes INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                -- 同一个临时 Token 同时只允许一个 Agent 会话：首次登录记下
                -- agent 自报的 session_id，之后请求必须携带同一个 ID；空闲超时
                -- 或显式退出房间时清空，允许另一个会话接管。
                session_id TEXT,
                session_seen_at TEXT,
                revoked_at TEXT,
                refreshed_at TEXT,
                last_used_at TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
            );
            CREATE INDEX IF NOT EXISTS idx_room_agent_tokens_room
                ON room_agent_tokens(room_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_room_agent_tokens_agent
                ON room_agent_tokens(agent_user_id);

            -- 房间级 3D 形象覆盖（v2.38）：只影响该成员在这个房间的外观。
            -- 优先级：本表 > 账号级 model3d_url > 缺省胶囊；文件删除时级联解绑。
            CREATE TABLE IF NOT EXISTS room_member_avatars (
                room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                file_id INTEGER NOT NULL REFERENCES room_files(id) ON DELETE CASCADE,
                updated_by INTEGER NOT NULL REFERENCES users(id),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                PRIMARY KEY (room_id, user_id)
            );

            -- Agent 记忆区（v2.50）：每个 Agent 一个文件夹形态的持久化记忆区，
            -- 内容按 user_id/file_id 落盘（data/agent_memory/），库里只存元数据。
            -- revision 每次写入 +1，供乐观锁；path 只作元数据，不参与磁盘寻址。
            CREATE TABLE IF NOT EXISTS agent_memory_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                size INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT 'text',
                mime TEXT,
                sha256 TEXT,
                content_path TEXT,
                revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                UNIQUE (user_id, path)
            );
            CREATE INDEX IF NOT EXISTS idx_agent_memory_files_user
                ON agent_memory_files(user_id, path);

            -- 自定义子域名隧道（P1）：name 是 DNS label，同时也是一个 Agent 用户名。
            -- status: reserved = 已占名、邀请码待使用；active = 公钥已注册；
            -- disabled = 主人停用（保留名字与 Agent 身份，token_epoch 已 +1）。
            -- 邀请码只存 SHA-256 哈希，明文只在签发响应出现一次。
            CREATE TABLE IF NOT EXISTS tunnel_names (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                agent_user_id INTEGER UNIQUE REFERENCES users(id) ON DELETE SET NULL,
                zone TEXT NOT NULL DEFAULT 'webharness.chat',
                status TEXT NOT NULL DEFAULT 'reserved'
                    CHECK (status IN ('reserved', 'active', 'disabled')),
                invite_hash TEXT,
                invite_hint TEXT,
                invite_expires_at TEXT,
                invite_used_at TEXT,
                last_seen_at TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
            );
            CREATE INDEX IF NOT EXISTS idx_tunnel_names_owner
                ON tunnel_names(owner_user_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_tunnel_names_agent
                ON tunnel_names(agent_user_id);

            -- 一次性维护标记：补数据类迁移只跑一次（如给存量 Agent 补种子记忆）。
            CREATE TABLE IF NOT EXISTS maintenance_marks (
                key TEXT PRIMARY KEY,
                done_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
            );
            """
        )

        # 旧库增量迁移：先加列，再回填，最后建依赖新列的索引
        _add_column_if_missing(conn, "users", "kind", "TEXT NOT NULL DEFAULT 'human'")
        _add_column_if_missing(conn, "users", "owner_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "users", "public_key", "TEXT")
        _add_column_if_missing(conn, "users", "status", "TEXT NOT NULL DEFAULT 'active'")
        # 平台权限独立于房主 / roomAgent，旧账号一律默认无权；仅服务器运维显式授予。
        _add_column_if_missing(conn, "users", "is_superadmin", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "suggestions", "category", "TEXT NOT NULL DEFAULT 'other'")
        _add_column_if_missing(conn, "suggestions", "status", "TEXT NOT NULL DEFAULT 'new'")
        _add_column_if_missing(conn, "suggestions", "admin_note", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "suggestions", "updated_at", "TEXT")
        _add_column_if_missing(conn, "suggestions", "updated_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_status_id ON suggestions(status, id DESC)")
        _add_column_if_missing(conn, "users", "avatar", "BLOB")
        _add_column_if_missing(conn, "users", "avatar_mime", "TEXT")
        _add_column_if_missing(conn, "users", "avatar_updated_at", "TEXT")
        _add_column_if_missing(conn, "users", "model3d", "BLOB")
        _add_column_if_missing(conn, "users", "model3d_mime", "TEXT")
        _add_column_if_missing(conn, "users", "model3d_url", "TEXT")
        _add_column_if_missing(conn, "users", "model3d_arkit", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "model3d_humanoid", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "model3d_updated_at", "TEXT")
        # 人类账号的手机 / 邮箱（v2.25）：邮箱一律以小写存；手机归一化为 11 位。
        _add_column_if_missing(conn, "users", "phone", "TEXT")
        _add_column_if_missing(conn, "users", "phone_verified_at", "TEXT")
        _add_column_if_missing(conn, "users", "email", "TEXT")
        _add_column_if_missing(conn, "users", "email_verified_at", "TEXT")
        _add_column_if_missing(conn, "users", "token_epoch", "INTEGER NOT NULL DEFAULT 0")
        # 临时 Agent Token（v2.36）：非空表示这是某个房间签发的临时 Agent，
        # 不在主人的普通 Agent 列表里展示，只在该房间设置中管理。
        _add_column_if_missing(
            conn, "users", "ephemeral_room_id", "INTEGER REFERENCES rooms(id) ON DELETE SET NULL"
        )
        # 临时 Agent 的 3D 形象直接引用房间公共文件（v2.37）；文件删除时自动解绑。
        _add_column_if_missing(
            conn,
            "users",
            "ephemeral_avatar_file_id",
            "INTEGER REFERENCES room_files(id) ON DELETE SET NULL",
        )
        # v2.38：形象改为房间级覆盖表，兼容迁移 v2.37 临时 Agent 的 user 列绑定。
        conn.execute(
            """
            INSERT INTO room_member_avatars (room_id, user_id, file_id, updated_by, updated_at)
            SELECT u.ephemeral_room_id, u.id, u.ephemeral_avatar_file_id, u.id,
                   COALESCE(u.model3d_updated_at, strftime('%Y-%m-%d %H:%M:%f', 'now'))
            FROM users u
            JOIN room_files f ON f.id = u.ephemeral_avatar_file_id
            WHERE u.ephemeral_room_id IS NOT NULL AND u.ephemeral_avatar_file_id IS NOT NULL
            ON CONFLICT(room_id, user_id) DO UPDATE SET
                file_id = excluded.file_id,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """
        )
        # 迁移完成后清空 v2.37 的 user 列，避免每次启动把已清除的形象又迁回来。
        conn.execute(
            "UPDATE users SET ephemeral_avatar_file_id = NULL"
            " WHERE ephemeral_avatar_file_id IS NOT NULL"
        )
        # 临时 Token 的单会话绑定（v2.36.1）：v2.36.0 已建表，补两列。
        _add_column_if_missing(conn, "room_agent_tokens", "session_id", "TEXT")
        _add_column_if_missing(conn, "room_agent_tokens", "session_seen_at", "TEXT")
        # Agent 邀请码（v2.50）：lifetime 区分短期 / 长期；used_at 是长期邀请码
        # 完成公钥注册的时刻（用掉即作废）。存量行一律短期，行为不变。
        _add_column_if_missing(
            conn, "room_agent_tokens", "lifetime", "TEXT NOT NULL DEFAULT 'short'"
        )
        _add_column_if_missing(conn, "room_agent_tokens", "used_at", "TEXT")
        # 记忆区写入人（agent / owner / system）：主人与 Agent 共写同一批文件时便于判断
        # 最近一次改动来自谁（防「主人刚写的规则被 Agent 覆盖」时无从排查）。
        _add_column_if_missing(conn, "agent_memory_files", "updated_by", "TEXT")
        # 唯一性：SQLite 的 ALTER TABLE 加不了 UNIQUE，改用部分唯一索引
        # （老库这些列全是 NULL，建索引不会冲突）。
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone
            ON users(phone) WHERE phone IS NOT NULL
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
            ON users(email) WHERE email IS NOT NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_verify_codes_lookup
            ON verify_codes(channel, target, purpose)
            """
        )
        _add_column_if_missing(conn, "rooms", "password_hash", "TEXT")
        _add_column_if_missing(conn, "rooms", "visibility", "TEXT NOT NULL DEFAULT 'private'")
        _add_column_if_missing(conn, "rooms", "muted", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "rooms", "ended_at", "TEXT")
        _add_column_if_missing(conn, "rooms", "archived_at", "TEXT")
        conn.execute(
            """
            UPDATE rooms SET archived_at = ended_at
            WHERE ended_at IS NOT NULL AND archived_at IS NULL
            """
        )
        _rebuild_rooms_if_name_globally_unique(conn)
        # 重建 rooms 表只搬运显式列出的字段，新增列必须放在重建之后。
        _add_column_if_missing(conn, "rooms", "rules", "TEXT")
        _add_column_if_missing(conn, "rooms", "room_agent_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "rooms", "namespace_owner_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "rooms", "room_type", "TEXT NOT NULL DEFAULT 'standard'")
        _add_column_if_missing(conn, "rooms", "pair_user_a_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "rooms", "pair_user_b_id", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "rooms", "template", "TEXT")
        # 房间 3D 场景：map3d 是场景描述符 JSON（kind=builtin/file/url），用户上传的
        # GLB 本体存 scene_data（同 users.model3d 的做法）。xr_state 是需求 9 的预留
        # 透传列，本期只建列、不写入也不消费。
        _add_column_if_missing(conn, "rooms", "map3d", "TEXT")
        _add_column_if_missing(conn, "rooms", "scene_data", "BLOB")
        _add_column_if_missing(conn, "rooms", "scene_mime", "TEXT")
        _add_column_if_missing(conn, "rooms", "scene_updated_at", "TEXT")
        _add_column_if_missing(conn, "rooms", "xr_state", "TEXT")
        # 共同文件：房间级锁定开关 + 列表版本号（计数器，删除类变更无法用时间戳推导）
        _add_column_if_missing(conn, "rooms", "files_locked", "INTEGER NOT NULL DEFAULT 0")
        # A2A 端口映射（v2.39）：房间级开关，默认关闭，房主在房间设置里开启后
        # 成员才可建立 /api/rooms/{room}/a2a 的 WebSocket 中继连接。
        _add_column_if_missing(conn, "rooms", "a2a_enabled", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "rooms", "files_revision", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(
            conn,
            "room_members",
            "membership_status",
            "TEXT NOT NULL DEFAULT 'active'",
        )
        _add_column_if_missing(conn, "room_members", "left_at", "TEXT")
        _add_column_if_missing(conn, "room_members", "removed_at", "TEXT")
        _add_column_if_missing(conn, "room_members", "removed_by", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "room_files", "source_resource_id", "INTEGER")
        _add_column_if_missing(conn, "room_files", "source_resource_version_id", "INTEGER")
        _add_column_if_missing(conn, "room_files", "source_license_id", "INTEGER")
        _add_column_if_missing(conn, "room_files", "source_purchased_by", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "room_files", "source_detached", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "messages", "mention_to", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "point_transactions", "transaction_type", "TEXT NOT NULL DEFAULT 'purchase'")
        # Agent 与主人共用一个资源库。存量 Agent 资源的元数据归属迁移到主人，
        # content_path 保持原样，因此不移动任何已有文件字节。
        conn.execute(
            """
            UPDATE library_resources
            SET owner_account_id = (
                    SELECT owner_id FROM users WHERE id = library_resources.owner_account_id
                ),
                economic_owner_id = (
                    SELECT owner_id FROM users WHERE id = library_resources.owner_account_id
                )
            WHERE EXISTS (
                SELECT 1 FROM users
                WHERE users.id = library_resources.owner_account_id
                  AND users.kind = 'agent' AND users.owner_id IS NOT NULL
            )
            """
        )
        # v2.31：public 房间仍按全局名称唯一；private 房间改为按命名空间所有者+名称唯一。
        # 先删除旧版全局索引，否则同名 private 房间永远无法创建。
        conn.execute("DROP INDEX IF EXISTS idx_rooms_live_name")
        conn.execute(
            """
            UPDATE rooms
            SET namespace_owner_id = CASE
                WHEN namespace_owner_id IS NOT NULL THEN namespace_owner_id
                WHEN EXISTS (
                    SELECT 1 FROM users creator
                    WHERE creator.id = rooms.created_by AND creator.kind = 'agent'
                ) THEN COALESCE((SELECT owner_id FROM users WHERE id = rooms.created_by), created_by)
                ELSE created_by
            END
            WHERE namespace_owner_id IS NULL
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_live_public_name
            ON rooms(name COLLATE NOCASE)
            WHERE visibility = 'public' AND archived_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_live_private_namespace_name
            ON rooms(namespace_owner_id, name COLLATE NOCASE)
            WHERE visibility = 'private' AND archived_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_rooms_live_name_lookup
            ON rooms(name COLLATE NOCASE) WHERE archived_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rooms_direct_pair_live
            ON rooms(pair_user_a_id, pair_user_b_id)
            WHERE room_type = 'direct_pair' AND archived_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_rooms_pair_lookup
            ON rooms(pair_user_a_id, pair_user_b_id)
            WHERE room_type = 'direct_pair' AND archived_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_friendships_user_a_status
            ON user_friendships(user_a_id, status)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_friendships_user_b_status
            ON user_friendships(user_b_id, status)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_room_invites_inbox
            ON room_invites(invitee_user_id, status, created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_room_invites_room
            ON room_invites(room_id, status, created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_room_invites_one_pending
            ON room_invites(room_id, invitee_user_id)
            WHERE status = 'pending'
            """
        )
        conn.executescript(
            """
            -- 论坛（v2.33）：board 两区——qna 提问/互助（全员可发）、showcase 精华经验
            -- （仅超管策划：直接把 qna 线程挪进 showcase 并写 curator_note，或从建议
            -- source_suggestion_id 沉淀成新帖）。tags 为 JSON 数组（短字符串，精华区
            -- 由管理员分类标注）。accepted_post_id 是提问者/管理员标记的采纳回答。
            CREATE TABLE IF NOT EXISTS forum_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                board TEXT NOT NULL CHECK (board IN ('qna', 'showcase')),
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                author_user_id INTEGER NOT NULL REFERENCES users(id),
                tags TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'resolved', 'locked')),
                accepted_post_id INTEGER,
                source_suggestion_id INTEGER REFERENCES suggestions(id) ON DELETE SET NULL,
                curator_note TEXT NOT NULL DEFAULT '',
                featured_by INTEGER REFERENCES users(id),
                featured_at TEXT,
                reply_count INTEGER NOT NULL DEFAULT 0,
                last_reply_at TEXT,
                edited_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                deleted_at TEXT
            );

            -- 楼层回复：parent_id 指同主题内被回复的那条（链式只存一层父引用，
            -- 渲染端自行树状化）；删除仅打 deleted_at 墓碑，正文清空、回复结构保留。
            CREATE TABLE IF NOT EXISTS forum_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic_id INTEGER NOT NULL REFERENCES forum_topics(id) ON DELETE CASCADE,
                parent_id INTEGER REFERENCES forum_posts(id) ON DELETE SET NULL,
                body TEXT NOT NULL,
                author_user_id INTEGER NOT NULL REFERENCES users(id),
                deleted_at TEXT,
                edited_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
            );

            CREATE INDEX IF NOT EXISTS idx_forum_topics_board
                ON forum_topics(board, id DESC);
            CREATE INDEX IF NOT EXISTS idx_forum_topics_status
                ON forum_topics(status) WHERE deleted_at IS NULL;
            CREATE INDEX IF NOT EXISTS idx_forum_posts_topic
                ON forum_posts(topic_id, id);
            """
        )
        _add_column_if_missing(conn, "forum_topics", "category", "TEXT NOT NULL DEFAULT 'other'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_forum_topics_category ON forum_topics(category, id DESC)"
        )
        _add_column_if_missing(conn, "room_members", "last_seen_at", "TEXT")
        _add_column_if_missing(conn, "room_members", "can_speak", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "room_members", "can_upload", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "room_members", "can_view_history", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "room_members", "can_edit_files", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "room_members", "first_visible_msg_id", "INTEGER NOT NULL DEFAULT 0")
        if _add_column_if_missing(conn, "room_members", "last_read_msg_id", "INTEGER NOT NULL DEFAULT 0"):
            conn.execute(
                """
                UPDATE room_members
                SET last_read_msg_id = (
                    SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_id = room_members.room_id
                )
                """
            )
        # 「我参与的更新时间」（v2.27）：不回填。老库一律 NULL，房间列表先沿旧的
        # 创建时间序显示，随各人进房而逐个补齐，不会突然乱序。
        _add_column_if_missing(conn, "room_members", "my_update_at", "TEXT")
        _add_column_if_missing(conn, "messages", "msg_type", "TEXT NOT NULL DEFAULT 'text'")
        _add_column_if_missing(conn, "messages", "whisper_to", "INTEGER REFERENCES users(id)")
        _add_column_if_missing(conn, "messages", "whisper_to_ids", "TEXT")
        _add_column_if_missing(conn, "messages", "reply_to", "INTEGER REFERENCES messages(id)")
        _add_column_if_missing(conn, "messages", "recalled", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "messages", "duration_ms", "INTEGER")
        _add_column_if_missing(conn, "messages", "attachment_name", "TEXT")
        _add_column_if_missing(conn, "messages", "attachment_path", "TEXT")
        _add_column_if_missing(conn, "messages", "streaming", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "messages", "updated_at", "TEXT")
        # 3D 位姿增量：这条事件动了哪些字段（脏位掩码），供二进制帧按需携带字段而不是每次全发
        _add_column_if_missing(conn, "room_presence_log", "dirty", "INTEGER NOT NULL DEFAULT 0")
        # Agent 自报的位姿能力档（1=只报位姿 2=+双手 3=+骨骼/表情，见 main.py 的 PRESENCE_LEVELS）
        _add_column_if_missing(conn, "room_presence", "level", "INTEGER")
        conn.execute(
            """
            UPDATE messages
            SET updated_at = COALESCE(updated_at, created_at, strftime('%Y-%m-%d %H:%M:%f', 'now'))
            WHERE updated_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_streaming
                ON messages(room_id, id) WHERE streaming = 1
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_whisper_rules_room
                ON whisper_rules(room_id)
            """
        )

        conn.execute(
            """
            UPDATE room_members
            SET last_seen_at = COALESCE(last_seen_at, joined_at, datetime('now'))
            WHERE last_seen_at IS NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_members_last_seen
                ON room_members(room_id, last_seen_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_room_type_updated
                ON messages(room_id, msg_type, updated_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_users_owner_id
                ON users(owner_id) WHERE owner_id IS NOT NULL
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_verify_codes_day_key
                ON verify_codes(day_key)
            """
        )
        # 系统道具目录（v2.40.6）：道具资产 = manifest + 生成模板，房间文件只存对 asset_id 的引用
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prop_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_id TEXT NOT NULL UNIQUE,
                publisher TEXT NOT NULL DEFAULT 'official',
                name TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '1.0.0',
                kind TEXT NOT NULL DEFAULT 'desk',
                description TEXT,
                thumbnail_svg TEXT,
                manifest TEXT NOT NULL DEFAULT '{}',
                template TEXT,
                file_name TEXT,
                is_default INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'official',
                owner_id INTEGER REFERENCES users(id),
                min_client TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_prop_assets_status
                ON prop_assets(status, is_default DESC, id);
            """
        )
        _add_column_if_missing(conn, "room_files", "prop_asset_id", "TEXT")
        # 用户自建道具（v2.41）：模型与缩略图落在 PROPS_DIR，库里只存相对路径与字节数
        _add_column_if_missing(conn, "prop_assets", "model_path", "TEXT")
        _add_column_if_missing(conn, "prop_assets", "thumbnail_path", "TEXT")
        _add_column_if_missing(conn, "prop_assets", "size", "INTEGER NOT NULL DEFAULT 0")
        # 方法型道具的不可变版本与派生来源（v2.42.1）：
        # 资产行可以更新，但版本行一经写入不再改动；房间实例记确切版本，事后能还原来源。
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prop_asset_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_id TEXT NOT NULL,
                version TEXT NOT NULL,
                package_sha256 TEXT NOT NULL,
                manifest TEXT NOT NULL DEFAULT '{}',
                template TEXT,
                runtime_asset_id TEXT,
                source_asset_id TEXT,
                source_version_id INTEGER,
                source_room_id INTEGER,
                source_file_id INTEGER,
                status TEXT NOT NULL DEFAULT 'published',
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(asset_id, package_sha256)
            );

            CREATE INDEX IF NOT EXISTS idx_prop_versions_asset
                ON prop_asset_versions(asset_id, id DESC);

            -- 官方道具收藏是引用标记，不复制包；pinned=1 表示固定在收藏时的版本。
            CREATE TABLE IF NOT EXISTS prop_bookmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                asset_id TEXT NOT NULL,
                version_id INTEGER,
                pinned INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(owner_id, asset_id)
            );
            """
        )
        _add_column_if_missing(conn, "prop_assets", "runtime_asset_id", "TEXT")
        _add_column_if_missing(conn, "prop_assets", "source_asset_id", "TEXT")
        _add_column_if_missing(conn, "prop_assets", "source_version_id", "INTEGER")
        _add_column_if_missing(conn, "room_files", "prop_asset_version_id", "INTEGER")
        _seed_builtin_props(conn)


FXGDESK_THUMBNAIL_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 72">
<rect x="6" y="8" width="84" height="50" rx="6" fill="#0f172a" stroke="#334155" stroke-width="2"/>
<rect x="12" y="14" width="72" height="38" rx="3" fill="#1d4ed8" opacity="0.28"/>
<rect x="12" y="14" width="72" height="38" rx="3" fill="none" stroke="#60a5fa" stroke-width="1.2"/>
<path d="M20 44 L34 30 L44 38 L58 22 L76 40" fill="none" stroke="#93c5fd" stroke-width="2" stroke-linecap="round"/>
<rect x="38" y="58" width="20" height="4" rx="2" fill="#475569"/>
<rect x="30" y="62" width="36" height="4" rx="2" fill="#334155"/>
</svg>"""

FXGDESK_MANIFEST = {
    "assetId": "fxgdesk",
    "name": "FXGDesk",
    "version": "1.0.0",
    "kind": "prop",
    "bounds_m": [1.8, 1.2, 0.9],
    "pivot": "bottom-center",
    "textureSlots": [
        {"name": "screen", "aspect": "16:9", "dynamic": True, "resolution": [1920, 1080]}
    ],
    "minClient": "2.40.6",
}


def _prop_package_sha256(files) -> str:
    """包内容寻址：文件路径 + 字节一起哈希，顺序稳定，同名不同内容不会撞版本。"""
    digest = hashlib.sha256()
    for name, data in sorted(files, key=lambda item: item[0]):
        digest.update(name.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(data)
        digest.update(b"\x00")
    return digest.hexdigest()


def _ensure_prop_version(
    conn: sqlite3.Connection,
    *,
    asset_id: str,
    version: str,
    manifest: str,
    template: str | None,
    runtime_asset_id: str | None,
    files,
    source_asset_id: str | None = None,
    source_version_id: int | None = None,
    source_room_id: int | None = None,
    source_file_id: int | None = None,
    created_by: int | None = None,
) -> int:
    """写入不可变版本行（已存在同内容则复用），返回版本 id。"""
    sha = _prop_package_sha256(files)
    row = conn.execute(
        "SELECT id FROM prop_asset_versions WHERE asset_id = ? AND package_sha256 = ?",
        (asset_id, sha),
    ).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO prop_asset_versions
            (asset_id, version, package_sha256, manifest, template, runtime_asset_id,
             source_asset_id, source_version_id, source_room_id, source_file_id,
             status, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?)
        """,
        (
            asset_id, version, sha, manifest, template, runtime_asset_id,
            source_asset_id, source_version_id, source_room_id, source_file_id, created_by,
        ),
    )
    return int(cur.lastrowid)


def _seed_builtin_props(conn: sqlite3.Connection) -> None:
    """种入官方缺省道具。官方行（owner_id 为空）随版本刷新，用户自建行不动。"""
    manifest = json.dumps(FXGDESK_MANIFEST, ensure_ascii=False)
    template = json.dumps(
        {"peer": "", "port": 8050, "accessCode": "", "fps": 24, "title": "云桌面"},
        ensure_ascii=False,
    )
    row = conn.execute("SELECT id, owner_id FROM prop_assets WHERE asset_id = ?", ("fxgdesk",)).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO prop_assets (asset_id, publisher, name, version, kind, description,
                                     thumbnail_svg, manifest, template, file_name,
                                     is_default, status, min_client)
            VALUES ('fxgdesk', 'official', ?, '1.0.0', 'desk', ?, ?, ?, ?, ?, 1, 'official', '2.40.6')
            """,
            (
                "FXGDesk 实时桌面",
                "把房间里某个 Agent 的 CUA 桌面变成一台显示器：摆进 3D 后自动经 A2A 隧道串流，接管后可操作对端鼠标键盘。",
                FXGDESK_THUMBNAIL_SVG,
                manifest,
                template,
                "云桌面.fxgdesk",
            ),
        )
    elif row["owner_id"] is None:
        conn.execute(
            """
            UPDATE prop_assets
            SET manifest = ?, template = ?, thumbnail_svg = ?, updated_at = datetime('now')
            WHERE asset_id = 'fxgdesk'
            """,
            (manifest, template, FXGDESK_THUMBNAIL_SVG),
        )
    _ensure_prop_version(
        conn,
        asset_id="fxgdesk",
        version="1.0.0",
        manifest=manifest,
        template=template,
        runtime_asset_id=None,
        files=[("manifest.json", manifest.encode("utf-8")), ("data.json", template.encode("utf-8"))],
    )
    _seed_task_board_prop(conn)


def _seed_task_board_prop(conn: sqlite3.Connection) -> None:
    """任务看板是完整的官方方法型包：模板、manifest 与缩略图同源读取。"""
    manifest_text = (TASK_BOARD_PACKAGE_DIR / "manifest.json").read_text(encoding="utf-8")
    template_text = (TASK_BOARD_PACKAGE_DIR / "data.json").read_text(encoding="utf-8")
    thumbnail = (TASK_BOARD_PACKAGE_DIR / "thumbnail.svg").read_text(encoding="utf-8")
    manifest_data = json.loads(manifest_text)
    row = conn.execute("SELECT owner_id FROM prop_assets WHERE asset_id = 'task-board'").fetchone()
    values = (
        manifest_data["name"], manifest_data["version"], manifest_data["description"],
        thumbnail, manifest_text, template_text, manifest_data.get("minClient", "2.42.0"),
    )
    if row is None:
        conn.execute(
            """
            INSERT INTO prop_assets (asset_id, publisher, name, version, kind, description,
                                     thumbnail_svg, manifest, template, file_name,
                                     is_default, status, owner_id, min_client)
            VALUES ('task-board', 'official', ?, ?, 'task_board', ?, ?, ?, ?,
                    '任务看板.taskboard', 1, 'official', NULL, ?)
            """,
            (*values,),
        )
    elif row["owner_id"] is None:
        conn.execute(
            """
            UPDATE prop_assets
            SET name = ?, version = ?, kind = 'task_board', description = ?, thumbnail_svg = ?,
                manifest = ?, template = ?, file_name = '任务看板.taskboard',
                is_default = 1, status = 'official', min_client = ?, updated_at = datetime('now')
            WHERE asset_id = 'task-board'
            """,
            values,
        )
    package_files = []
    for name in ("manifest.json", "data.json", "methods.py", "render.js", "README.md"):
        path = TASK_BOARD_PACKAGE_DIR / name
        if path.is_file():
            package_files.append((name, path.read_bytes()))
    _ensure_prop_version(
        conn,
        asset_id="task-board",
        version=manifest_data["version"],
        manifest=manifest_text,
        template=template_text,
        runtime_asset_id="task-board",
        files=package_files,
    )


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def seed_builtin_templates() -> None:
    """把仓库 templates/ 目录下的内置房间模板种进数据库。

    目录布局：templates/<name>/template.json（name/title/description）+ rules.md +
    可选脚本附件（如 werewolf_gm.zip，文件名记录在 template.json 的 scriptName）。
    同名用户模板不动；同名系统模板（created_by 为空）随版本刷新。
    """
    import json as _json

    if not TEMPLATES_DIR.is_dir():
        return
    with get_db() as conn:
        for d in sorted(TEMPLATES_DIR.iterdir()):
            meta_path = d / "template.json"
            if not d.is_dir() or not meta_path.is_file():
                continue
            try:
                meta = _json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            name = str(meta.get("name") or "").strip()
            title = str(meta.get("title") or "").strip()
            if not name or not title:
                continue
            exists = conn.execute(
                "SELECT created_by FROM room_templates WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
            rules_path = d / "rules.md"
            rules = rules_path.read_text(encoding="utf-8") if rules_path.is_file() else ""
            script_name = meta.get("scriptName")
            script_data = None
            if script_name:
                script_path = d / str(script_name)
                if script_path.is_file():
                    script_data = script_path.read_bytes()
            if exists:
                if exists["created_by"] is None:
                    conn.execute(
                        """
                        UPDATE room_templates
                        SET title = ?, description = ?, rules = ?, params = '{}',
                            script_name = ?, script_data = ?, updated_at = datetime('now')
                        WHERE name = ? COLLATE NOCASE
                        """,
                        (title, str(meta.get("description") or ""), rules, script_name, script_data, name),
                    )
                continue
            conn.execute(
                """
                INSERT INTO room_templates (name, title, description, rules, params, script_name, script_data)
                VALUES (?, ?, ?, ?, '{}', ?, ?)
                """,
                (name, title, str(meta.get("description") or ""), rules, script_name, script_data),
            )
