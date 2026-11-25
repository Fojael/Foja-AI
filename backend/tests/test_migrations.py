import asyncio
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

# Ensure backend directory is in sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.core.database import (
    DatabaseNotMigratedError,
    DatabaseSchemaError,
    REQUIRED_TABLE_COLUMNS,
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

    def tearDown(self):
        """Clean up all temporary files and directories."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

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

        # Verify column schema matches expectations
        for tbl, cols in REQUIRED_TABLE_COLUMNS.items():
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


if __name__ == "__main__":
    unittest.main()
