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

        # C. Column inspection for present tables
        missing_columns = {}
        for tbl, required_cols in REQUIRED_TABLE_COLUMNS.items():
            if tbl in existing_tables:
                actual_cols = {col["name"] for col in insp.get_columns(tbl)}
                missing = required_cols - actual_cols
                if missing:
                    missing_columns[tbl] = missing

        # D. Alembic actual heads
        context = MigrationContext.configure(sync_conn)
        actual_heads = set(context.get_current_heads())

        return fk_val, existing_tables, missing_columns, actual_heads

    async with eng.connect() as conn:
        fk_val, existing_tables, missing_columns, actual_heads = await conn.run_sync(_inspect_sync)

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

    # Check for missing required columns
    if missing_columns:
        details = "; ".join(
            f"table '{tbl}' missing column(s): {', '.join(sorted(cols))}"
            for tbl, cols in missing_columns.items()
        )
        raise DatabaseSchemaError(
            f"Database schema mismatch ({details}). Run 'alembic upgrade head' to update schema."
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
    await verify_db_schema(target_engine=target_engine)


async def close_db() -> None:
    """Dispose the database engine on application shutdown."""
    await engine.dispose()
