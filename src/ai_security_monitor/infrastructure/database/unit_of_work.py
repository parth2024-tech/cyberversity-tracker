"""
Unit of Work pattern for transaction management.
Ensures atomic operations across multiple repositories.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from ai_security_monitor.infrastructure.database.connection import db_manager
from ai_security_monitor.infrastructure.database.repositories import (
    SQLAlchemyAnalysisRepository,
    SQLAlchemyCouncilReviewRepository,
    SQLAlchemyDigestRepository,
    SQLAlchemyEntityRepository,
    SQLAlchemyEntryRepository,
    SQLAlchemyFetchLogRepository,
    SQLAlchemyReceiptRepository,
    SQLAlchemySourceRepository,
    SQLAlchemyWatchlistRepository,
)


class UnitOfWork:
    """
    Unit of Work manages transactions and provides repository access.
    All repositories share the same session for atomic operations.
    """

    def __init__(
        self, session: AsyncSession | None = None, write: bool = False
    ):
        self._session = session
        self._write = write
        self._owns_session = session is None

        # Repositories (lazy initialized)
        self._entries: SQLAlchemyEntryRepository | None = None
        self._analysis: SQLAlchemyAnalysisRepository | None = None
        self._sources: SQLAlchemySourceRepository | None = None
        self._fetch_logs: SQLAlchemyFetchLogRepository | None = None
        self._digests: SQLAlchemyDigestRepository | None = None
        self._watchlist: SQLAlchemyWatchlistRepository | None = None
        self._receipts: SQLAlchemyReceiptRepository | None = None
        self._entities: SQLAlchemyEntityRepository | None = None
        self._council: SQLAlchemyCouncilReviewRepository | None = None

    @property
    def session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError(
                "UnitOfWork not started. Use async with or call __aenter__"
            )
        return self._session

    @property
    def entries(self) -> SQLAlchemyEntryRepository:
        if self._entries is None:
            self._entries = SQLAlchemyEntryRepository(self.session)
        return self._entries

    @property
    def analysis(self) -> SQLAlchemyAnalysisRepository:
        if self._analysis is None:
            self._analysis = SQLAlchemyAnalysisRepository(self.session)
        return self._analysis

    @property
    def analyses(self) -> SQLAlchemyAnalysisRepository:
        return self.analysis

    @property
    def sources(self) -> SQLAlchemySourceRepository:
        if self._sources is None:
            self._sources = SQLAlchemySourceRepository(self.session)
        return self._sources

    @property
    def fetch_logs(self) -> SQLAlchemyFetchLogRepository:
        if self._fetch_logs is None:
            self._fetch_logs = SQLAlchemyFetchLogRepository(self.session)
        return self._fetch_logs

    @property
    def digests(self) -> SQLAlchemyDigestRepository:
        if self._digests is None:
            self._digests = SQLAlchemyDigestRepository(self.session)
        return self._digests

    @property
    def watchlist(self) -> SQLAlchemyWatchlistRepository:
        if self._watchlist is None:
            self._watchlist = SQLAlchemyWatchlistRepository(self.session)
        return self._watchlist

    @property
    def receipts(self) -> SQLAlchemyReceiptRepository:
        if self._receipts is None:
            self._receipts = SQLAlchemyReceiptRepository(self.session)
        return self._receipts

    @property
    def entities(self) -> SQLAlchemyEntityRepository:
        if self._entities is None:
            self._entities = SQLAlchemyEntityRepository(self.session)
        return self._entities

    @property
    def council(self) -> SQLAlchemyCouncilReviewRepository:
        if self._council is None:
            self._council = SQLAlchemyCouncilReviewRepository(self.session)
        return self._council

    async def __aenter__(self) -> "UnitOfWork":
        if self._owns_session:
            # write=True: BEGIN IMMEDIATE session (RESERVED lock at txn
            # start) for read-modify-write callers; default stays deferred
            # so WAL readers run concurrently. An externally supplied
            # session keeps its own isolation level.
            self._session = (
                db_manager.new_write_session()
                if self._write
                else db_manager.session_factory()
            )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is not None:
                await self.rollback()
            else:
                await self.commit()
        except Exception:
            try:
                await self.rollback()
            except Exception:
                pass
            raise
        finally:
            if self._owns_session and self._session:
                await self._session.close()
                self._session = None

    async def commit(self) -> None:
        """Commit the transaction. Errors propagate to the caller: never
        rollback-then-retry-commit, which would silently discard pending
        writes (rollback clears SQLAlchemy's pending state)."""
        await self.session.commit()

    async def rollback(self) -> None:
        """Rollback the transaction."""
        await self.session.rollback()

    async def flush(self) -> None:
        """Flush pending changes without committing."""
        await self.session.flush()


@asynccontextmanager
async def unit_of_work() -> AsyncGenerator[UnitOfWork, None]:
    """Context manager for UnitOfWork - use in services."""
    uow = UnitOfWork()
    async with uow:
        yield uow


async def get_unit_of_work() -> AsyncGenerator[UnitOfWork, None]:
    """FastAPI dependency for UnitOfWork (deferred read session)."""
    async with unit_of_work() as uow:
        yield uow


async def get_write_unit_of_work() -> AsyncGenerator[UnitOfWork, None]:
    """FastAPI dependency for write UnitOfWork (BEGIN IMMEDIATE).

    Use for mutating handlers that read-then-write in one transaction so
    concurrent ingestion + user triage serialize at BEGIN (busy_timeout)
    instead of deadlocking on a deferred lock upgrade."""
    async with UnitOfWork(write=True) as uow:
        yield uow


SqlAlchemyUnitOfWork = UnitOfWork
