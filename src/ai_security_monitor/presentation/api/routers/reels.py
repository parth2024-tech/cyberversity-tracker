"""
Reels API router — high-velocity, card-ready intelligence deck for silent, one-thumb mobile & desktop triage.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select

from ai_security_monitor.application.services.vault_feedback_service import (
    vault_feedback_service,
)
from ai_security_monitor.core.auth import require_admin_auth
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.infrastructure.cache import response_cache
from ai_security_monitor.infrastructure.database.models import (
    IngestionTrustAuditModel,
)
from ai_security_monitor.infrastructure.database.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from ai_security_monitor.presentation.api.limiter import limiter
from ai_security_monitor.presentation.api.routers.entries import (
    query_serialized_entries,
)

logger = get_logger(__name__)

reels_router = APIRouter(prefix="/reels")

# Canned heuristic fallback strings from BlastRadiusAnalyzer that add zero signal on cards
_GENERIC_BOILERPLATE_SUBSTRINGS = (
    "universal integration across standard python",
    "deployable via standard container runtimes, hugging face, or local inference engines",
    "target stack: general ai stack",
    "compatible with standard runtimes",
    "review official repository and model documentation",
    "review official repository and documentation",
    "ecosystem milestone in global machine learning",
    "grounded intelligence verified by autonomous radar",
)

# High-signal AI/dev keywords required when vetting broad news wires (e.g. Nikkei, HN general)
_AI_SIGNAL_RE = re.compile(
    r"\b(ai|llm|llms|gpt|claude|gemini|deepseek|qwen|llama|mistral|model|models|"
    r"neural|transformer|diffusion|inference|vllm|ollama|sglang|gguf|mlx|cuda|"
    r"gpu|npu|chip|semiconductor|nvidia|amd|tsmc|robotics|agent|agents|agentic|"
    r"mcp|rag|vector|embedding|benchmark|open[- ]weights|open[- ]source|github|"
    r"huggingface|modelscope|pytorch|jax|triton|compiler|runtime|python|rust)\b",
    re.I,
)

# Off-topic noise patterns (job boards, general politics/macro/luxury unrelated to AI dev)
_NOISE_TITLE_RE = re.compile(
    r"(\[remote work\]|monthly salary|hiring:|looking to hire|state election|"
    r"gdp growth|sticky inflation|nuclear risks|watch brands|trade pact|city races)",
    re.I,
)

# Minimum velocity / heat threshold for including ai_research papers in mode=top
_HIGH_SIGNAL_RESEARCH_VELOCITY = 85
_HIGH_SIGNAL_RESEARCH_HEAT = 1.2

# Interleave category rotation modeled after balanced_digest.py
_TOP_CATEGORY_ORDER = (
    "ai_tech",
    "cyber_tools",
    "ai_models",
    "ai_research",
    "github_trending",
)


class ReelCard(BaseModel):
    id: str
    title: str
    summary: str = ""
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
    trust_status: str | None = None
    corroboration_status: str | None = None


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


def _is_generic_boilerplate(text: str) -> bool:
    """Reject canned heuristic analyzer fallback strings."""
    lower = text.strip().lower()
    return any(b in lower for b in _GENERIC_BOILERPLATE_SUBSTRINGS)


_NOISY_META_LINE_RE = re.compile(
    r"^\s*(?:Source:|Author:|Twitter/X\s*\|)", re.I
)
_LEADING_META_PREFIX_RE = re.compile(
    r"^(?:(?:Source|Author)\s*:[^\n.|•]{1,80}(?:[.|•]\s*|\s+-\s+)|\s*Twitter/X\s*\|\s*)+",
    re.I,
)


def _clean_summary_text(raw_summary: str) -> str:
    """Strip markdown links, HTML tags, noisy scraper metadata lines, and collapse whitespace."""
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_summary)
    clean = re.sub(r"<[^>]+>", " ", clean)
    lines = [
        line.strip()
        for line in re.split(r"[\r\n]+", clean)
        if line.strip() and not _NOISY_META_LINE_RE.match(line)
    ]
    joined = " ".join(lines)
    joined = _LEADING_META_PREFIX_RE.sub("", joined)
    return re.sub(r"\s+", " ", joined).strip()


def _is_headline_duplicate(bullet: str, title: str) -> bool:
    """Return True if a bullet largely duplicates the card headline."""
    if not title:
        return False
    norm_b = re.sub(r"[^a-z0-9\s]", "", bullet.lower()).strip()
    norm_t = re.sub(r"[^a-z0-9\s]", "", title.lower()).strip()
    if not norm_b or not norm_t:
        return False
    if norm_b == norm_t or norm_b in norm_t or norm_t in norm_b:
        return True
    b_tokens = set(norm_b.split())
    t_tokens = set(norm_t.split())
    if not b_tokens:
        return False
    return (len(b_tokens & t_tokens) / len(b_tokens)) >= 0.75


def _extract_bullets(entry: dict[str, Any]) -> list[str]:
    """Extract 2-3 factual, high-signal takeaway bullets without heuristic boilerplate."""
    bullets: list[str] = []
    title = str(entry.get("title") or "")
    raw_summary = _clean_summary_text(entry.get("summary") or "")

    if raw_summary:
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", raw_summary)
            if 22 <= len(s.strip()) <= 200
            and not _NOISY_META_LINE_RE.match(s.strip())
            and not re.search(r"read more|click here|cookie|subscribe", s, re.I)
            and not _is_generic_boilerplate(s)
            and not _is_headline_duplicate(s, title)
        ]
        for s in sentences:
            if s not in bullets and not any(s in b for b in bullets):
                bullets.append(s)
                if len(bullets) >= 3:
                    break

    analysis = entry.get("analysis")
    if len(bullets) < 3 and analysis and isinstance(analysis, dict):
        for key in ("capability_summary", "actionable_insight", "tech_focus"):
            val = analysis.get(key)
            if (
                isinstance(val, str)
                and len(val.strip()) > 15
                and not _NOISY_META_LINE_RE.match(val.strip())
                and not _is_generic_boilerplate(val)
                and not _is_headline_duplicate(val.strip(), title)
            ):
                cleaned = val.strip()
                if cleaned not in bullets and not any(cleaned in b for b in bullets):
                    bullets.append(cleaned)
                    if len(bullets) >= 3:
                        break

        eco = [
            e
            for e in (analysis.get("affected_ecosystem") or [])
            if e and "general ai stack" not in str(e).lower()
        ]
        if len(bullets) < 3 and eco:
            stack_line = f"Target Stack: {', '.join(str(x) for x in eco[:4])}"
            if stack_line not in bullets:
                bullets.append(stack_line)

    if not bullets:
        if raw_summary and len(raw_summary) > 15 and not _is_headline_duplicate(raw_summary, title):
            bullets.append(
                raw_summary[:180].rstrip() + ("..." if len(raw_summary) > 180 else "")
            )
        else:
            src = entry.get("source_name") or "Global AI Radar"
            bullets.append(f"Published via {src}.")

    return bullets[:3]


def _is_offtopic_noise(entry: dict[str, Any]) -> bool:
    """Reject job postings, elections/macro filler, and non-AI articles from general news feeds."""
    title = entry.get("title") or ""
    summary = entry.get("summary") or ""
    cat = entry.get("category") or ""

    if _NOISE_TITLE_RE.search(title):
        return True

    if cat == "ai_tech":
        combined = f"{title} {summary[:300]}"
        if not _AI_SIGNAL_RE.search(combined):
            return True

    return False


def _is_repo_release_entry(entry: dict[str, Any]) -> bool:
    """Return True for GitHub/HuggingFace/ModelScope/OSSInsight repos, weights, or releases."""
    cat = (entry.get("category") or "").lower()
    if cat == "github_trending":
        return True
    if cat == "ai_research":
        return False
    url = (entry.get("url") or "").lower()
    src = (entry.get("source_name") or "").lower()
    if any(h in url for h in ("github.com/", "modelscope.cn/", "ossinsight.io/")):
        return True
    if "huggingface.co/" in url and "/papers/" not in url:
        return True
    if any(
        k in src
        for k in (
            "github trending",
            "modelscope",
            "ossinsight",
            "hugging face trending",
        )
    ):
        return True
    return False


def _is_high_signal_research(entry: dict[str, Any]) -> bool:
    """Allow ai_research into top mode only when velocity/heat/importance clears strict bar."""
    if entry.get("is_important"):
        return True
    vel = int(entry.get("threat_velocity") or 0)
    heat = float(entry.get("heat_score") or 0.0)
    return vel >= _HIGH_SIGNAL_RESEARCH_VELOCITY or heat >= _HIGH_SIGNAL_RESEARCH_HEAT


def _entry_dedupe_key(entry: dict[str, Any]) -> str:
    """Canonical deduplication key combining URL path and normalized title prefix."""
    url = (entry.get("url") or "").strip()
    if url:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        path = parsed.path.rstrip("/").lower()
        if host and path:
            return f"{host}{path}"
    title = re.sub(r"[^a-z0-9]+", "", (entry.get("title") or "").lower())
    return title[:60]


def _format_reel_card(entry: dict[str, Any]) -> ReelCard:
    """Format serialized entry into card-ready Reel representation."""
    cat = entry.get("category", "ai_tech")
    meta = entry.get("metadata") or {}
    stars = meta.get("stars")

    accent_map = {
        "github_trending": "accent-cyan",
        "ai_models": "accent-violet",
        "cyber_tools": "accent-amber",
        "ai_research": "accent-green",
        "ai_tech": "accent-cyan",
    }
    accent_class = accent_map.get(cat, "accent-violet")

    if cat == "github_trending":
        badge = f"★ {stars:,} Stars" if stars else "Trending Repo"
    elif cat == "ai_models":
        badge = "Frontier Weights"
    elif cat == "ai_research":
        badge = "Research Paper"
    elif cat == "cyber_tools":
        badge = "Developer Tool"
    elif entry.get("region") == "china":
        badge = "China Radar"
    else:
        badge = "AI Ecosystem"

    tags = entry.get("tags") or []
    analysis = entry.get("analysis") or {}
    ecosystem = [
        e
        for e in (analysis.get("affected_ecosystem") or [])
        if "general ai stack" not in str(e).lower()
    ]
    raw_entities = tags[:3] or ecosystem[:3]
    if not raw_entities:
        raw_entities = [entry.get("source_name", "AI Radar")]

    lang_tag = None
    if meta.get("is_translated"):
        flag = meta.get("detected_language_flag", "🌐")
        lang = meta.get("detected_language", "ZH").upper()
        lang_tag = f"{flag} {lang} → EN"

    time_ago = _compute_time_ago(entry.get("published_at") or entry.get("fetched_at"))
    clean_summary = _clean_summary_text(entry.get("summary") or "")
    if len(clean_summary) > 220:
        clean_summary = clean_summary[:217].rstrip() + "..."

    return ReelCard(
        id=str(entry["id"]),
        title=entry.get("title") or "Intelligence Dispatch",
        summary=clean_summary,
        source_name=entry.get("source_name") or "Global AI Wire",
        time_ago=time_ago,
        published_at=entry.get("published_at"),
        url=entry.get("url") or "#",
        category=cat,
        accent_class=accent_class,
        bullets=_extract_bullets(entry),
        entities=[str(x) for x in raw_entities[:3]],
        is_saved=bool(entry.get("is_important", False)),
        verification_badge=badge,
        lang_tag=lang_tag,
        stars=stars,
        heat_score=float(entry.get("heat_score", 0.0)),
        heat_badge=entry.get("heat_badge"),
        tech_focus=analysis.get("tech_focus") if analysis else None,
        trust_status=meta.get("trust_status") or entry.get("trust_status"),
        corroboration_status=meta.get("corroboration_status")
        or entry.get("corroboration_status"),
    )


def _select_balanced_top_cards(
    entries: list[dict[str, Any]],
    limit: int,
    max_repo_items: int = 2,
    max_per_source: int = 2,
) -> list[ReelCard]:
    """Filter, cap repos, preserve news-first slot #1, and interleave categories."""
    seen_keys: set[str] = set()
    source_counts: Counter[str] = Counter()

    non_repo_queues: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    repo_queue: deque[dict[str, Any]] = deque()

    for e in entries:
        if _is_offtopic_noise(e):
            continue

        cat = str(e.get("category") or "ai_tech")
        if cat == "ai_research" and not _is_high_signal_research(e):
            continue

        dedupe_key = _entry_dedupe_key(e)
        if dedupe_key in seen_keys:
            continue

        src_name = str(e.get("source_name") or "Global AI Wire")
        if source_counts[src_name] >= max_per_source:
            continue

        seen_keys.add(dedupe_key)
        source_counts[src_name] += 1

        if _is_repo_release_entry(e):
            repo_queue.append(e)
        else:
            non_repo_queues[cat].append(e)

    selected: list[dict[str, Any]] = []
    repo_used = 0

    # Slot #1: strictly prefer a non-repo AI/news/tool entry when available
    for lead_cat in ("ai_tech", "ai_models", "cyber_tools", "ai_research"):
        if non_repo_queues.get(lead_cat):
            selected.append(non_repo_queues[lead_cat].popleft())
            break
    if not selected:
        for q in non_repo_queues.values():
            if q:
                selected.append(q.popleft())
                break

    # Interleave across categories while enforcing max_repo_items cap per page
    rotation = list(_TOP_CATEGORY_ORDER)
    while len(selected) < limit:
        added_in_round = False
        for cat in rotation:
            if len(selected) >= limit:
                break
            if non_repo_queues.get(cat):
                selected.append(non_repo_queues[cat].popleft())
                added_in_round = True
            elif (
                cat == "github_trending"
                and repo_queue
                and repo_used < max_repo_items
            ):
                selected.append(repo_queue.popleft())
                repo_used += 1
                added_in_round = True

        # Drain any non-repo buckets outside default rotation
        if not added_in_round:
            for cat, q in non_repo_queues.items():
                if len(selected) >= limit:
                    break
                if cat not in rotation and q:
                    selected.append(q.popleft())
                    added_in_round = True

        # Only pull additional repos within cap
        if not added_in_round and repo_queue and repo_used < max_repo_items:
            selected.append(repo_queue.popleft())
            repo_used += 1
            added_in_round = True

        if not added_in_round:
            break

    return [_format_reel_card(e) for e in selected[:limit]]


@reels_router.get("", response_model=ReelsFeedResponse)
@limiter.limit("60/minute")
async def get_reels_feed(
    request: Request,
    mode: str = Query("top", pattern="^(top|repos|research|watchlist|china|all)$"),
    cursor: int = Query(0, ge=0, le=500),
    limit: int = Query(15, ge=1, le=50),
) -> ReelsFeedResponse:
    """Fetch cursor-paginated, noise-filtered, category-balanced cards for the Reels deck."""
    freshness_hours = 336  # Strict 14-day freshness window

    category = "all"
    sort_by = "velocity"
    watchlist_only = False
    region = None

    if mode == "watchlist":
        watchlist_only = True
        sort_by = "recent"
    elif mode == "china":
        category = "china"
        region = "china"
        sort_by = "recent"
    elif mode == "research":
        category = "ai_research"
        sort_by = "top"
    elif mode == "repos":
        category = "all"
        sort_by = "velocity"
    elif mode == "all":
        sort_by = "recent"
    else:  # "top"
        sort_by = "velocity"

    if mode == "top":
        target_count = cursor + limit + 1
        fetch_limit = min(max(target_count * 3, 80), 400)
        entries, total = await query_serialized_entries(
            category=category,
            sort_by=sort_by,
            watchlist_only=watchlist_only,
            region=region,
            hours=freshness_hours,
            limit=fetch_limit,
            offset=0,
        )
        page_factor = max(1, (cursor + limit + limit - 1) // limit)
        base_repos = max(2, (limit * 2) // 15) if limit > 15 else 2
        all_cards = _select_balanced_top_cards(
            entries,
            limit=target_count,
            max_repo_items=base_repos * page_factor,
            max_per_source=2 * page_factor,
        )
        cards = all_cards[cursor : cursor + limit]
        has_more = len(all_cards) > cursor + len(cards)
        next_cursor = cursor + len(cards) if has_more else None
    else:
        # Over-fetch candidates to absorb noise/dedup filtering without starving pages
        fetch_limit = min(max(limit * 4, 40), 80) if mode in ("repos", "all") else min(limit * 2, 60)

        entries, total = await query_serialized_entries(
            category=category,
            sort_by=sort_by,
            watchlist_only=watchlist_only,
            region=region,
            hours=freshness_hours,
            limit=fetch_limit,
            offset=cursor,
        )

        cards = []
        seen_keys: set[str] = set()
        scanned_count = 0

        for idx, e in enumerate(entries):
            scanned_count = idx + 1
            if mode == "repos" and not _is_repo_release_entry(e):
                continue
            if mode in ("all", "china") and _is_offtopic_noise(e):
                continue

            dedupe_key = _entry_dedupe_key(e)
            if dedupe_key in seen_keys:
                continue

            seen_keys.add(dedupe_key)
            cards.append(_format_reel_card(e))
            if len(cards) >= limit:
                break

        next_cursor = cursor + scanned_count
        has_more = next_cursor < total and scanned_count > 0

    # Prevent clients from following next_cursor past the cursor upper bound (422)
    if next_cursor is not None and next_cursor > 500:
        has_more = False
        next_cursor = None

    # Enrich page cards from ingestion_trust_audit in ONE batched query (zero N+1)
    if cards:
        page_ids = [c.id for c in cards if c.id]
        try:
            async with SqlAlchemyUnitOfWork() as uow:
                audit_rows = (
                    await uow.session.execute(
                        select(
                            IngestionTrustAuditModel.entry_id,
                            IngestionTrustAuditModel.shadow_action,
                            IngestionTrustAuditModel.corroboration_status,
                        ).where(IngestionTrustAuditModel.entry_id.in_(page_ids))
                    )
                ).all()
            audit_map = {
                str(eid): (str(action), str(corrob))
                for eid, action, corrob in audit_rows
            }
            for c in cards:
                hit = audit_map.get(c.id)
                if hit is not None:
                    c.trust_status = hit[0]
                    c.corroboration_status = hit[1]
        except Exception as exc:
            logger.debug(f"Batched trust audit enrichment skipped: {exc}")

    return ReelsFeedResponse(
        items=cards,
        next_cursor=next_cursor if has_more else None,
        has_more=has_more,
        mode=mode,
        total=total,
    )


async def _refresh_vault_profile_bg() -> None:
    """Background task to retrain the Rocchio centroid after a dismissal."""
    try:
        await vault_feedback_service.refresh_profile(force=True)
    except Exception as exc:
        logger.warning(f"Vault feedback profile refresh deferred: {exc}")


@reels_router.post("/{entry_id}/dismiss")
@limiter.limit("60/minute")
async def dismiss_reel_card(
    request: Request,
    entry_id: str,
    background_tasks: BackgroundTasks,
    _auth: bool = Depends(require_admin_auth),
) -> dict[str, Any]:
    """Persistently dismiss an entry via soft-purge and schedule Rocchio retraining in background."""
    try:
        uid = UUID(entry_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid entry UUID")

    async with SqlAlchemyUnitOfWork(write=True) as uow:
        deleted = await uow.entries.delete(uid, hard_delete=False)
        if not deleted:
            raise HTTPException(status_code=404, detail="Entry not found")
        await uow.commit()

    response_cache.invalidate_prefix("entries_")
    response_cache.invalidate("total_unfiltered_count")

    background_tasks.add_task(_refresh_vault_profile_bg)

    return {
        "status": "ok",
        "entry_id": str(uid),
        "dismissed": True,
        "persisted": True,
    }
