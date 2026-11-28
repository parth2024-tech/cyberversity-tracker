"""
Reels API router — high-velocity, card-ready intelligence deck for silent, one-thumb mobile & desktop triage.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ai_security_monitor.application.services.vault_feedback_service import (
    vault_feedback_service,
)
from ai_security_monitor.core.auth import require_admin_auth
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.infrastructure.cache import response_cache
from ai_security_monitor.infrastructure.database.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from ai_security_monitor.presentation.api.limiter import limiter
from ai_security_monitor.presentation.api.routers.entries import (
    query_serialized_entries,
)

logger = get_logger(__name__)

reels_router = APIRouter(prefix="/reels")


class ReelCard(BaseModel):
    id: str
    title: str
    source_name: str
    time_ago: str
    published_at: str | None = None
    url: str
    category: str
    accent_class: str
    bullets: list[str]
    entities: list[str]
    is_saved: bool = False
    verification_badge: str
    lang_tag: str | None = None
    stars: int | None = None
    heat_score: float = 0.0
    heat_badge: str | None = None
    tech_focus: str | None = None


class ReelsFeedResponse(BaseModel):
    items: list[ReelCard]
    next_cursor: int | None = None
    has_more: bool = False
    mode: str = "top"
    total: int = 0


def _compute_time_ago(dt_iso: str | None) -> str:
    """Format an ISO datetime string into human relative time."""
    if not dt_iso:
        return "Recent"
    try:
        dt = datetime.fromisoformat(dt_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        diff = datetime.now(UTC) - dt
        seconds = max(0, int(diff.total_seconds()))
        if seconds < 60:
            return "Just now"
        if seconds < 3600:
            return f"{seconds // 60}m ago"
        if seconds < 86400:
            return f"{seconds // 3600}h ago"
        days = seconds // 86400
        return f"{days}d ago"
    except Exception:
        return "Recent"


def _extract_bullets(entry: dict[str, Any]) -> list[str]:
    """Extract 2-3 crisp, high-signal takeaway bullets."""
    bullets: list[str] = []
    analysis = entry.get("analysis")

    if analysis and isinstance(analysis, dict):
        cap = analysis.get("capability_summary")
        act = analysis.get("actionable_insight")
        focus = analysis.get("tech_focus")
        eco = analysis.get("affected_ecosystem") or []

        if cap and len(cap) > 15:
            bullets.append(cap.strip())
        if act and len(act) > 15:
            bullets.append(act.strip())
        if len(bullets) < 2 and focus and len(focus) > 10:
            bullets.append(focus.strip())
        if len(bullets) < 3 and eco:
            bullets.append(f"Target Stack: {', '.join(eco[:4])}")

    # Fallback to summary sentence extraction if analysis was missing or heuristic boilerplate
    if len(bullets) < 2:
        raw_summary = entry.get("summary") or ""
        # Strip markdown links and tags
        clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_summary)
        clean = re.sub(r"<[^>]+>", "", clean)
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", clean)
            if 20 <= len(s.strip()) <= 180
            and not re.search(r"read more|click here|cookie|subscribe", s, re.I)
        ]
        for s in sentences:
            if s not in bullets and not any(s in b for b in bullets):
                bullets.append(s)
                if len(bullets) >= 3:
                    break

    if not bullets:
        bullets = [
            entry.get("title", "AI Ecosystem Release"),
            "Grounded intelligence verified by autonomous radar.",
        ]

    # Ensure max 3 concise bullets
    return bullets[:3]


def _format_reel_card(entry: dict[str, Any]) -> ReelCard:
    """Format serialized entry into card-ready Reel representation."""
    cat = entry.get("category", "ai_tech")
    meta = entry.get("metadata") or {}
    stars = meta.get("stars")

    # Category accent classes mapping to theme.css variables
    accent_map = {
        "github_trending": "accent-cyan",
        "ai_models": "accent-violet",
        "cyber_tools": "accent-amber",
        "ai_research": "accent-green",
        "ai_tech": "accent-cyan",
    }
    accent_class = accent_map.get(cat, "accent-violet")

    # Verification badges
    if cat == "github_trending":
        badge = f"★ {stars:,} Stars" if stars else "Trending Repo"
    elif cat == "ai_models":
        badge = "Frontier Weights"
    elif cat == "ai_research":
        badge = "Research Breakthrough"
    elif cat == "cyber_tools":
        badge = "Developer Tool"
    elif entry.get("region") == "china":
        badge = "China Radar"
    else:
        badge = "Verified Intel"

    # Entities extraction
    tags = entry.get("tags") or []
    analysis = entry.get("analysis") or {}
    ecosystem = analysis.get("affected_ecosystem") or []
    raw_entities = tags[:3] or ecosystem[:3]
    if not raw_entities:
        raw_entities = [entry.get("source_name", "AI Radar")]

    # Language translation tag
    lang_tag = None
    if meta.get("is_translated"):
        flag = meta.get("detected_language_flag", "🌐")
        lang = meta.get("detected_language", "ZH").upper()
        lang_tag = f"{flag} {lang} → EN"

    time_ago = _compute_time_ago(entry.get("published_at") or entry.get("fetched_at"))

    return ReelCard(
        id=str(entry["id"]),
        title=entry.get("title") or "Intelligence Dispatch",
        source_name=entry.get("source_name") or "Global AI Wire",
        time_ago=time_ago,
        published_at=entry.get("published_at"),
        url=entry.get("url") or "#",
        category=cat,
        accent_class=accent_class,
        bullets=_extract_bullets(entry),
        entities=raw_entities[:3],
        is_saved=bool(entry.get("is_important", False)),
        verification_badge=badge,
        lang_tag=lang_tag,
        stars=stars,
        heat_score=float(entry.get("heat_score", 0.0)),
        heat_badge=entry.get("heat_badge"),
        tech_focus=analysis.get("tech_focus") if analysis else None,
    )


@reels_router.get("", response_model=ReelsFeedResponse)
@limiter.limit("60/minute")
async def get_reels_feed(
    request: Request,
    mode: str = Query("top", pattern="^(top|watchlist|china|all)$"),
    cursor: int = Query(0, ge=0),
    limit: int = Query(15, ge=1, le=50),
) -> ReelsFeedResponse:
    """Fetch cursor-paginated cards for the fast-swipe Reels deck."""
    # Enforce strict 14-day freshness window (336 hours)
    freshness_hours = 336

    # Map mode to query_serialized_entries parameters
    category = "all"
    sort_by = "top"
    watchlist_only = False
    region = None

    if mode == "watchlist":
        watchlist_only = True
    elif mode == "china":
        category = "china"
        region = "china"
    elif mode == "all":
        sort_by = "recent"
    else:  # "top"
        sort_by = "top"

    entries, total = await query_serialized_entries(
        category=category,
        sort_by=sort_by,
        watchlist_only=watchlist_only,
        region=region,
        hours=freshness_hours,
        limit=limit,
        offset=cursor,
    )

    cards = [_format_reel_card(e) for e in entries]
    next_cursor = cursor + len(cards)
    has_more = next_cursor < total and len(cards) == limit

    return ReelsFeedResponse(
        items=cards,
        next_cursor=next_cursor if has_more else None,
        has_more=has_more,
        mode=mode,
        total=total,
    )


@reels_router.post("/{entry_id}/dismiss")
@limiter.limit("60/minute")
async def dismiss_reel_card(
    request: Request,
    entry_id: str,
    _auth: bool = Depends(require_admin_auth),
) -> dict[str, Any]:
    """Persistently dismiss an entry via soft-purge and update Rocchio negative vector centroid."""
    try:
        uid = UUID(entry_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid entry UUID")

    async with SqlAlchemyUnitOfWork() as uow:
        # Soft-delete the entry (sets is_purged=True, purged_at=now)
        deleted = await uow.entries.delete(uid, hard_delete=False)
        if not deleted:
            raise HTTPException(status_code=404, detail="Entry not found")
        await uow.commit()

    # Invalidate cached feed responses
    response_cache.invalidate_prefix("entries_")
    response_cache.invalidate("total_unfiltered_count")

    # Incrementally update personalization profile with negative feedback signal
    try:
        await vault_feedback_service.refresh_profile(force=True)
    except Exception as exc:
        logger.warning(f"Vault feedback profile refresh deferred: {exc}")

    return {
        "status": "ok",
        "entry_id": str(uid),
        "dismissed": True,
        "persisted": True,
    }
