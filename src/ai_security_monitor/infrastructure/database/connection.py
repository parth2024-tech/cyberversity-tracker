"""
Database connection and session management.
Async SQLAlchemy with SQLite (aiosqlite) for zero-cost deployment.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ai_security_monitor.config.settings import settings

logger = logging.getLogger(__name__)


def _ensure_seed_database(db_path: str) -> None:
    """Ensure SQLite database directory exists without auto-seeding dummy entries."""
    import os

    dir_name = os.path.dirname(db_path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    return


def load_sqlite_vec_extension(raw_conn: Any) -> bool:
    """Robustly load sqlite-vec extension into a raw sqlite3 connection, with fallback to shared object discovery."""
    import glob
    import logging
    import os

    logger = logging.getLogger(__name__)

    conn: Any = raw_conn
    while hasattr(conn, "_connection"):
        conn = conn._connection

    if not hasattr(conn, "enable_load_extension"):
        return False

    loaded = False
    try:
        conn.enable_load_extension(True)
        try:
            import sqlite_vec

            sqlite_vec.load(conn)
            loaded = True
        except Exception:
            pass

        if not loaded:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            candidates = [
                os.path.normpath(
                    os.path.join(
                        base_dir,
                        "../../../../../.venv/lib/python3.12/site-packages/sqlite_vec/vec0.so",
                    )
                ),
                *glob.glob(
                    os.path.normpath(
                        os.path.join(
                            base_dir,
                            "../../../../../.venv/lib/python*/site-packages/sqlite_vec/vec0.so",
                        )
                    )
                ),
                *glob.glob(
                    "/home/thor/Desktop/ai-security-monitor/.venv/lib/python*/site-packages/sqlite_vec/vec0.so"
                ),
                *glob.glob(
                    os.path.expanduser(
                        "~/.venv/lib/python*/site-packages/sqlite_vec/vec0.so"
                    )
                ),
            ]
            for cand in candidates:
                if os.path.exists(cand):
                    try:
                        conn.load_extension(cand)
                        loaded = True
                        break
                    except Exception:
                        pass
    except Exception as exc:
        logger.debug("Failed to enable extension loading for sqlite-vec: %s", exc)
    finally:
        try:
            conn.enable_load_extension(False)
        except Exception:
            pass

    return loaded


class DatabaseManager:
    """Manages database engine and sessions."""

    def __init__(self, url: str | None = None, echo: bool | None = None):
        self._custom_url = url
        self._echo = echo if echo is not None else settings.database.echo
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._write_session_factory: async_sessionmaker[AsyncSession] | None = None

    @property
    def url(self) -> str:
        if self._custom_url is not None:
            return self._custom_url
        return settings.database.resolved_url

    def reset(self) -> None:
        """Reset lazy engine and session factory to force re-evaluation of URL."""
        self._engine = None
        self._session_factory = None
        self._write_session_factory = None

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = self._create_engine()
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is None:
            self._session_factory = async_sessionmaker(
                self.engine,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
        return self._session_factory

    @property
    def write_session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Sessions whose transactions BEGIN IMMEDIATE (SQLite RESERVED lock
        taken at transaction start). Use for read-modify-write callers so
        concurrent writers serialize in busy_timeout instead of failing
        with 'database is locked' at their first write."""
        if self._write_session_factory is None:
            self._write_session_factory = async_sessionmaker(
                self.engine.execution_options(isolation_level="SERIALIZABLE"),
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
        return self._write_session_factory

    def new_write_session(self) -> AsyncSession:
        """Create a session that BEGINs IMMEDIATE on first use (SQLite)."""
        return self.write_session_factory()

    def _create_engine(self) -> AsyncEngine:
        """Create async engine with appropriate configuration."""
        # For SQLite, ensure directory exists and use NullPool
        if self.url.startswith("sqlite"):
            import os

            db_path = (
                self.url.replace("sqlite+aiosqlite:///", "")
                .replace("sqlite:///", "")
                .split("?")[0]
            )
            dir_name = os.path.dirname(db_path)
            if dir_name:
                os.makedirs(dir_name, exist_ok=True)

            # Auto-seed initial intelligence database on fresh cloud boot
            _ensure_seed_database(db_path)

            engine = create_async_engine(
                self.url,
                echo=self._echo,
                poolclass=NullPool,
                connect_args={"check_same_thread": False},
            )
        else:
            engine = create_async_engine(
                self.url,
                echo=self._echo,
                pool_size=settings.database.pool_size,
                max_overflow=settings.database.max_overflow,
            )

        # Enable WAL mode for SQLite
        if self.url.startswith("sqlite"):

            @event.listens_for(engine.sync_engine, "connect")
            def set_sqlite_pragma(dbapi_connection, connection_record):
                # Disable pysqlite automatic transactions so SQLAlchemy's
                # "begin" listener (below) issues BEGIN / BEGIN IMMEDIATE.
                dbapi_connection.isolation_level = None
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.execute("PRAGMA synchronous=NORMAL")
                # Memory-optimized SQLite PRAGMAs for Render 512MB Free Tier
                cursor.execute(
                    f"PRAGMA cache_size={settings.database.sqlite_cache_size}"
                )  # 4MB page cache
                cursor.execute(
                    "PRAGMA temp_store=FILE"
                )  # spill temp tables to disk, preserving heap
                cursor.execute(
                    f"PRAGMA mmap_size={settings.database.sqlite_mmap_size}"
                )  # 32MB mmap (down from 256MB)
                cursor.execute(
                    f"PRAGMA wal_autocheckpoint={settings.database.sqlite_wal_autocheckpoint}"
                )  # checkpoint every 100 pages (400KB)
                try:
                    cursor.execute("PRAGMA auto_vacuum = INCREMENTAL")
                except Exception:
                    pass
                cursor.close()

                # Zero-Daemon In-Process Vector Memory: sqlite-vec extension (Pillar 1)
                load_sqlite_vec_extension(dbapi_connection)

            @event.listens_for(engine.sync_engine, "begin")
            def do_begin(conn: Any) -> None:
                # Read/write lock separation: default sessions begin DEFERRED
                # so WAL readers run concurrently without taking (or waiting
                # on) the RESERVED write lock. Sessions created with
                # isolation_level="SERIALIZABLE" (see
                # _write_session_factory) begin IMMEDIATE, serializing
                # read-modify-write transactions at BEGIN instead of letting
                # them deadlock at first write. busy_timeout (30s) covers the
                # wait either way.
                if conn.get_execution_options().get("isolation_level") == "SERIALIZABLE":
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    conn.exec_driver_sql("BEGIN")

        return engine

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        """Get a database session with automatic transaction management.

        Default (deferred) BEGIN: WAL readers run concurrently. On success
        the transaction commits; on any error it rolls back and re-raises.
        Never retry commit() after rollback(): rollback clears SQLAlchemy's
        pending state, so a second commit would silently succeed with zero
        writes (silent data loss).
        """
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    @asynccontextmanager
    async def _write_session_cm(
        self, session: AsyncSession
    ) -> AsyncGenerator[AsyncSession, None]:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[AsyncSession, None]:
        """Explicit (deferred) transaction context manager."""
        async with self.session() as session:
            async with session.begin():
                yield session

    @asynccontextmanager
    async def write_transaction(self) -> AsyncGenerator[AsyncSession, None]:
        """Write transaction: BEGIN IMMEDIATE takes the RESERVED lock at
        transaction start, so read-modify-write callers serialize here
        (busy_timeout) instead of deadlocking at their first write."""
        async with self._write_session_cm(self.new_write_session()) as session:
            yield session

    async def close(self) -> None:
        """Close the engine and all connections."""
        if self._engine:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None
            self._write_session_factory = None

    async def health_check(self) -> bool:
        """Check database connectivity."""
        try:
            async with self.session() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def init_db(self) -> None:
        """Initialize database tables, FTS5 full-text index, and sqlite-vec index.

        Fresh/in-memory DBs get the full schema from `Base.metadata.create_all`.
        Existing persistent DBs rely on Alembic migrations (`alembic upgrade head`)
        as the single authoritative schema evolution source.
        """
        db_path = None
        if self.url.startswith("sqlite"):
            db_path = (
                self.url.replace("sqlite+aiosqlite:///", "")
                .replace("sqlite:///", "")
                .split("?")[0]
            )
            _ensure_seed_database(db_path)
        from ai_security_monitor.infrastructure.database.models import Base

        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        if self.url.startswith("sqlite"):
            # Zero-Daemon Search: SQLite FTS5 Full-Text Index with Technical Tokenizer (unicode61 tokenchars '.-_+#')
            try:
                async with self.engine.begin() as conn:
                    fts_sql_res = await conn.execute(
                        text("SELECT sql FROM sqlite_master WHERE name = 'entries_fts'")
                    )
                    fts_sql_row = fts_sql_res.fetchone()
                    needs_fts_rebuild = False
                    if fts_sql_row and (
                        "tokenchars" not in (fts_sql_row[0] or "")
                        or "content=" in (fts_sql_row[0] or "")
                    ):
                        await conn.execute(text("DROP TRIGGER IF EXISTS entries_ai"))
                        await conn.execute(text("DROP TRIGGER IF EXISTS entries_au"))
                        await conn.execute(text("DROP TRIGGER IF EXISTS entries_ad"))
                        await conn.execute(text("DROP TABLE IF EXISTS entries_fts"))
                        needs_fts_rebuild = True

                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5("
                            "title, summary, category, entry_id UNINDEXED, "
                            "tokenize = \"unicode61 tokenchars '.-_+#'\""
                            ")"
                        )
                    )
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_ai"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_au"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_cascade_bd"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS analysis_cascade_bd"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS analysis_evidence_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS analysis_outcome_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_analysis_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_entities_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_council_ad"))
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_receipts_ad"))

                    await conn.execute(
                        text(
                            "CREATE TRIGGER entries_ai AFTER INSERT ON entries BEGIN "
                            "DELETE FROM entries_fts WHERE entry_id = new.id; "
                            "INSERT INTO entries_fts(entry_id, title, summary, category) "
                            "VALUES (new.id, new.title, new.summary, new.category); "
                            "END;"
                        )
                    )
                    await conn.execute(
                        text(
                            "CREATE TRIGGER entries_au AFTER UPDATE ON entries BEGIN "
                            "DELETE FROM entries_fts WHERE entry_id = old.id; "
                            "INSERT INTO entries_fts(entry_id, title, summary, category) "
                            "VALUES (new.id, new.title, new.summary, new.category); "
                            "END;"
                        )
                    )
                    await conn.execute(
                        text(
                            "CREATE TRIGGER IF NOT EXISTS analysis_cascade_bd BEFORE DELETE ON entry_analysis BEGIN "
                            "DELETE FROM analysis_evidence WHERE analysis_id = old.id; "
                            "DELETE FROM analysis_outcome WHERE analysis_id = old.id; "
                            "END;"
                        )
                    )
                    await conn.execute(
                        text(
                            "CREATE TRIGGER IF NOT EXISTS entries_cascade_bd BEFORE DELETE ON entries BEGIN "
                            "DELETE FROM analysis_evidence WHERE analysis_id IN (SELECT id FROM entry_analysis WHERE entry_id = old.id); "
                            "DELETE FROM analysis_outcome WHERE analysis_id IN (SELECT id FROM entry_analysis WHERE entry_id = old.id); "
                            "DELETE FROM entry_analysis WHERE entry_id = old.id; "
                            "DELETE FROM entry_entities WHERE entry_id = old.id; "
                            "DELETE FROM council_reviews WHERE entry_id = old.id; "
                            "DELETE FROM llm_receipts WHERE entry_id = old.id; "
                            "UPDATE documents SET entry_id = NULL WHERE entry_id = old.id; "
                            "DELETE FROM entries_fts WHERE entry_id = old.id; "
                            "END;"
                        )
                    )
                    fts_count_res = await conn.execute(
                        text("SELECT count(*) FROM entries_fts")
                    )
                    entries_count_res = await conn.execute(
                        text("SELECT count(*) FROM entries WHERE is_purged = 0")
                    )
                    if needs_fts_rebuild or (
                        (fts_count_res.scalar() or 0) == 0
                        and (entries_count_res.scalar() or 0) > 0
                    ):
                        await conn.execute(
                            text(
                                "INSERT INTO entries_fts(entry_id, title, summary, category) "
                                "SELECT id, title, summary, category FROM entries "
                                "WHERE is_purged = 0"
                            )
                        )
                        await conn.execute(
                            text("INSERT INTO entries_fts(entries_fts) VALUES('rebuild')")
                        )
            except Exception as exc:
                err_msg = str(exc).lower()
                if "already exists" in err_msg:
                    logger.debug("FTS5 object already exists (benign): %s", exc)
                elif "no such module" in err_msg:
                    logger.warning("SQLite FTS5 extension unavailable: %s", exc)
                else:
                    logger.error(
                        "FTS5 initialization failed (possible SQLite/FTS corruption): %s",
                        exc,
                        exc_info=True,
                    )
                    raise

            # Zero-Daemon Vector Memory: sqlite-vec vec0 Virtual Table (Pillar 1)
            try:
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS entries_vec USING vec0("
                            "entry_id text primary key, "
                            "embedding float[384]"
                            ")"
                        )
                    )
                    await conn.execute(text("DROP TRIGGER IF EXISTS entries_vec_ad"))
                    await conn.execute(
                        text(
                            "CREATE TRIGGER IF NOT EXISTS entries_vec_bd BEFORE DELETE ON entries BEGIN "
                            "DELETE FROM entries_vec WHERE entry_id = old.id; "
                            "END;"
                        )
                    )
            except Exception as exc:
                err_msg = str(exc).lower()
                if "no such module" in err_msg:
                    logger.debug(
                        "sqlite-vec extension unavailable; skipping entries_vec virtual table: %s",
                        exc,
                    )
                elif "already exists" in err_msg:
                    logger.debug("entries_vec already exists (benign): %s", exc)
                else:
                    logger.error(
                        "sqlite-vec initialization failed: %s",
                        exc,
                        exc_info=True,
                    )

    async def maintain_fts_and_storage(self) -> None:
        """Run FTS segment optimization, incremental vacuum, and PRAGMA optimize."""
        if not self.url.startswith("sqlite"):
            return
        async with self.engine.begin() as conn:
            try:
                await conn.execute(
                    text("INSERT INTO entries_fts(entries_fts) VALUES('optimize')")
                )
            except Exception as exc:
                logger.warning("FTS5 segment optimize skipped: %s", exc)
            try:
                await conn.execute(text("PRAGMA incremental_vacuum"))
            except Exception as exc:
                logger.debug("PRAGMA incremental_vacuum skipped: %s", exc)
            try:
                await conn.execute(text("PRAGMA optimize"))
            except Exception as exc:
                logger.debug("PRAGMA optimize skipped: %s", exc)


# Global database manager instance
db_manager = DatabaseManager()


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency for getting a database session."""
    async with db_manager.session() as session:
        yield session
