"""启动维护：存量 Agent 补种子记忆 + 过期短期 Agent 清理。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import auth, db, main


class StartupMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, name, value in (
            (db, "DATA_DIR", self.root),
            (db, "DB_PATH", self.root / "test.db"),
            (db, "UPLOADS_DIR", self.root / "uploads"),
            (db, "FILES_DIR", self.root / "files"),
            (db, "LIBRARY_DIR", self.root / "library"),
            (db, "MEMORY_DIR", self.root / "agent_memory"),
            (main, "MEMORY_DIR", self.root / "agent_memory"),
            (auth, "SECRET", b"isolated-maintenance-test-secret"),
        ):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.dict(os.environ, {"WEBHARNESS_VERIFY_MODE": "off"}))
        db.init_db()
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash) VALUES (1, 'alice', '')"
            )
            conn.execute(
                "INSERT INTO rooms (id, name, created_by, namespace_owner_id)"
                " VALUES (1, 'lobby', 1, 1)"
            )

    def add_agent(self, agent_id, username, *, ephemeral=True, created_at=None):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, kind, owner_id,"
                " ephemeral_room_id, created_at) VALUES (?, ?, '', 'agent', 1, ?,"
                " COALESCE(?, datetime('now')))",
                (agent_id, username, 1 if ephemeral else None, created_at),
            )

    def add_token(self, agent_id, *, session_id=None,
                  expires_at="2000-01-01 00:00:00.000"):
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO room_agent_tokens (room_id, agent_user_id, created_by, name,"
                " token_hash, token_hint, ttl_minutes, expires_at, lifetime, session_id)"
                " VALUES (1, ?, 1, ?, ?, 'hint', 60, ?, 'short', ?)",
                (agent_id, f"tok-{agent_id}", f"hash-{agent_id}", expires_at, session_id),
            )

    def test_purges_only_unused_stale_short_agents(self):
        self.add_agent(10, "stale", created_at="2000-01-01 00:00:00")
        self.add_token(10)
        with db.get_db() as conn:
            main._memory_seed(conn, 10, "stale")

        self.add_agent(11, "logged", created_at="2000-01-01 00:00:00")
        self.add_token(11, session_id="session-1")

        self.add_agent(12, "talked", created_at="2000-01-01 00:00:00")
        self.add_token(12)
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO messages (room_id, user_id, content) VALUES (1, 12, 'hi')"
            )

        self.add_agent(13, "edited", created_at="2000-01-01 00:00:00")
        self.add_token(13)
        with db.get_db() as conn:
            main._memory_seed(conn, 13, "edited")
            conn.execute(
                "UPDATE agent_memory_files SET revision = 2, updated_by = 'owner'"
                " WHERE user_id = 13"
            )

        # 刚创建、尚未过期的短期 Agent；长期 Agent 永不清理。
        self.add_agent(14, "recent")
        self.add_token(14)
        self.add_agent(15, "long-lived", ephemeral=False, created_at="2000-01-01 00:00:00")

        main.run_startup_maintenance()

        with db.get_db() as conn:
            remaining = {
                row["id"] for row in conn.execute("SELECT id FROM users WHERE kind = 'agent'")
            }
            files = conn.execute(
                "SELECT COUNT(*) AS c FROM agent_memory_files WHERE user_id = 10"
            ).fetchone()["c"]
        self.assertEqual(remaining, {11, 12, 13, 14, 15})
        self.assertEqual(files, 0)
        leftover = list((main.MEMORY_DIR / "10").glob("*")) if (main.MEMORY_DIR / "10").exists() else []
        self.assertEqual(leftover, [])

    def test_seed_backfill_runs_once(self):
        self.add_agent(20, "legacy", ephemeral=False)
        self.add_agent(21, "v2.50", ephemeral=False)
        with db.get_db() as conn:
            main._memory_seed(conn, 21, "v2.50")

        main.run_startup_maintenance()
        with db.get_db() as conn:
            seeded = conn.execute(
                "SELECT path, revision, updated_by FROM agent_memory_files WHERE user_id = 20"
            ).fetchall()
            marked = conn.execute(
                "SELECT 1 FROM maintenance_marks WHERE key = ?",
                (main.MAINTENANCE_SEED_MARK,),
            ).fetchone()
        self.assertEqual([row["path"] for row in seeded], ["MEMORY.md"])
        self.assertEqual(seeded[0]["revision"], 1)
        self.assertEqual(seeded[0]["updated_by"], "system")
        self.assertIsNotNone(marked)

        # 标记生效：主人主动删掉的记忆不会在下次启动时被补回来。
        with db.get_db() as conn:
            conn.execute("DELETE FROM agent_memory_files WHERE user_id = 20")
        main.run_startup_maintenance()
        with db.get_db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM agent_memory_files WHERE user_id = 20"
            ).fetchone()["c"]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
