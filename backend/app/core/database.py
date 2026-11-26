from collections.abc import AsyncGenerator
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Optional, Set

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import DateTime, TypeDecorator, event, inspect, text
from sqlalchemy.ext.asyncio import (
    AsyncAttrs,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import BACKEND_DIR, DATA_DIR, settings

logger = logging.getLogger("foja.database")


class DatabaseSchemaError(Exception):
    """Base exception for database schema validation errors."""
    pass


class DatabaseNotMigratedError(DatabaseSchemaError):
    """Raised when database migrations are missing, incomplete, or out of date."""
    pass


REQUIRED_TABLE_COLUMNS: dict[str, set[str]] = {
    "alembic_version": {"version_num"},
    "conversations": {"id", "title", "created_at", "updated_at"},
    "messages": {"id", "conversation_id", "role", "content", "created_at"},
    "memories": {
        "id",
        "owner_id",
        "content",
        "content_hash",
        "category",
        "status",
        "importance",
        "is_global",
        "created_at",
        "updated_at",
    },
}

# Independent physical-schema description of Alembic revision ead0eefd83b4.
# This intentionally mirrors the baseline migration, not ORM metadata or the
# minimum-column verifier, so migration drift is detectable at startup.
EXPECTED_BASELINE_SCHEMA: dict[str, dict] = {
    "alembic_version": {
        "columns": {
            "version_num": {"type": "VARCHAR(32)", "nullable": False, "primary_key": True},
        },
        "foreign_keys": {},
        "unique_constraints": {},
        "check_constraints": {},
        "indexes": {},
    },
    "conversations": {
        "columns": {
            "id": {"type": "VARCHAR(36)", "nullable": False, "primary_key": True},
            "title": {"type": "VARCHAR(255)", "nullable": False, "primary_key": False},
            "created_at": {"type": "DATETIME", "nullable": False, "primary_key": False},
            "updated_at": {"type": "DATETIME", "nullable": False, "primary_key": False},
        },
        "foreign_keys": {},
        "unique_constraints": {},
        "check_constraints": {},
        "indexes": {},
    },
    "messages": {
        "columns": {
            "id": {"type": "VARCHAR(36)", "nullable": False, "primary_key": True},
            "conversation_id": {"type": "VARCHAR(36)", "nullable": False, "primary_key": False},
            "role": {"type": "VARCHAR(20)", "nullable": False, "primary_key": False},
            "content": {"type": "TEXT", "nullable": False, "primary_key": False},
            "model": {"type": "VARCHAR(100)", "nullable": True, "primary_key": False},
            "created_at": {"type": "DATETIME", "nullable": False, "primary_key": False},
        },
        "foreign_keys": {
            "conversation_id": ("conversations", "id", "CASCADE"),
        },
        "unique_constraints": {},
        "check_constraints": {},
        "indexes": {
            "ix_messages_conversation_id": ("conversation_id",),
        },
    },
    "memories": {
        "columns": {
            "id": {"type": "VARCHAR(36)", "nullable": False, "primary_key": True},
            "owner_id": {"type": "VARCHAR(64)", "nullable": False, "primary_key": False},
            "content": {"type": "TEXT", "nullable": False, "primary_key": False},
            "content_hash": {"type": "VARCHAR(64)", "nullable": False, "primary_key": False},
            "category": {"type": "VARCHAR(50)", "nullable": False, "primary_key": False},
            "status": {"type": "VARCHAR(20)", "nullable": False, "primary_key": False},
            "importance": {"type": "FLOAT", "nullable": False, "primary_key": False},
            "is_global": {"type": "BOOLEAN", "nullable": False, "primary_key": False},
            "source_conversation_id": {"type": "VARCHAR(36)", "nullable": True, "primary_key": False},
            "created_at": {"type": "DATETIME", "nullable": False, "primary_key": False},
            "updated_at": {"type": "DATETIME", "nullable": False, "primary_key": False},
        },
        "foreign_keys": {
            "source_conversation_id": ("conversations", "id", "SET NULL"),
        },
        "unique_constraints": {
            "uq_memories_owner_content_hash": ("owner_id", "content_hash"),
        },
        "check_constraints": {
            "ck_memories_global_only_for_instruction": "is_global = 0 OR category = 'instruction'",
        },
        "indexes": {
            "ix_memories_source_conversation_id": ("source_conversation_id",),
            "idx_memories_owner_status_category": ("owner_id", "status", "category"),
            "idx_memories_owner_status_updated": ("owner_id", "status", "updated_at"),
        },
    },
}


class Base(AsyncAttrs, DeclarativeBase):
    """Base class for all SQLAlchemy declarative models."""
    pass


class UTCDateTime(TypeDecorator):
    """
    SQLAlchemy TypeDecorator ensuring datetimes are stored in UTC and always
    returned as timezone-aware UTC datetime objects.

    Handling rules:
    - Bind parameter (Python -> DB):
      * If aware, converted to UTC via .astimezone(timezone.utc).
      * If naive, explicitly assumed to represent UTC and tagged with timezone.utc.
      * Rejects non-datetime inputs with TypeError.
    - Result value (DB -> Python):
      * If naive (standard SQLite behavior), tagged with timezone.utc.
      * If aware, normalized to UTC via .astimezone(timezone.utc).
    """
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            if not isinstance(value, datetime):
                raise TypeError(f"Expected datetime object, got {type(value).__name__}.")
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            else:
                value = value.astimezone(timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if value is not None:
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        return value


def ensure_db_directory_exists(db_url: str) -> None:
    """Ensure parent directory exists for SQLite database files."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if "sqlite" in db_url and ":memory:" not in db_url:
        for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
            if db_url.startswith(prefix):
                file_path = Path(db_url[len(prefix):])
                file_path.parent.mkdir(parents=True, exist_ok=True)
                break


# Ensure data directory exists before establishing connection
ensure_db_directory_exists(settings.DATABASE_URL)

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    future=True,
)


@event.listens_for(engine.sync_engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """Ensure SQLite foreign key constraints are strictly enforced for all connections."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides an asynchronous database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def verify_db_schema(
    target_engine: Optional[AsyncEngine] = None,
    alembic_ini_path: Optional[Path] = None,
) -> None:
    """
    Verify database connectivity, foreign-key enforcement, table schema,
    and Alembic migration head alignment.

    Requirements:
    - Does NOT call Base.metadata.create_all().
    - Uses ScriptDirectory.get_heads() for expected heads.
    - Uses MigrationContext.get_current_heads() for actual database heads.
    - Requires exact head-set equality.
    - Fails clearly if no revisions, missing revisions, outdated revisions,
      missing tables/columns, or multiple unexpected heads.
    - Strictly read-only inspection.
    """
    eng = target_engine or engine
    ini_file = alembic_ini_path or (BACKEND_DIR / "alembic.ini")

    if not ini_file.exists():
        raise DatabaseSchemaError(
            f"Alembic configuration file not found at '{ini_file}'."
        )

    # 1. Resolve expected heads from Alembic migrations scripts
    try:
        cfg = Config(str(ini_file))
        script = ScriptDirectory.from_config(cfg)
        expected_heads = set(script.get_heads())
    except Exception as err:
        raise DatabaseSchemaError(
            f"Failed to inspect Alembic migration directory: {err}"
        ) from err

    if not expected_heads:
        raise DatabaseSchemaError(
            "No migration revisions found in migration directory."
        )

    # 2. Inspect database via sync connection
    def _inspect_sync(sync_conn):
        # A. Foreign key enforcement check
        fk_val = sync_conn.execute(text("PRAGMA foreign_keys")).scalar()

        # B. Table inspection
        insp = inspect(sync_conn)
        existing_tables = set(insp.get_table_names())

        # C. Physical schema inspection using SQLite PRAGMA statements
        physical_schema = {}
        for tbl in existing_tables:
            escaped_tbl = tbl.replace('"', '""')
            table_info = sync_conn.execute(
                text(f'PRAGMA table_info("{escaped_tbl}")')
            ).mappings().all()
            foreign_keys = sync_conn.execute(
                text(f'PRAGMA foreign_key_list("{escaped_tbl}")')
            ).mappings().all()

            index_entries = {}
            unique_names = set()
            index_list = sync_conn.execute(
                text(f'PRAGMA index_list("{escaped_tbl}")')
            ).mappings().all()
            for index_row in index_list:
                index_name = index_row["name"]
                if index_row["origin"] == "u":
                    unique_names.add(index_name)
                index_info = sync_conn.execute(
                    text(f'PRAGMA index_info("{index_name.replace(chr(34), chr(34) * 2)}")')
                ).mappings().all()
                index_entries[index_name] = tuple(row["name"] for row in index_info)

            sql_row = sync_conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = :table_name"
                ),
                {"table_name": tbl},
            ).fetchone()

            physical_schema[tbl] = {
                "columns": table_info,
                "foreign_keys": foreign_keys,
                "indexes": index_entries,
                "unique_names": unique_names,
                "table_sql": sql_row[0] if sql_row else "",
            }

        # D. Alembic actual heads
        context = MigrationContext.configure(sync_conn)
        actual_heads = set(context.get_current_heads())

        return fk_val, existing_tables, physical_schema, actual_heads

    async with eng.connect() as conn:
        fk_val, existing_tables, physical_schema, actual_heads = await conn.run_sync(_inspect_sync)

    # Check foreign keys
    if fk_val != 1:
        raise DatabaseSchemaError(
            "SQLite foreign key enforcement is disabled on the database connection (PRAGMA foreign_keys = 0)."
        )

    # Check for missing tables
    missing_tables = [tbl for tbl in REQUIRED_TABLE_COLUMNS if tbl not in existing_tables]
    if missing_tables:
        if "alembic_version" in missing_tables and len(existing_tables) == 0:
            raise DatabaseNotMigratedError(
                "Database schema is not initialized. No tables exist. "
                "Run 'alembic upgrade head' from the backend directory to initialize the database."
            )
        if "alembic_version" in missing_tables:
            raise DatabaseNotMigratedError(
                "Database tables exist but 'alembic_version' table is missing. "
                "If this is an existing database, stamp it with 'alembic stamp ead0eefd83b4' "
                "or run migrations on a clean database."
            )
        missing_str = ", ".join(sorted(missing_tables))
        raise DatabaseSchemaError(
            f"Required database table(s) missing: {missing_str}. "
            "Run 'alembic upgrade head' to apply pending migrations."
        )

    # Check complete physical schema against the baseline migration
    schema_mismatches = []
    for tbl, expected in EXPECTED_BASELINE_SCHEMA.items():
        if tbl not in physical_schema:
            continue

        actual = physical_schema[tbl]
        actual_columns = {
            row["name"]: {
                "type": str(row["type"]).strip().upper(),
                "nullable": bool(row["notnull"] == 0),
                "primary_key": bool(row["pk"] > 0),
            }
            for row in actual["columns"]
        }
        for column_name, expected_column in expected["columns"].items():
            if column_name not in actual_columns:
                schema_mismatches.append(
                    f"table '{tbl}' missing column '{column_name}'"
                )
                continue

            actual_column = actual_columns[column_name]
            if actual_column["type"] != expected_column["type"]:
                schema_mismatches.append(
                    f"table '{tbl}' column '{column_name}' type mismatch: "
                    f"expected {expected_column['type']}, got {actual_column['type']}"
                )
            if actual_column["nullable"] != expected_column["nullable"]:
                schema_mismatches.append(
                    f"table '{tbl}' column '{column_name}' nullability mismatch: "
                    f"expected nullable={expected_column['nullable']}, "
                    f"got nullable={actual_column['nullable']}"
                )
            if actual_column["primary_key"] != expected_column["primary_key"]:
                schema_mismatches.append(
                    f"table '{tbl}' column '{column_name}' primary-key mismatch"
                )

        actual_column_names = set(actual_columns)
        extra_columns = actual_column_names - set(expected["columns"])
        if extra_columns:
            schema_mismatches.append(
                f"table '{tbl}' has unexpected column(s): {', '.join(sorted(extra_columns))}"
            )

        actual_primary_keys = tuple(
            sorted(
                ((row["pk"], row["name"]) for row in actual["columns"] if row["pk"] > 0),
                key=lambda item: item[0],
            )
        )
        expected_primary_keys = tuple(
            (position, name)
            for position, name in enumerate(
                (name for name, col in expected["columns"].items() if col["primary_key"]),
                start=1,
            )
        )
        if tuple(name for _, name in actual_primary_keys) != tuple(name for _, name in expected_primary_keys):
            schema_mismatches.append(
                f"table '{tbl}' primary-key definition mismatch"
            )

        actual_foreign_keys = {
            row["from"]: (row["table"], row["to"], str(row["on_delete"]).upper())
            for row in actual["foreign_keys"]
        }
        if actual_foreign_keys != expected["foreign_keys"]:
            schema_mismatches.append(
                f"table '{tbl}' foreign-key definition mismatch: "
                f"expected {expected['foreign_keys']}, got {actual_foreign_keys}"
            )

        for index_name, expected_columns in expected["indexes"].items():
            actual_columns = actual["indexes"].get(index_name)
            if actual_columns is None:
                schema_mismatches.append(
                    f"table '{tbl}' missing required index '{index_name}'"
                )
            elif actual_columns != expected_columns:
                schema_mismatches.append(
                    f"table '{tbl}' index '{index_name}' columns mismatch: "
                    f"expected {expected_columns}, got {actual_columns}"
                )

        for unique_name, expected_columns in expected["unique_constraints"].items():
            matching_unique_indexes = [
                columns
                for index_name, columns in actual["indexes"].items()
                if index_name in actual["unique_names"]
                and tuple(columns) == expected_columns
            ]
            if not matching_unique_indexes:
                schema_mismatches.append(
                    f"table '{tbl}' missing unique constraint '{unique_name}'"
                )

        normalized_sql = " ".join(actual["table_sql"].lower().split())
        for check_name, expected_expression in expected["check_constraints"].items():
            normalized_expression = " ".join(expected_expression.lower().split())
            if check_name not in normalized_sql or normalized_expression not in normalized_sql:
                schema_mismatches.append(
                    f"table '{tbl}' missing or incorrect check constraint '{check_name}'"
                )

    if schema_mismatches:
        raise DatabaseSchemaError(
            "Database schema mismatch (" + "; ".join(schema_mismatches) +
            "). Run 'alembic upgrade head' to update schema."
        )

    # Check Alembic revision heads
    if not actual_heads:
        raise DatabaseNotMigratedError(
            "Database has no recorded Alembic revision in 'alembic_version'. "
            "Run 'alembic upgrade head' to apply migrations."
        )

    if actual_heads != expected_heads:
        if len(actual_heads) > 1 and len(expected_heads) == 1:
            raise DatabaseNotMigratedError(
                f"Database has multiple unexpected migration heads {sorted(actual_heads)}, "
                f"expected single head {sorted(expected_heads)}. Resolve migration branches."
            )
        raise DatabaseNotMigratedError(
            f"Database migration mismatch. Database has revision head(s) {sorted(actual_heads)}, "
            f"but application expected {sorted(expected_heads)}. "
            "Run 'alembic upgrade head' to reconcile database schema."
        )

    logger.info("Database schema and Alembic revision verified successfully: heads=%s", sorted(actual_heads))


async def init_db(target_engine: Optional[AsyncEngine] = None) -> None:
    """
    Verify database schema and Alembic migration state on application startup.
    Does NOT call Base.metadata.create_all().
    """
    ensure_db_directory_exists(settings.DATABASE_URL)
    try:
        await verify_db_schema(target_engine=target_engine)
    except Exception:
        if target_engine is not None:
            await target_engine.dispose()
        raise


async def close_db() -> None:
    """Dispose the database engine on application shutdown."""
    await engine.dispose()
