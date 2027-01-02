"""
SQLAlchemy implementations for analysis, AI entity, and council review repositories.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai_security_monitor.domain.entities import (
    AIEntity,
    Analysis,
    AnalysisModel,
    CouncilReview,
    EntityType,
)
from ai_security_monitor.domain.exceptions import EntityNotFoundError
from ai_security_monitor.domain.repositories import (
    AIEntityRepository,
    AnalysisRepository,
    CouncilReviewRepository,
)
from ai_security_monitor.infrastructure.database.models import (
    AnalysisModel as AnalysisModelDB,
)
from ai_security_monitor.infrastructure.database.models import (
    CouncilReviewModel,
    EntryEntityModel,
    EntryModel,
)
from ai_security_monitor.infrastructure.database.repositories._shared import (
    _str_to_uuid,
    _uuid_to_str,
)


class SQLAlchemyAnalysisRepository(AnalysisRepository):
    """SQLAlchemy implementation of AnalysisRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    async def add(self, analysis: Analysis) -> Analysis:
        model = AnalysisModelDB(
            id=_uuid_to_str(analysis.id),
            entry_id=_uuid_to_str(analysis.entry_id),
            attack_vector=analysis.attack_vector,
            risk_assessment=analysis.risk_assessment,
            mitigation=analysis.mitigation,
            threat_velocity=analysis.threat_velocity,
            severity_index=analysis.severity_index,
            blast_radius_score=analysis.blast_radius_score,
            affected_ecosystem=analysis.affected_ecosystem,
            is_pre_cve_warning=analysis.is_pre_cve_warning,
            attack_archetype=analysis.attack_archetype,
            weaponization_potential=analysis.weaponization_potential
            or "Production Ready",
            mitre_attack_id=analysis.mitre_attack_id,
            mitre_technique=analysis.mitre_technique,
            model=analysis.model.value,
            confidence=analysis.confidence,
            decision_brief=analysis.decision_brief,
            created_at=analysis.created_at,
            updated_at=analysis.updated_at,
        )
        self._session.add(model)
        await self._session.flush()
        return self._model_to_entity(model)

    async def get(self, entry_id: UUID) -> Analysis | None:
        stmt = select(AnalysisModelDB).where(
            AnalysisModelDB.entry_id == _uuid_to_str(entry_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def get_by_entry(self, entry_id: UUID) -> Analysis | None:
        return await self.get(entry_id)

    async def get_by_id(self, analysis_id: UUID) -> Analysis | None:
        stmt = select(AnalysisModelDB).where(
            AnalysisModelDB.id == _uuid_to_str(analysis_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def update(self, analysis: Analysis) -> Analysis:
        stmt = select(AnalysisModelDB).where(
            AnalysisModelDB.id == _uuid_to_str(analysis.id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if not model:
            raise EntityNotFoundError("Analysis", str(analysis.id))

        model.attack_vector = analysis.attack_vector
        model.risk_assessment = analysis.risk_assessment
        model.mitigation = analysis.mitigation
        model.threat_velocity = analysis.threat_velocity
        model.severity_index = analysis.severity_index
        model.blast_radius_score = analysis.blast_radius_score
        model.affected_ecosystem = analysis.affected_ecosystem
        model.is_pre_cve_warning = analysis.is_pre_cve_warning
        model.attack_archetype = analysis.attack_archetype
        model.weaponization_potential = (
            analysis.weaponization_potential or "Production Ready"
        )
        model.mitre_attack_id = analysis.mitre_attack_id
        model.mitre_technique = analysis.mitre_technique
        model.model = analysis.model.value
        model.confidence = analysis.confidence
        model.decision_brief = analysis.decision_brief
        model.updated_at = datetime.now(UTC)

        await self._session.flush()
        return self._model_to_entity(model)

    async def delete(self, entry_id: UUID) -> bool:
        stmt = select(AnalysisModelDB).where(
            AnalysisModelDB.entry_id == _uuid_to_str(entry_id)
        )
        result = await self._session.execute(stmt)
        model = result.scalar_one_or_none()

        if not model:
            return False

        await self._session.delete(model)
        return True

    async def count_high_velocity(self, threshold: int = 70) -> int:
        stmt = select(func.count(AnalysisModelDB.id)).where(
            AnalysisModelDB.threat_velocity >= threshold
        )
        result = await self._session.execute(stmt)
        return result.scalar() or 0

    async def count_pre_cve_warnings(self) -> int:
        stmt = select(func.count(AnalysisModelDB.id)).where(
            AnalysisModelDB.is_pre_cve_warning.is_(True)
        )
        result = await self._session.execute(stmt)
        return result.scalar() or 0

    def _model_to_entity(self, model: AnalysisModelDB) -> Analysis:
        return Analysis(
            id=_str_to_uuid(model.id),
            entry_id=_str_to_uuid(model.entry_id),
            attack_vector=model.attack_vector,
            risk_assessment=model.risk_assessment,
            mitigation=model.mitigation,
            threat_velocity=model.threat_velocity,
            severity_index=model.severity_index,
            blast_radius_score=model.blast_radius_score,
            affected_ecosystem=model.affected_ecosystem,
            is_pre_cve_warning=model.is_pre_cve_warning,
            attack_archetype=model.attack_archetype,
            weaponization_potential=model.weaponization_potential,
            mitre_attack_id=getattr(model, "mitre_attack_id", None),
            mitre_technique=getattr(model, "mitre_technique", None),
            model=AnalysisModel(model.model)
            if model.model in [m.value for m in AnalysisModel]
            else AnalysisModel.HEURISTIC,
            confidence=model.confidence,
            decision_brief=getattr(model, "decision_brief", None),
            created_at=model.created_at,
            updated_at=model.updated_at,
        )


class SQLAlchemyEntityRepository(AIEntityRepository):
    """SQLAlchemy implementation of AIEntityRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    def _model_to_entity(self, model: EntryEntityModel) -> AIEntity:
        try:
            e_type = EntityType(model.entity_type)
        except ValueError:
            e_type = EntityType.MODEL
        return AIEntity(
            id=_str_to_uuid(model.id),
            entry_id=_str_to_uuid(model.entry_id),
            entity_type=e_type,
            name=model.name,
            display_name=model.display_name,
            metric_value=model.metric_value,
            context=model.context,
            confidence=model.confidence,
            created_at=model.created_at,
        )

    async def add_all(self, entities: list[AIEntity]) -> list[AIEntity]:
        """Persist a list of extracted entities, updating duplicates idempotently."""
        if not entities:
            return []

        models: list[EntryEntityModel] = []
        for ent in entities:
            type_str = (
                ent.entity_type.value
                if hasattr(ent.entity_type, "value")
                else str(ent.entity_type)
            )
            stmt = select(EntryEntityModel).where(
                EntryEntityModel.entry_id == _uuid_to_str(ent.entry_id),
                EntryEntityModel.entity_type == type_str,
                EntryEntityModel.name == ent.name,
            )
            res = await self._session.execute(stmt)
            existing = res.scalar_one_or_none()
            if existing:
                if ent.metric_value:
                    existing.metric_value = ent.metric_value
                if ent.context:
                    existing.context = ent.context
                models.append(existing)
            else:
                new_m = EntryEntityModel(
                    id=_uuid_to_str(ent.id),
                    entry_id=_uuid_to_str(ent.entry_id),
                    entity_type=type_str,
                    name=ent.name,
                    display_name=ent.display_name,
                    metric_value=ent.metric_value,
                    context=ent.context,
                    confidence=ent.confidence,
                    created_at=ent.created_at or datetime.now(UTC),
                )
                self._session.add(new_m)
                models.append(new_m)

        await self._session.flush()
        return [self._model_to_entity(m) for m in models]

    async def get_by_entry(self, entry_id: UUID) -> list[AIEntity]:
        """Retrieve all entities for a specific entry."""
        stmt = (
            select(EntryEntityModel)
            .where(EntryEntityModel.entry_id == _uuid_to_str(entry_id))
            .order_by(EntryEntityModel.created_at.asc())
        )
        res = await self._session.execute(stmt)
        return [self._model_to_entity(m) for m in res.scalars()]

    async def query_timeline(
        self,
        name: str | None = None,
        entity_type: EntityType | str | None = None,
        days: int = 14,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query chronological timeline of mentions across the freshness window (max 14 days)."""
        safe_days = min(max(1, days), 14)
        since_date = datetime.now(UTC) - timedelta(days=safe_days)

        stmt = (
            select(EntryEntityModel, EntryModel)
            .join(EntryModel, EntryEntityModel.entry_id == EntryModel.id)
            .where(EntryModel.published_at >= since_date)
            .order_by(EntryModel.published_at.desc())
            .limit(min(limit, 100))
        )

        if name:
            clean_name = name.strip().lower()
            stmt = stmt.where(
                or_(
                    EntryEntityModel.name == clean_name,
                    EntryEntityModel.name.contains(clean_name),
                    EntryEntityModel.display_name.contains(name.strip()),
                )
            )

        if entity_type:
            type_val = (
                entity_type.value if hasattr(entity_type, "value") else str(entity_type)
            )
            stmt = stmt.where(EntryEntityModel.entity_type == type_val)

        res = await self._session.execute(stmt)
        timeline: list[dict[str, Any]] = []
        for ent_m, entry_m in res.all():
            timeline.append(
                {
                    "entity_id": ent_m.id,
                    "entry_id": entry_m.id,
                    "entity_type": ent_m.entity_type,
                    "name": ent_m.name,
                    "display_name": ent_m.display_name,
                    "metric_value": ent_m.metric_value,
                    "context": ent_m.context,
                    "confidence": ent_m.confidence,
                    "entry_title": entry_m.title,
                    "entry_url": entry_m.url,
                    "category": entry_m.category,
                    "published_at": entry_m.published_at.isoformat()
                    if entry_m.published_at
                    else None,
                }
            )
        return timeline

    async def get_top_entities(
        self,
        entity_type: EntityType | str | None = None,
        days: int = 14,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Retrieve top referenced entities grouped by name within the freshness window."""
        safe_days = min(max(1, days), 14)
        since_date = datetime.now(UTC) - timedelta(days=safe_days)

        stmt = (
            select(
                EntryEntityModel.name,
                EntryEntityModel.display_name,
                EntryEntityModel.entity_type,
                func.count(EntryEntityModel.id).label("mention_count"),
                func.max(EntryEntityModel.created_at).label("latest_mention_at"),
            )
            .join(EntryModel, EntryEntityModel.entry_id == EntryModel.id)
            .where(EntryModel.published_at >= since_date)
            .group_by(
                EntryEntityModel.name,
                EntryEntityModel.display_name,
                EntryEntityModel.entity_type,
            )
            .order_by(desc("mention_count"))
            .limit(min(limit, 50))
        )

        if entity_type:
            type_val = (
                entity_type.value if hasattr(entity_type, "value") else str(entity_type)
            )
            stmt = stmt.where(EntryEntityModel.entity_type == type_val)

        res = await self._session.execute(stmt)
        top_list: list[dict[str, Any]] = []
        for row in res.all():
            top_list.append(
                {
                    "name": row[0],
                    "display_name": row[1],
                    "entity_type": row[2],
                    "mention_count": int(row[3]),
                    "latest_mention_at": row[4].isoformat() if row[4] else None,
                }
            )
        return top_list


class SQLAlchemyCouncilReviewRepository(CouncilReviewRepository):
    """SQLAlchemy implementation of CouncilReviewRepository."""

    def __init__(self, session: AsyncSession):
        self._session = session

    def _model_to_entity(self, model: CouncilReviewModel) -> CouncilReview:
        return CouncilReview(
            id=_str_to_uuid(model.id),
            entry_id=_str_to_uuid(model.entry_id),
            consensus_verdict=model.consensus_verdict,
            consensus_score=model.consensus_score,
            consensus_summary=model.consensus_summary,
            persona_evaluations=model.persona_evaluations or {},
            verified_claims=model.verified_claims or [],
            receipt_keys=model.receipt_keys or [],
            status=model.status,
            total_tokens=model.total_tokens,
            total_latency_ms=model.total_latency_ms,
            estimated_cost_usd=model.estimated_cost_usd,
            created_at=model.created_at,
            updated_at=model.updated_at,
        )

    async def save(self, review: CouncilReview) -> CouncilReview:
        stmt = select(CouncilReviewModel).where(
            CouncilReviewModel.id == _uuid_to_str(review.id)
        )
        res = await self._session.execute(stmt)
        existing = res.scalar_one_or_none()

        if existing:
            existing.status = review.status
            existing.consensus_verdict = review.consensus_verdict
            existing.consensus_score = review.consensus_score
            existing.consensus_summary = review.consensus_summary
            existing.persona_evaluations = review.persona_evaluations
            existing.verified_claims = review.verified_claims
            existing.receipt_keys = review.receipt_keys
            existing.total_tokens = review.total_tokens
            existing.total_latency_ms = review.total_latency_ms
            existing.estimated_cost_usd = review.estimated_cost_usd
            existing.updated_at = datetime.now(UTC)
            await self._session.flush()
            return self._model_to_entity(existing)
        else:
            model = CouncilReviewModel(
                id=_uuid_to_str(review.id),
                entry_id=_uuid_to_str(review.entry_id),
                status=review.status,
                consensus_verdict=review.consensus_verdict,
                consensus_score=review.consensus_score,
                consensus_summary=review.consensus_summary,
                persona_evaluations=review.persona_evaluations,
                verified_claims=review.verified_claims,
                receipt_keys=review.receipt_keys,
                total_tokens=review.total_tokens,
                total_latency_ms=review.total_latency_ms,
                estimated_cost_usd=review.estimated_cost_usd,
                created_at=review.created_at or datetime.now(UTC),
                updated_at=review.updated_at or datetime.now(UTC),
            )
            self._session.add(model)
            await self._session.flush()
            return self._model_to_entity(model)

    async def get_by_id(self, review_id: UUID | str) -> CouncilReview | None:
        rid_str = (
            _uuid_to_str(review_id) if isinstance(review_id, UUID) else str(review_id)
        )
        stmt = select(CouncilReviewModel).where(CouncilReviewModel.id == rid_str)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def get_by_entry(self, entry_id: UUID | str) -> CouncilReview | None:
        eid_str = (
            _uuid_to_str(entry_id) if isinstance(entry_id, UUID) else str(entry_id)
        )
        stmt = (
            select(CouncilReviewModel)
            .where(CouncilReviewModel.entry_id == eid_str)
            .order_by(desc(CouncilReviewModel.created_at))
            .limit(1)
        )
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        return self._model_to_entity(model) if model else None

    async def list_reviews(
        self,
        status: str | None = None,
        verdict: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[CouncilReview]:
        stmt = (
            select(CouncilReviewModel)
            .order_by(desc(CouncilReviewModel.created_at))
            .offset(offset)
            .limit(min(limit, 100))
        )
        if status:
            stmt = stmt.where(CouncilReviewModel.status == status)
        if verdict:
            stmt = stmt.where(CouncilReviewModel.consensus_verdict == verdict)

        res = await self._session.execute(stmt)
        return [self._model_to_entity(m) for m in res.scalars()]

    async def update_status(
        self, review_id: UUID | str, status: str
    ) -> CouncilReview | None:
        rid_str = (
            _uuid_to_str(review_id) if isinstance(review_id, UUID) else str(review_id)
        )
        stmt = select(CouncilReviewModel).where(CouncilReviewModel.id == rid_str)
        res = await self._session.execute(stmt)
        model = res.scalar_one_or_none()
        if not model:
            return None
        model.status = status
        model.updated_at = datetime.now(UTC)
        await self._session.flush()
        return self._model_to_entity(model)
