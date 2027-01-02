"""
SQLAlchemy implementations for operational audit, fetch log, digest, watchlist, and LLM receipt repositories.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete as sa_delete
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_security_monitor.domain.entities import (
    Category,
    Digest,
    FetchLog,
    FetchStatus,
    LLMReceipt,
)
from ai_security_monitor.domain.exceptions import EntityNotFoundError
from ai_security_monitor.domain.repositories import (
    DigestRepository,
    FetchLogRepository,
    LLMReceiptRepository,
)
from ai_security_monitor.domain.watchlist import WatchlistRule
from ai_security_monitor.infrastructure.database.models import (
    DigestModel,
    FetchLogModel,
    ReceiptModel,
    WatchlistRuleModel,
)
from ai_security_monitor.infrastructure.database.repositories._shared import (
    _str_to_uuid,
    _uuid_to_str,
)


class SQLAlchemyFetchLogRepository(FetchLogRepository):
    """SQLAlchemy implementation of FetchLogRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, log: FetchLog) -> FetchLog:
        model = FetchLogModel(
            id=_uuid_to_str(log.id),
            source_id=_uuid_to_str(log.source_id),
            source_name=log.source_name,
            status=log.status.value,
            entries_new=log.entries_new,
            entries_total=log.entries_total,
            error_message=log.error_message,
            duration_ms=log.duration_ms,
            fetched_at=log.fetched_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get_recent(self, hours: int = 24, limit: int = 100) -> list[FetchLog]:
        since = datetime.now(UTC) - timedelta(hours=hours)
        stmt = (
            select(FetchLogModel)
            .where(FetchLogModel.fetched_at >= since)
            .order_by(desc(FetchLogModel.fetched_at))
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        models = result.scalars().all()
        return [self._model_to_entity(m) for m in models]

    async def get_by_source(self, source_id: UUID, limit: int = 10) -> list[FetchLog]:
        stmt = (
            select(FetchLogModel)
            .where(FetchLogModel.source_id == _uuid_to_str(source_id))
            .order_by(desc(FetchLogModel.fetched_at))
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        models = result.scalars().all()
        return [self._model_to_entity(m) for m in models]

    async def purge_old_logs(self, older_than_days: int = 7) -> int:
        """Delete fetch logs older than retention window."""
        cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
        del_res = await self._session.execute(
            sa_delete(FetchLogModel).where(FetchLogModel.fetched_at < cutoff)
        )
        return getattr(del_res, "rowcount", 0) or 0

    def _model_to_entity(self, model: FetchLogModel) -> FetchLog:
        return FetchLog(
            id=_str_to_uuid(model.id),
            source_id=_str_to_uuid(model.source_id),
            source_name=model.source_name,
            status=FetchStatus(model.status),
            entries_new=model.entries_new,
            entries_total=model.entries_total,
            error_message=model.error_message,
            duration_ms=model.duration_ms,
            fetched_at=model.fetched_at,
        )


class SQLAlchemyDigestRepository(DigestRepository):
    """SQLAlchemy implementation of DigestRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, digest: Digest) -> Digest:
        model = DigestModel(
            id=_uuid_to_str(digest.id),
            schedule=digest.schedule,
            entries_by_category=digest.entries_by_category,
            total_entries=digest.total_entries,
            period_start=digest.period_start,
            period_end=digest.period_end,
            delivered=digest.delivered,
            delivery_channels=digest.delivery_channels,
            created_at=digest.created_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get(self, digest_id: UUID) -> Digest | None:
        stmt = select(DigestModel).where(DigestModel.id == _uuid_to_str(digest_id))
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def get_latest(self, schedule: str) -> Digest | None:
        stmt = (
            select(DigestModel)
            .where(DigestModel.schedule == schedule)
            .order_by(desc(DigestModel.created_at))
            .limit(1)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def list(self, limit: int = 10) -> list[Digest]:
        stmt = select(DigestModel).order_by(desc(DigestModel.created_at)).limit(limit)
        result = await self._session.execute(stmt)
        models = result.scalars().all()
        return [self._model_to_entity(m) for m in models]

    async def update(self, digest: Digest) -> Digest:
        stmt = select(DigestModel).where(DigestModel.id == _uuid_to_str(digest.id))
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if not model:
            raise EntityNotFoundError("Digest", str(digest.id))

        model.entries_by_category = digest.entries_by_category
        model.total_entries = digest.total_entries
        model.delivered = digest.delivered
        model.delivery_channels = digest.delivery_channels

        await self._session.flush()
        return self._model_to_entity(model)

    async def purge_old_digests(self, older_than_days: int = 7) -> int:
        """Delete temporary generated digests older than retention window."""
        cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
        del_res = await self._session.execute(
            sa_delete(DigestModel).where(DigestModel.created_at < cutoff)
        )
        return getattr(del_res, "rowcount", 0) or 0

    def _model_to_entity(self, model: DigestModel) -> Digest:
        return Digest(
            id=_str_to_uuid(model.id),
            schedule=model.schedule,
            entries_by_category=model.entries_by_category or {},
            total_entries=model.total_entries,
            period_start=model.period_start,
            period_end=model.period_end,
            delivered=model.delivered,
            delivery_channels=model.delivery_channels or [],
            created_at=model.created_at,
        )


class SQLAlchemyWatchlistRepository:
    """SQLAlchemy implementation of Watchlist rules repository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, rule: WatchlistRule) -> WatchlistRule:
        model = WatchlistRuleModel(
            id=_uuid_to_str(rule.id),
            name=rule.name,
            keywords=rule.keywords,
            categories=[
                c.value if hasattr(c, "value") else str(c) for c in rule.categories
            ],
            min_threat_velocity=rule.min_threat_velocity,
            enabled=rule.enabled,
            created_at=rule.created_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get(self, rule_id: UUID) -> WatchlistRule | None:
        stmt = select(WatchlistRuleModel).where(
            WatchlistRuleModel.id == _uuid_to_str(rule_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def list(self, enabled_only: bool = False) -> list[WatchlistRule]:
        stmt = select(WatchlistRuleModel).order_by(desc(WatchlistRuleModel.created_at))
        if enabled_only:
            stmt = stmt.where(WatchlistRuleModel.enabled.is_(True))
        result = await self._session.execute(stmt)
        models = result.scalars().all()
        return [self._model_to_entity(m) for m in models]

    async def delete(self, rule_id: UUID) -> bool:
        stmt = select(WatchlistRuleModel).where(
            WatchlistRuleModel.id == _uuid_to_str(rule_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if not model:
            return False
        await self._session.delete(model)
        await self._session.flush()
        return True

    async def toggle(self, rule_id: UUID, enabled: bool) -> WatchlistRule:
        stmt = select(WatchlistRuleModel).where(
            WatchlistRuleModel.id == _uuid_to_str(rule_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        if not model:
            raise EntityNotFoundError("WatchlistRule", str(rule_id))
        model.enabled = enabled
        await self._session.flush()
        return self._model_to_entity(model)

    def _model_to_entity(self, model: WatchlistRuleModel) -> WatchlistRule:
        return WatchlistRule(
            id=_str_to_uuid(model.id),
            name=model.name,
            keywords=model.keywords or [],
            categories=[
                Category(c)
                for c in (model.categories or [])
                if c in [cat.value for cat in Category]
            ],
            min_threat_velocity=model.min_threat_velocity or 0,
            enabled=model.enabled,
            created_at=model.created_at,
        )


class SQLAlchemyReceiptRepository(LLMReceiptRepository):
    """SQLAlchemy implementation of LLMReceiptRepository for idempotent model calls."""

    def __init__(self, session: AsyncSession):
        self._session = session

    def _model_to_entity(self, model: ReceiptModel) -> LLMReceipt:
        return LLMReceipt(
            id=_str_to_uuid(model.id),
            logical_key=model.logical_key,
            entry_id=_str_to_uuid(model.entry_id) if model.entry_id else None,
            provider=model.provider,
            model=model.model,
            prompt_version=model.prompt_version,
            status=model.status,
            attempts=model.attempts,
            max_attempts=model.max_attempts,
            response_json=model.response_json,
            error_message=model.error_message,
            execution_tier=getattr(model, "execution_tier", None),
            cache_read_input_tokens=getattr(model, "cache_read_input_tokens", 0) or 0,
            cache_creation_input_tokens=getattr(model, "cache_creation_input_tokens", 0)
            or 0,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    async def get_by_key(self, logical_key: str) -> LLMReceipt | None:
        stmt = select(ReceiptModel).where(ReceiptModel.logical_key == logical_key)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def get_by_entry(self, entry_id: UUID) -> list[LLMReceipt]:
        stmt = (
            select(ReceiptModel)
            .where(ReceiptModel.entry_id == _uuid_to_str(entry_id))
            .order_by(desc(ReceiptModel.created_at))
        )
        res = await self._session.execute(stmt)
        return [self._model_to_entity(m) for m in res.scalars()]

    async def record_attempt(
        self,
        logical_key: str,
        provider: str,
        model: str,
        prompt_version: str,
        entry_id: UUID | None = None,
        max_attempts: int = 3,
    ) -> tuple[LLMReceipt, bool]:
        """Record an attempt. Returns (receipt, should_execute)."""
        stmt = select(ReceiptModel).where(ReceiptModel.logical_key == logical_key)
        res = await self._session.execute(stmt)
        existing = res.scalar_one_or_none()

        if existing is None:
            new_model = ReceiptModel(
                logical_key=logical_key,
                entry_id=_uuid_to_str(entry_id) if entry_id else None,
                provider=provider,
                model=model,
                prompt_version=prompt_version,
                status="pending",
                attempts=1,
                max_attempts=max_attempts,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            self._session.add(new_model)
            await self._session.flush()
            return self._model_to_entity(new_model), True

        if existing.status == "succeeded":
            return self._model_to_entity(existing), False

        if existing.status == "failed" and existing.attempts >= existing.max_attempts:
            return self._model_to_entity(existing), False

        existing.attempts += 1
        existing.status = "pending"
        existing.updated_at = datetime.now(UTC)
        await self._session.flush()
        return self._model_to_entity(existing), True

    async def record_success(
        self,
        logical_key: str,
        response_json: dict[str, Any],
        execution_tier: str | None = None,
        cache_read_input_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
    ) -> LLMReceipt:
        stmt = select(ReceiptModel).where(ReceiptModel.logical_key == logical_key)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        if not model:
            model = ReceiptModel(
                logical_key=logical_key,
                provider="unknown",
                model="unknown",
                prompt_version="v1.0",
                status="succeeded",
                attempts=1,
                max_attempts=3,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            self._session.add(model)

        model.status = "succeeded"
        model.response_json = response_json
        model.error_message = None
        if execution_tier is not None:
            model.execution_tier = execution_tier
        if cache_read_input_tokens:
            model.cache_read_input_tokens = cache_read_input_tokens
        if cache_creation_input_tokens:
            model.cache_creation_input_tokens = cache_creation_input_tokens
        model.updated_at = datetime.now(UTC)
        await self._session.flush()
        return self._model_to_entity(model)

    async def record_failure(
        self,
        logical_key: str,
        error_message: str,
    ) -> LLMReceipt:
        stmt = select(ReceiptModel).where(ReceiptModel.logical_key == logical_key)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        if not model:
            raise EntityNotFoundError("ReceiptModel", logical_key)

        model.status = "failed"
        model.error_message = error_message[:2000] if error_message else None
        model.updated_at = datetime.now(UTC)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get_tier_stats(self) -> dict[str, Any]:
        """Aggregate counts and token savings across SLM and prompt caching tiers."""
        stmt = select(
            ReceiptModel.execution_tier,
            func.count(ReceiptModel.id),
            func.sum(ReceiptModel.cache_read_input_tokens),
            func.sum(ReceiptModel.cache_creation_input_tokens),
        ).group_by(ReceiptModel.execution_tier)
        res = await self._session.execute(stmt)

        tier_counts: dict[str, int] = {}
        total_cache_read = 0
        total_cache_creation = 0

        for tier, count, cache_read, cache_create in res.all():
            t_key = tier or "unspecified"
            tier_counts[t_key] = count
            total_cache_read += int(cache_read or 0)
            total_cache_creation += int(cache_create or 0)

        return {
            "tier_counts": tier_counts,
            "local_slm_count": tier_counts.get("local_slm", 0),
            "cloud_cached_count": tier_counts.get("cloud_cached", 0),
            "cloud_uncached_count": tier_counts.get("cloud_uncached", 0),
            "total_cache_read_tokens": total_cache_read,
            "total_cache_creation_tokens": total_cache_creation,
        }
