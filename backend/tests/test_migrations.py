import asyncio
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

# Ensure backend directory is in sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings
from app.core.database import (
    DatabaseNotMigratedError,
    DatabaseSchemaError,
    REQUIRED_TABLE_COLUMNS,
    init_db,
    verify_db_schema,
)


def create_enforcing_engine(url: str):
    """Helper to create an async engine that enforces SQLite foreign keys."""
    eng = create_async_engine(url, future=True)

    @event.listens_for(eng.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return eng


class TestMigrations(unittest.IsolatedAsyncioTestCase):
    """
    Isolated integration test suite for Foja AI Alembic migrations and
    startup schema verification.
    Uses temporary SQLite files. Never touches data/foja.db.
    """

    def setUp(self):
        """Create a temporary directory and database path for isolation."""
        self.temp_dir = tempfile.mkdtemp(prefix="foja_migration_test_")
        self.temp_db_path = Path(self.temp_dir) / "test_migration.db"
        self.temp_db_url = f"sqlite+aiosqlite:///{self.temp_db_path.as_posix()}"
        self.ini_path = BACKEND_DIR / "alembic.ini"
        self.cfg = Config(str(self.ini_path))
        self.addCleanup(self._cleanup_temp_dir)

    def _cleanup_temp_dir(self):
        """Remove temporary files and fail clearly if cleanup itself fails."""
        if not Path(self.temp_dir).exists():
            return
        try:
            shutil.rmtree(self.temp_dir)
        except Exception as err:
            raise RuntimeError(
                f"Temporary migration test cleanup failed for '{self.temp_dir}': {err}"
            ) from err

    def _run_upgrade(self, target="head"):
        """Run alembic upgrade pointing to isolated database."""
        with patch.object(settings, "DATABASE_URL", self.temp_db_url):
            command.upgrade(self.cfg, target)

    def _run_downgrade(self, target="base"):
        """Run alembic downgrade pointing to isolated database."""
        with patch.object(settings, "DATABASE_URL", self.temp_db_url):
            command.downgrade(self.cfg, target)

    # 1. Fresh database successfully upgrades to head
    def test_01_fresh_database_upgrades_to_head(self):
        self.assertFalse(self.temp_db_path.exists())
        self._run_upgrade("head")
        self.assertTrue(self.temp_db_path.exists())

    # 2. Expected tables and indexes are created
    def test_02_expected_tables_and_indexes_created(self):
        self._run_upgrade("head")

        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()

        # Verify all required tables
        cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {row[0] for row in cur.fetchall()}
        for req_table in ("alembic_version", "conversations", "messages", "memories"):
            self.assertIn(req_table, tables)

        # Verify expected indexes
        cur.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_autoindex%';")
        indexes = {row[0] for row in cur.fetchall()}
        expected_indexes = {
            "ix_messages_conversation_id",
            "ix_memories_source_conversation_id",
            "idx_memories_owner_status_category",
            "idx_memories_owner_status_updated",
        }
        for exp_idx in expected_indexes:
            self.assertIn(exp_idx, indexes)

        # Independently verify complete baseline columns (not the runtime whitelist).
        independently_expected_columns = {
            "alembic_version": {"version_num"},
            "conversations": {"id", "title", "created_at", "updated_at"},
            "messages": {
                "id", "conversation_id", "role", "content", "model", "created_at",
            },
            "memories": {
                "id", "owner_id", "content", "content_hash", "category", "status",
                "importance", "is_global", "source_conversation_id",
                "created_at", "updated_at",
            },
        }
        for tbl, cols in independently_expected_columns.items():
            cur.execute(f"PRAGMA table_info({tbl});")
            actual_cols = {row[1] for row in cur.fetchall()}
            self.assertTrue(
                cols.issubset(actual_cols),
                f"Table '{tbl}' is missing expected columns: {cols - actual_cols}"
            )

        conn.close()

    # 3. Correct Alembic revision is recorded
    def test_03_correct_alembic_revision_recorded(self):
        self._run_upgrade("head")

        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("SELECT version_num FROM alembic_version;")
        rows = cur.fetchall()
        conn.close()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "ead0eefd83b4")

    # 4. Fully migrated database passes startup verification
    async def test_04_fully_migrated_database_passes_startup_verification(self):
        self._run_upgrade("head")

        eng = create_enforcing_engine(self.temp_db_url)
        try:
            # Must succeed without raising any exception
            await verify_db_schema(target_engine=eng)
        finally:
            await eng.dispose()

    # 5. Missing database schema fails clearly
    async def test_05_missing_database_schema_fails_clearly(self):
        empty_db_path = Path(self.temp_dir) / "empty.db"
        empty_db_url = f"sqlite+aiosqlite:///{empty_db_path.as_posix()}"
        eng = create_enforcing_engine(empty_db_url)

        try:
            with self.assertRaises(DatabaseNotMigratedError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("Database schema is not initialized", str(ctx.exception))
            self.assertIn("Run 'alembic upgrade head'", str(ctx.exception))
        finally:
            await eng.dispose()

    # 6. Missing alembic_version fails clearly
    async def test_06_missing_alembic_version_fails_clearly(self):
        self._run_upgrade("head")

        # Drop only the alembic_version table
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute("DROP TABLE alembic_version;")
        conn.commit()
        conn.close()

        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with self.assertRaises(DatabaseNotMigratedError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("'alembic_version' table is missing", str(ctx.exception))
            self.assertIn("alembic stamp", str(ctx.exception))
        finally:
            await eng.dispose()

    # 7. Outdated revision fails clearly
    async def test_07_outdated_revision_fails_clearly(self):
        self._run_upgrade("head")

        # Set revision to an outdated mock revision
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute("UPDATE alembic_version SET version_num = 'outdated_mock_rev_123';")
        conn.commit()
        conn.close()

        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with self.assertRaises(DatabaseNotMigratedError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("Database migration mismatch", str(ctx.exception))
            self.assertIn("outdated_mock_rev_123", str(ctx.exception))
            self.assertIn("ead0eefd83b4", str(ctx.exception))
        finally:
            await eng.dispose()

    # 8. Multiple heads are handled correctly
    async def test_08_multiple_heads_handled_correctly(self):
        self._run_upgrade("head")

        # Insert a divergent second head into alembic_version
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('divergent_head_456');")
        conn.commit()
        conn.close()

        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with self.assertRaises(DatabaseNotMigratedError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("multiple unexpected migration heads", str(ctx.exception))
            self.assertIn("divergent_head_456", str(ctx.exception))
        finally:
            await eng.dispose()

    # 9. Missing required tables fail clearly
    async def test_09_missing_required_tables_fail_clearly(self):
        self._run_upgrade("head")

        # Drop the memories table
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute("DROP TABLE memories;")
        conn.commit()
        conn.close()

        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with self.assertRaises(DatabaseSchemaError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("Required database table(s) missing: memories", str(ctx.exception))
        finally:
            await eng.dispose()

    # 10. Foreign-key enforcement works
    async def test_10_foreign_key_enforcement_works(self):
        self._run_upgrade("head")

        # A: Verify engine without FK listener is rejected by verify_db_schema
        non_enforcing_eng = create_async_engine(self.temp_db_url, future=True)
        try:
            with self.assertRaises(DatabaseSchemaError) as ctx:
                await verify_db_schema(target_engine=non_enforcing_eng)
            self.assertIn("foreign key enforcement is disabled", str(ctx.exception).lower())
        finally:
            await non_enforcing_eng.dispose()

        # B: Verify foreign-key constraint violation is actively raised on INSERT
        enforcing_eng = create_enforcing_engine(self.temp_db_url)
        try:
            async with enforcing_eng.begin() as conn:
                # Insert message referencing non-existent conversation_id
                with self.assertRaises(IntegrityError):
                    await conn.execute(
                        text(
                            "INSERT INTO messages (id, conversation_id, role, content, created_at) "
                            "VALUES ('msg-1', 'non-existent-conv-id', 'user', 'hello', '2026-01-01T00:00:00Z')"
                        )
                    )
        finally:
            await enforcing_eng.dispose()

    # 11. Downgrade to base works on an isolated disposable database
    def test_11_downgrade_to_base_on_disposable_database(self):
        self._run_upgrade("head")

        # Verify tables exist before downgrade
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables_before = {r[0] for r in cur.fetchall()}
        self.assertIn("conversations", tables_before)
        self.assertIn("messages", tables_before)
        self.assertIn("memories", tables_before)
        conn.close()

        # Perform downgrade to base
        self._run_downgrade("base")

        # Verify application tables were cleanly dropped
        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables_after = {r[0] for r in cur.fetchall()}
        conn.close()

        self.assertNotIn("conversations", tables_after)
        self.assertNotIn("messages", tables_after)
        self.assertNotIn("memories", tables_after)

    # 12. Upgrade after downgrade works again
    def test_12_upgrade_after_downgrade_works_again(self):
        # 1. Upgrade
        self._run_upgrade("head")
        # 2. Downgrade
        self._run_downgrade("base")
        # 3. Upgrade again
        self._run_upgrade("head")

        conn = sqlite3.connect(self.temp_db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT version_num FROM alembic_version;")
        rev = cur.fetchone()[0]
        conn.close()

        self.assertIn("conversations", tables)
        self.assertIn("messages", tables)
        self.assertIn("memories", tables)
        self.assertEqual(rev, "ead0eefd83b4")

    # 13. Missing required columns fail clearly
    async def test_13_missing_required_columns_fail_clearly(self):
        # Create a database where a required column is missing
        bad_col_db_path = Path(self.temp_dir) / "bad_col.db"
        bad_col_url = f"sqlite+aiosqlite:///{bad_col_db_path.as_posix()}"

        conn = sqlite3.connect(bad_col_db_path)
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY);")
        conn.execute("INSERT INTO alembic_version VALUES ('ead0eefd83b4');")
        conn.execute("CREATE TABLE conversations (id VARCHAR(36) PRIMARY KEY, title VARCHAR(255));")  # missing created_at, updated_at
        conn.execute("CREATE TABLE messages (id VARCHAR(36) PRIMARY KEY, conversation_id VARCHAR(36), role VARCHAR(20), content TEXT, created_at DATETIME);")
        conn.execute("CREATE TABLE memories (id VARCHAR(36) PRIMARY KEY, owner_id VARCHAR(64), content TEXT, content_hash VARCHAR(64), category VARCHAR(50), status VARCHAR(20), importance FLOAT, is_global BOOLEAN, created_at DATETIME, updated_at DATETIME);")
        conn.commit()
        conn.close()

        eng = create_enforcing_engine(bad_col_url)
        try:
            with self.assertRaises(DatabaseSchemaError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn("schema mismatch", str(ctx.exception).lower())
            self.assertIn("conversations", str(ctx.exception))
        finally:
            await eng.dispose()

    def _create_bad_database(self, name, table_statements, extra_statements=None):
        """Create a disposable database with an intentionally altered baseline schema."""
        db_path = Path(self.temp_dir) / name
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) PRIMARY KEY);"
            )
            conn.execute(
                "INSERT INTO alembic_version VALUES ('ead0eefd83b4');"
            )
            for statement in table_statements:
                conn.execute(statement)
            for statement in extra_statements or []:
                conn.execute(statement)
            conn.commit()
        finally:
            conn.close()
        return db_path

    def _baseline_table_statements(
        self,
        messages_sql=None,
        memories_sql=None,
        conversations_sql=None,
    ):
        conversations_sql = conversations_sql or (
            "CREATE TABLE conversations ("
            "id VARCHAR(36) NOT NULL PRIMARY KEY, "
            "title VARCHAR(255) NOT NULL, "
            "created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL)"
        )
        messages_sql = messages_sql or (
            "CREATE TABLE messages ("
            "id VARCHAR(36) NOT NULL PRIMARY KEY, "
            "conversation_id VARCHAR(36) NOT NULL, "
            "role VARCHAR(20) NOT NULL, "
            "content TEXT NOT NULL, "
            "model VARCHAR(100), "
            "created_at DATETIME NOT NULL, "
            "FOREIGN KEY(conversation_id) REFERENCES conversations(id) "
            "ON DELETE CASCADE)"
        )
        memories_sql = memories_sql or (
            "CREATE TABLE memories ("
            "id VARCHAR(36) NOT NULL PRIMARY KEY, "
            "owner_id VARCHAR(64) NOT NULL, "
            "content TEXT NOT NULL, "
            "content_hash VARCHAR(64) NOT NULL, "
            "category VARCHAR(50) NOT NULL, "
            "status VARCHAR(20) NOT NULL, "
            "importance FLOAT NOT NULL, "
            "is_global BOOLEAN NOT NULL, "
            "source_conversation_id VARCHAR(36), "
            "created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, "
            "CONSTRAINT uq_memories_owner_content_hash "
            "UNIQUE (owner_id, content_hash), "
            "CONSTRAINT ck_memories_global_only_for_instruction "
            "CHECK (is_global = 0 OR category = 'instruction'), "
            "FOREIGN KEY(source_conversation_id) "
            "REFERENCES conversations(id) ON DELETE SET NULL)"
        )
        indexes = [
            "CREATE INDEX ix_messages_conversation_id ON messages(conversation_id)",
            "CREATE INDEX ix_memories_source_conversation_id ON memories(source_conversation_id)",
            "CREATE INDEX idx_memories_owner_status_category ON memories(owner_id, status, category)",
            "CREATE INDEX idx_memories_owner_status_updated ON memories(owner_id, status, updated_at)",
        ]
        return [conversations_sql, messages_sql, memories_sql], indexes

    async def _assert_physical_mismatch(self, db_path, expected_text):
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        eng = create_enforcing_engine(url)
        try:
            with self.assertRaises(DatabaseSchemaError) as ctx:
                await verify_db_schema(target_engine=eng)
            self.assertIn(expected_text.lower(), str(ctx.exception).lower())
        finally:
            await eng.dispose()

    async def test_missing_messages_model_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database(
            "missing_messages_model.db", tables, indexes
        )
        await self._assert_physical_mismatch(db_path, "missing column 'model'")

    async def test_missing_memories_source_column_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            memories_sql=(
                "CREATE TABLE memories ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "owner_id VARCHAR(64) NOT NULL, "
                "content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, "
                "category VARCHAR(50) NOT NULL, "
                "status VARCHAR(20) NOT NULL, "
                "importance FLOAT NOT NULL, "
                "is_global BOOLEAN NOT NULL, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
        )
        indexes = [
            index for index in indexes
            if "ix_memories_source_conversation_id" not in index
        ]
        db_path = self._create_bad_database(
            "missing_source.db", tables, indexes
        )
        await self._assert_physical_mismatch(
            db_path, "missing column 'source_conversation_id'"
        )

    async def test_incorrect_column_type_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "model INTEGER, "
                "created_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database("wrong_type.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "type mismatch")

    async def test_incorrect_nullability_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "model VARCHAR(100) NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database("wrong_nullability.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "nullability mismatch")

    async def test_missing_primary_key_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            conversations_sql=(
                "CREATE TABLE conversations ("
                "id VARCHAR(36), "
                "title VARCHAR(255) NOT NULL, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database("missing_pk.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "primary-key")

    async def test_missing_foreign_key_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "model VARCHAR(100), "
                "created_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database("missing_fk.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "foreign-key")

    async def test_incorrect_fk_cascade_action_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "model VARCHAR(100), "
                "created_at DATETIME NOT NULL, "
                "FOREIGN KEY(conversation_id) REFERENCES conversations(id) "
                "ON DELETE SET NULL)"
            )
        )
        db_path = self._create_bad_database("wrong_cascade.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "foreign-key")

    async def test_incorrect_fk_set_null_action_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            memories_sql=(
                "CREATE TABLE memories ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "owner_id VARCHAR(64) NOT NULL, "
                "content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, "
                "category VARCHAR(50) NOT NULL, "
                "status VARCHAR(20) NOT NULL, "
                "importance FLOAT NOT NULL, "
                "is_global BOOLEAN NOT NULL, "
                "source_conversation_id VARCHAR(36), "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "CONSTRAINT uq_memories_owner_content_hash "
                "UNIQUE (owner_id, content_hash), "
                "CONSTRAINT ck_memories_global_only_for_instruction "
                "CHECK (is_global = 0 OR category = 'instruction'), "
                "FOREIGN KEY(source_conversation_id) "
                "REFERENCES conversations(id) ON DELETE CASCADE)"
            )
        )
        db_path = self._create_bad_database("wrong_set_null.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "foreign-key")

    async def test_missing_unique_constraint_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            memories_sql=(
                "CREATE TABLE memories ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "owner_id VARCHAR(64) NOT NULL, "
                "content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, "
                "category VARCHAR(50) NOT NULL, "
                "status VARCHAR(20) NOT NULL, "
                "importance FLOAT NOT NULL, "
                "is_global BOOLEAN NOT NULL, "
                "source_conversation_id VARCHAR(36), "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "CONSTRAINT ck_memories_global_only_for_instruction "
                "CHECK (is_global = 0 OR category = 'instruction'), "
                "FOREIGN KEY(source_conversation_id) "
                "REFERENCES conversations(id) ON DELETE SET NULL)"
            )
        )
        db_path = self._create_bad_database("missing_unique.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "unique constraint")

    async def test_missing_check_constraint_fails_verification(self):
        tables, indexes = self._baseline_table_statements(
            memories_sql=(
                "CREATE TABLE memories ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "owner_id VARCHAR(64) NOT NULL, "
                "content TEXT NOT NULL, "
                "content_hash VARCHAR(64) NOT NULL, "
                "category VARCHAR(50) NOT NULL, "
                "status VARCHAR(20) NOT NULL, "
                "importance FLOAT NOT NULL, "
                "is_global BOOLEAN NOT NULL, "
                "source_conversation_id VARCHAR(36), "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "CONSTRAINT uq_memories_owner_content_hash "
                "UNIQUE (owner_id, content_hash), "
                "FOREIGN KEY(source_conversation_id) "
                "REFERENCES conversations(id) ON DELETE SET NULL)"
            )
        )
        db_path = self._create_bad_database("missing_check.db", tables, indexes)
        await self._assert_physical_mismatch(db_path, "check constraint")

    async def test_missing_required_index_fails_verification(self):
        tables, indexes = self._baseline_table_statements()
        indexes = [
            index for index in indexes
            if "ix_messages_conversation_id" not in index
        ]
        db_path = self._create_bad_database("missing_index.db", tables, indexes)
        await self._assert_physical_mismatch(
            db_path, "missing required index 'ix_messages_conversation_id'"
        )

    async def test_foreign_key_delete_behaviors(self):
        self._run_upgrade("head")
        eng = create_enforcing_engine(self.temp_db_url)
        try:
            async with eng.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO conversations "
                    "(id,title,created_at,updated_at) VALUES "
                    "('conv-1','Test','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
                ))
                await conn.execute(text(
                    "INSERT INTO messages "
                    "(id,conversation_id,role,content,model,created_at) VALUES "
                    "('msg-1','conv-1','user','hello',NULL,'2026-01-01T00:00:00Z')"
                ))
                await conn.execute(text(
                    "INSERT INTO memories "
                    "(id,owner_id,content,content_hash,category,status,importance,is_global,"
                    "source_conversation_id,created_at,updated_at) VALUES "
                    "('mem-1','default_user','test','hash','fact','approved',0.5,0,"
                    "'conv-1','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
                ))
                await conn.execute(text("DELETE FROM conversations WHERE id='conv-1'"))

                message_count = await conn.scalar(text(
                    "SELECT COUNT(*) FROM messages WHERE id='msg-1'"
                ))
                memory_source = await conn.scalar(text(
                    "SELECT source_conversation_id FROM memories WHERE id='mem-1'"
                ))
                self.assertEqual(message_count, 0)
                self.assertIsNone(memory_source)
        finally:
            await eng.dispose()

    async def test_direct_init_db_accepts_migrated_database(self):
        self._run_upgrade("head")
        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with patch.object(settings, "DATABASE_URL", self.temp_db_url):
                await init_db(target_engine=eng)
        finally:
            await eng.dispose()

    async def test_direct_init_db_rejects_empty_database(self):
        db_path = Path(self.temp_dir) / "init_empty.db"
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        eng = create_enforcing_engine(url)
        with patch.object(settings, "DATABASE_URL", url):
            with self.assertRaises(DatabaseNotMigratedError):
                await init_db(target_engine=eng)
        await eng.dispose()

    async def test_direct_init_db_rejects_missing_migration_version(self):
        self._run_upgrade("head")
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute("DROP TABLE alembic_version")
        conn.commit()
        conn.close()
        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with patch.object(settings, "DATABASE_URL", self.temp_db_url):
                with self.assertRaises(DatabaseNotMigratedError):
                    await init_db(target_engine=eng)
        finally:
            await eng.dispose()

    async def test_direct_init_db_rejects_outdated_revision(self):
        self._run_upgrade("head")
        conn = sqlite3.connect(self.temp_db_path)
        conn.execute(
            "UPDATE alembic_version SET version_num='outdated_direct_init'"
        )
        conn.commit()
        conn.close()
        eng = create_enforcing_engine(self.temp_db_url)
        try:
            with patch.object(settings, "DATABASE_URL", self.temp_db_url):
                with self.assertRaises(DatabaseNotMigratedError):
                    await init_db(target_engine=eng)
        finally:
            await eng.dispose()

    async def test_direct_init_db_rejects_schema_mismatch_and_disposes_engine(self):
        db_path = Path(self.temp_dir) / "init_bad_schema.db"
        tables, indexes = self._baseline_table_statements(
            messages_sql=(
                "CREATE TABLE messages ("
                "id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "conversation_id VARCHAR(36) NOT NULL, "
                "role VARCHAR(20) NOT NULL, "
                "content TEXT NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        db_path = self._create_bad_database(db_path.name, tables, indexes)
        url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        eng = create_enforcing_engine(url)
        original_async_dispose = eng.dispose
        dispose_calls = 0

        async def tracked_dispose(engine_instance):
            nonlocal dispose_calls
            dispose_calls += 1
            await original_async_dispose()

        from sqlalchemy.ext.asyncio import AsyncEngine

        with patch.object(AsyncEngine, "dispose", new=tracked_dispose):
            with patch.object(settings, "DATABASE_URL", url):
                with self.assertRaises(DatabaseSchemaError):
                    await init_db(target_engine=eng)
        self.assertEqual(dispose_calls, 1)

    async def test_direct_init_db_disposes_engine_on_unexpected_verifier_error(self):
        eng = create_enforcing_engine(self.temp_db_url)
        original_async_dispose = eng.dispose
        dispose_calls = 0

        async def tracked_dispose(engine_instance):
            nonlocal dispose_calls
            dispose_calls += 1
            await original_async_dispose()

        with patch.object(AsyncEngine, "dispose", new=tracked_dispose), \
             patch(
                 "app.core.database.verify_db_schema",
                 side_effect=RuntimeError("unexpected verifier connection failure"),
             ):
            with self.assertRaises(RuntimeError):
                await init_db(target_engine=eng)

        self.assertEqual(dispose_calls, 1)

    async def test_lifespan_runs_real_schema_verification_on_migrated_database(self):
        self._run_upgrade("head")
        eng = create_enforcing_engine(self.temp_db_url)
        close_mock = AsyncMock()

        async def real_init_db():
            await init_db(target_engine=eng)

        with patch("app.main.startup_extraction_tasks"), \
             patch("app.main.init_db", side_effect=real_init_db), \
             patch("app.main.shutdown_extraction_tasks", new=AsyncMock(
                 return_value={"completed": 0, "cancelled": 0, "timed_out": 0}
             ),), \
             patch("app.main.close_db", close_mock):
            from app.main import app, lifespan
            async with lifespan(app):
                pass

        close_mock.assert_awaited_once()
        await eng.dispose()


if __name__ == "__main__":
    unittest.main()
