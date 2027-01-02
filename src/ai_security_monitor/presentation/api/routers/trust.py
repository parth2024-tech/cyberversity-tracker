"""
Operator Trust & Shadow-Mode Anti-Spam Telemetry API Router.

Strictly admin-authenticated and rate-limited. Phase 3 runs in shadow mode:
these endpoints inspect telemetry and record operator calibration labels
without dropping entries or auto-quarantining sources.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ai_security_monitor.application.services.ingestion_trust_service import (
    VALID_OPERATOR_LABELS,
)
from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.auth import require_admin_auth
from ai_security_monitor.infrastructure.database.models import (
    EntryModel,
    IngestionTrustAuditModel,
    SourceModel,
)
from ai_security_monitor.infrastructure.database.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from ai_security_monitor.presentation.api.limiter import limiter

trust_router = APIRouter(prefix="/trust")


class OperatorLabelRequest(BaseModel):
    operator_label: str = Field(
        ...,
        description="Calibration label: 'legit' | 'true_spam' | 'false_claim' | 'false_positive'",
    )


@trust_router.get("/shadow-audit")
@limiter.limit("60/minute")
async def list_shadow_audit(
    request: Request,
    shadow_action: str | None = Query(
        default=None, pattern="^(pass|would_review|would_drop)$"
    ),
    source_id: str | None = Query(default=None),
    unlabeled_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _admin: bool = Depends(require_admin_auth),
) -> dict[str, Any]:
    """List filterable shadow-mode trust audit rows plus calibration summary stats."""
    async with SqlAlchemyUnitOfWork() as uow:
        stmt = (
            select(
                IngestionTrustAuditModel,
                EntryModel.title,
                EntryModel.url,
                SourceModel.name,
                SourceModel.trust_tier,
            )
            .outerjoin(EntryModel, EntryModel.id == IngestionTrustAuditModel.entry_id)
            .outerjoin(SourceModel, SourceModel.id == IngestionTrustAuditModel.source_id)
        )
        count_stmt = select(func.count(IngestionTrustAuditModel.id))

        if shadow_action is not None:
            stmt = stmt.where(IngestionTrustAuditModel.shadow_action == shadow_action)
            count_stmt = count_stmt.where(
                IngestionTrustAuditModel.shadow_action == shadow_action
            )
        if source_id is not None:
            try:
                src_uuid_str = str(UUID(source_id))
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid source_id UUID"
                ) from exc
            stmt = stmt.where(IngestionTrustAuditModel.source_id == src_uuid_str)
            count_stmt = count_stmt.where(
                IngestionTrustAuditModel.source_id == src_uuid_str
            )
        if unlabeled_only:
            stmt = stmt.where(IngestionTrustAuditModel.operator_label.is_(None))
            count_stmt = count_stmt.where(
                IngestionTrustAuditModel.operator_label.is_(None)
            )

        total = int((await uow.session.execute(count_stmt)).scalar() or 0)
        rows = (
            await uow.session.execute(
                stmt.order_by(IngestionTrustAuditModel.evaluated_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()

        # Calibration summary stats across all audit rows
        action_rows = (
            await uow.session.execute(
                select(
                    IngestionTrustAuditModel.shadow_action,
                    func.count(IngestionTrustAuditModel.id),
                ).group_by(IngestionTrustAuditModel.shadow_action)
            )
        ).all()
        corrob_rows = (
            await uow.session.execute(
                select(
                    IngestionTrustAuditModel.corroboration_status,
                    func.count(IngestionTrustAuditModel.id),
                ).group_by(IngestionTrustAuditModel.corroboration_status)
            )
        ).all()
        label_rows = (
            await uow.session.execute(
                select(
                    IngestionTrustAuditModel.operator_label,
                    func.count(IngestionTrustAuditModel.id),
                ).group_by(IngestionTrustAuditModel.operator_label)
            )
        ).all()
        source_rows = (
            await uow.session.execute(
                select(
                    IngestionTrustAuditModel.source_id,
                    SourceModel.name,
                    SourceModel.trust_tier,
                    IngestionTrustAuditModel.shadow_action,
                    func.count(IngestionTrustAuditModel.id),
                )
                .outerjoin(
                    SourceModel, SourceModel.id == IngestionTrustAuditModel.source_id
                )
                .group_by(
                    IngestionTrustAuditModel.source_id,
                    SourceModel.name,
                    SourceModel.trust_tier,
                    IngestionTrustAuditModel.shadow_action,
                )
            )
        ).all()

    by_action: dict[str, int] = {str(a): int(c) for a, c in action_rows}
    by_corroboration: dict[str, int] = {str(k): int(c) for k, c in corrob_rows}
    by_label: dict[str, int] = {}
    unlabeled_count = 0
    labeled_count = 0
    for lbl, cnt in label_rows:
        n = int(cnt)
        if lbl is None:
            unlabeled_count += n
        else:
            labeled_count += n
            by_label[str(lbl)] = n

    by_source: dict[str, dict[str, int]] = {}
    source_meta: dict[str, dict[str, Any]] = {}
    for sid, sname, stier, action, cnt in source_rows:
        sid_str = str(sid)
        n = int(cnt)
        bucket = by_source.setdefault(sid_str, {})
        bucket[str(action)] = n
        meta = source_meta.setdefault(
            sid_str,
            {
                "source_id": sid_str,
                "source_name": str(sname) if sname else sid_str,
                "trust_tier": int(stier) if stier in (1, 2, 3) else 2,
                "pass": 0,
                "would_review": 0,
                "would_drop": 0,
                "total": 0,
            },
        )
        if str(action) in ("pass", "would_review", "would_drop"):
            meta[str(action)] += n
        meta["total"] += n

    top_flagged_sources = sorted(
        (
            {
                **m,
                "flagged_count": m["would_review"] + m["would_drop"],
            }
            for m in source_meta.values()
            if (m["would_review"] + m["would_drop"]) > 0
        ),
        key=lambda m: (m["would_drop"], m["would_review"], m["total"]),
        reverse=True,
    )[:8]

    return {
        "enforcement_enabled": bool(
            getattr(settings.trust, "trust_enforcement_enabled", False)
        ),
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": r.id,
                "entry_id": r.entry_id,
                "entry_title": entry_title,
                "entry_url": entry_url,
                "source_id": r.source_id,
                "source_name": source_name,
                "source_trust_tier": (
                    int(source_tier) if source_tier in (1, 2, 3) else 2
                ),
                "url_hash": r.url_hash,
                "shadow_spam_score": r.shadow_spam_score,
                "feature_vector_json": r.feature_vector_json,
                "corroboration_status": r.corroboration_status,
                "independent_publisher_count": r.independent_publisher_count,
                "shadow_action": r.shadow_action,
                "operator_label": r.operator_label,
                "evaluated_at": r.evaluated_at.isoformat() if r.evaluated_at else None,
                "reevaluated_at": (
                    r.reevaluated_at.isoformat() if r.reevaluated_at else None
                ),
            }
            for r, entry_title, entry_url, source_name, source_tier in rows
        ],
        "summary": {
            "total_evaluated": sum(by_action.values()),
            "labeled_count": labeled_count,
            "unlabeled_count": unlabeled_count,
            "by_action": by_action,
            "by_corroboration": by_corroboration,
            "by_label": by_label,
            "by_source": by_source,
            "top_flagged_sources": top_flagged_sources,
        },
    }


@trust_router.post("/shadow-audit/{entry_id}/label")
@limiter.limit("60/minute")
async def label_shadow_audit(
    request: Request,
    entry_id: str,
    payload: OperatorLabelRequest,
    _admin: bool = Depends(require_admin_auth),
) -> dict[str, Any]:
    """Record operator calibration label for a shadow-mode audit entry."""
    label = payload.operator_label.strip().lower()
    if label not in VALID_OPERATOR_LABELS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid operator_label '{payload.operator_label}'. Allowed: {sorted(VALID_OPERATOR_LABELS)}",
        )

    try:
        entry_uuid_str = str(UUID(entry_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid entry_id UUID") from exc

    async with SqlAlchemyUnitOfWork(write=True) as uow:
        row = (
            await uow.session.execute(
                select(IngestionTrustAuditModel).where(
                    IngestionTrustAuditModel.entry_id == entry_uuid_str
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=404, detail="Shadow audit record not found for entry_id"
            )

        row.operator_label = label
        row.reevaluated_at = datetime.now(UTC)
        await uow.commit()

    return {
        "status": "success",
        "entry_id": entry_uuid_str,
        "operator_label": label,
        "reevaluated_at": row.reevaluated_at.isoformat() if row.reevaluated_at else None,
    }
