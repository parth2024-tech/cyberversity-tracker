"""
SQLAlchemy implementation of SourceRepository.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from ai_security_monitor.domain.entities import (
    Category,
    FetchStatus,
    Source,
    SourceType,
)
from ai_security_monitor.domain.exceptions import EntityNotFoundError
from ai_security_monitor.domain.repositories import SourceRepository
from ai_security_monitor.infrastructure.database.models import SourceModel
from ai_security_monitor.infrastructure.database.repositories._shared import (
    _str_to_uuid,
    _uuid_to_str,
)


class SQLAlchemySourceRepository(SourceRepository):
    """SQLAlchemy implementation of SourceRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, source: Source) -> Source:
        model = SourceModel(
            id=_uuid_to_str(source.id),
            name=source.name,
            category=source.category.value,
            type=source.type.value,
            url=source.url,
            query=source.query,
            rate_limit_seconds=source.rate_limit_seconds,
            enabled=source.enabled,
            is_quarantined=source.is_quarantined,
            consecutive_failures=source.consecutive_failures,
            quarantined_at=source.quarantined_at,
            quarantine_reason=source.quarantine_reason,
            trust_tier=int(source.trust_tier) if source.trust_tier in (1, 2, 3) else 2,
            trust_override=source.trust_override,
            last_fetched_at=source.last_fetched_at,
            last_status=source.last_status.value if source.last_status else None,
            last_entries_new=source.last_entries_new,
            config=source.config,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get(self, source_id: UUID) -> Source | None:
        stmt = select(SourceModel).where(SourceModel.id == _uuid_to_str(source_id))
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def get_by_name(self, name: str) -> Source | None:
        if not name or not name.strip():
            return None
        stmt = select(SourceModel).where(SourceModel.name == name.strip()).limit(1)
        result = await self._session.execute(stmt)
        model = result.scalars().first()
        return self._model_to_entity(model) if model else None

    async def get_by_url(self, url: str) -> Source | None:
        if not url or not url.strip():
            return None
        stmt = select(SourceModel).where(SourceModel.url == url.strip()).limit(1)
        result = await self._session.execute(stmt)
        model = result.scalars().first()
        return self._model_to_entity(model) if model else None

    async def list(self, enabled_only: bool = False) -> list[Source]:
        stmt = select(SourceModel)
        if enabled_only:
            stmt = stmt.where(SourceModel.enabled.is_(True))
        stmt = stmt.order_by(SourceModel.category, SourceModel.name)
        result = await self._session.execute(stmt)
        models = result.scalars().all()
        return [self._model_to_entity(m) for m in models]

    async def update(self, source: Source) -> Source:
        stmt = select(SourceModel).where(SourceModel.id == _uuid_to_str(source.id))
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if not model:
            raise EntityNotFoundError("Source", str(source.id))

        model.name = source.name
        model.category = source.category.value
        model.type = source.type.value
        model.url = source.url
        model.query = source.query
        model.rate_limit_seconds = source.rate_limit_seconds
        model.enabled = source.enabled
        model.is_quarantined = source.is_quarantined
        model.consecutive_failures = source.consecutive_failures
        model.quarantined_at = source.quarantined_at
        model.quarantine_reason = source.quarantine_reason
        model.trust_tier = (
            int(source.trust_tier) if source.trust_tier in (1, 2, 3) else 2
        )
        model.trust_override = source.trust_override
        model.last_fetched_at = source.last_fetched_at
        model.last_status = source.last_status.value if source.last_status else None
        model.last_entries_new = source.last_entries_new
        model.config = source.config
        model.updated_at = datetime.now(UTC)

        await self._session.flush()
        return self._model_to_entity(model)

    async def delete(self, source_id: UUID) -> bool:
        stmt = select(SourceModel).where(SourceModel.id == _uuid_to_str(source_id))
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if not model:
            return False

        await self._session.delete(model)
        return True

    async def toggle_enabled(self, source_id_or_name: str, enabled: bool) -> bool:
        """Enable or disable a source by UUID or name slug."""
        try:
            uid_str = _uuid_to_str(UUID(source_id_or_name))
            cond = SourceModel.id == uid_str
        except ValueError:
            cond = or_(
                SourceModel.name == source_id_or_name,
                SourceModel.id.like(f"{source_id_or_name}%"),
            )

        result = await self._session.execute(
            sa_update(SourceModel)
            .where(cond)
            .values(enabled=enabled, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        self._session.expire_all()
        return bool(getattr(result, "rowcount", 0) > 0)

    async def clear_stale_validators(self, min_entries: int = 3) -> int:
        """Clear ETag and Last-Modified validators for sources with fewer than min_entries (Defect Ledger D3)."""
        stmt = text(
            "UPDATE sources SET config = json_remove(json_remove(config, '$.etag'), '$.last_modified') "
            "WHERE id IN ("
            "  SELECT s.id FROM sources s "
            "  LEFT JOIN entries e ON s.id = e.source_id AND (e.is_purged IS NULL OR e.is_purged = 0) "
            f"  GROUP BY s.id HAVING COUNT(e.id) < {int(min_entries)}"
            ") AND (json_extract(config, '$.etag') IS NOT NULL OR json_extract(config, '$.last_modified') IS NOT NULL)"
        )
        res = await self._session.execute(stmt)
        self._session.expire_all()
        return getattr(res, "rowcount", 0) or 0

    def _model_to_entity(self, model: SourceModel) -> Source:
        try:
            cat_enum = Category(model.category)
        except ValueError:
            cat_enum = Category.AI_TECH

        try:
            type_enum = SourceType(model.type)
        except ValueError:
            type_enum = SourceType.RSS

        return Source(
            id=_str_to_uuid(model.id),
            name=model.name,
            category=cat_enum,
            type=type_enum,
            url=model.url or "",
            query=model.query,
            rate_limit_seconds=model.rate_limit_seconds,
            enabled=model.enabled,
            is_quarantined=getattr(model, "is_quarantined", False) or False,
            consecutive_failures=getattr(model, "consecutive_failures", 0) or 0,
            quarantined_at=getattr(model, "quarantined_at", None),
            quarantine_reason=getattr(model, "quarantine_reason", None),
            trust_tier=int(getattr(model, "trust_tier", 2) or 2),
            trust_override=getattr(model, "trust_override", None),
            last_fetched_at=model.last_fetched_at,
            last_status=FetchStatus(model.last_status) if model.last_status else None,
            last_entries_new=model.last_entries_new,
            tier=float((model.config or {}).get("tier", 2.0)),
            config=model.config or {},
            created_at=model.created_at,
            updated_at=model.updated_at,
        )
