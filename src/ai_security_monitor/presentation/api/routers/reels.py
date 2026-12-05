"""
Reels API router — high-velocity, card-ready intelligence deck for silent, one-thumb mobile & desktop triage.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from ai_security_monitor.application.services.vault_feedback_service import (
    vault_feedback_service,
)
from ai_security_monitor.core.auth import require_admin_auth
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.infrastructure.cache import response_cache
from ai_security_monitor.infrastructure.database.models import (
    ClaimModel,
    CouncilReviewModel,
    DocumentModel,
    EventDocumentModel,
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


class ReelsFeedResponse(BaseModel):
    items: list[ReelCard]
    next_cursor: int | None = None
    has_more: bool = False
    mode: str = "top"
    total: int = 0


HeatmapSector = Literal[
    "SECURITY & THREATS",
    "MODELS & RESEARCH",
    "REPOS & TOOLS",
    "CHINA & POLICY",
]
HeatmapVerdictState = Literal["threat", "signal", "mixed", "hype"]
HeatmapVerdictSource = Literal["council", "epistemic", "heuristic"]


class CouncilVoice(BaseModel):
    persona: str
    take: str


class HeatmapTile(BaseModel):
    id: str
    ticker: str
    title: str
    summary: str = ""
    source_name: str
    time_ago: str
    published_at: str | None = None
    url: str
    category: str
    sector: HeatmapSector
    verdict_state: HeatmapVerdictState
    verdict_source: HeatmapVerdictSource
    area_weight: float
    velocity: int = 0
    blast_radius: float = 0.0
    cluster_count: int = 1
    bullets: list[str]
    entities: list[str]
    council_voices: list[CouncilVoice]
    is_saved: bool = False
    verification_badge: str
    lang_tag: str | None = None
    stars: int | None = None


class HeatmapResponse(BaseModel):
    items: list[HeatmapTile]
    requested_window_hours: int
    effective_window_hours: int
    group_by: str
    total_candidates: int
    sector_counts: dict[str, int]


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


def _clean_summary_text(raw_summary: str) -> str:
    """Strip markdown links, HTML tags, and collapse whitespace."""
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_summary)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _extract_bullets(entry: dict[str, Any]) -> list[str]:
    """Extract 2-3 factual, high-signal takeaway bullets without heuristic boilerplate."""
    bullets: list[str] = []
    raw_summary = _clean_summary_text(entry.get("summary") or "")

    if raw_summary:
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", raw_summary)
            if 22 <= len(s.strip()) <= 200
            and not re.search(r"read more|click here|cookie|subscribe", s, re.I)
            and not _is_generic_boilerplate(s)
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
                and not _is_generic_boilerplate(val)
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
        if raw_summary and len(raw_summary) > 15:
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
    cursor: int = Query(0, ge=0),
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

    # Over-fetch candidates to absorb noise/dedup/repo-cap filtering without starving pages
    fetch_limit = min(max(limit * 4, 40), 80) if mode in ("top", "repos", "all") else min(limit * 2, 60)

    entries, total = await query_serialized_entries(
        category=category,
        sort_by=sort_by,
        watchlist_only=watchlist_only,
        region=region,
        hours=freshness_hours,
        limit=fetch_limit,
        offset=cursor,
    )

    if mode == "top":
        max_repos = max(2, (limit * 2) // 15) if limit > 15 else 2
        cards = _select_balanced_top_cards(
            entries, limit=limit, max_repo_items=max_repos, max_per_source=2
        )
        scanned_count = len(entries)
    else:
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

    return ReelsFeedResponse(
        items=cards,
        next_cursor=next_cursor if has_more else None,
        has_more=has_more,
        mode=mode,
        total=total,
    )


_CVE_RE = re.compile(r"\b(CVE-\d{4}-\d{4,7})\b", re.I)
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "for",
        "with",
        "in",
        "on",
        "of",
        "to",
        "from",
        "by",
        "via",
        "as",
        "is",
        "are",
        "new",
        "introducing",
        "announcing",
        "release",
        "released",
    }
)
_POLICY_RE = re.compile(
    r"\b(policy|regulation|regulatory|governance|eu ai act|executive order|compliance|lawmakers|senate|ministry)\b",
    re.I,
)


def _synthesize_ticker(entry: dict[str, Any], entities: list[str]) -> str:
    """Synthesize a crisp <= 22-char ticker from CVE, repo name, or entity + headline."""
    title = str(entry.get("title") or "").strip()
    summary = str(entry.get("summary") or "")
    url = str(entry.get("url") or "").strip()

    cve_match = _CVE_RE.search(f"{title} {summary[:300]}")
    if cve_match:
        return cve_match.group(1).upper()[:22]

    if url:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if host in ("github.com", "huggingface.co", "modelscope.cn") and len(parts) >= 2:
            repo = parts[1] if parts[0] not in ("models", "datasets", "spaces") else (parts[2] if len(parts) >= 3 else parts[1])
            repo_clean = re.sub(r"[^A-Za-z0-9._-]+", "", repo)
            if repo_clean:
                return repo_clean[:22]

    salient_words = [
        w
        for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", title)
        if w.lower() not in _STOPWORDS and len(w) > 1
    ]

    if entities:
        top_ent = re.sub(r"\s+", " ", str(entities[0]).strip())
        if len(top_ent) >= 3:
            if len(top_ent) <= 14 and salient_words:
                for w in salient_words:
                    if w.lower() not in top_ent.lower():
                        candidate = f"{top_ent} {w}"
                        if len(candidate) <= 22:
                            return candidate
                        break
            return top_ent[:22].rstrip()

    if salient_words:
        out: list[str] = []
        total_len = 0
        for w in salient_words:
            add_len = len(w) + (1 if out else 0)
            if total_len + add_len > 22:
                break
            out.append(w)
            total_len += add_len
        if out:
            return " ".join(out)

    return (title[:22] or "AI-SIGNAL").strip()


def _assign_heatmap_sector(entry: dict[str, Any]) -> HeatmapSector:
    """Map an entry into one of 4 Finviz-style macro sectors."""
    cat = str(entry.get("category") or "ai_tech").lower()
    analysis = entry.get("analysis") or {}
    title = str(entry.get("title") or "")
    region = str(entry.get("region") or "").lower()
    country = str(entry.get("country") or "").upper()

    if (
        cat in ("vulnerabilities", "cybersecurity", "exploits_tricks")
        or bool(analysis.get("is_pre_cve_warning"))
        or bool(_CVE_RE.search(title))
    ):
        return "SECURITY & THREATS"

    if region == "china" or country in ("CN", "TW", "HK") or _POLICY_RE.search(title):
        return "CHINA & POLICY"

    if _is_repo_release_entry(entry) or cat in ("github_trending", "cyber_tools"):
        return "REPOS & TOOLS"

    return "MODELS & RESEARCH"


def _classify_heatmap_verdict(
    entry: dict[str, Any],
    council_review: dict[str, Any] | None,
    claim_count: int,
) -> tuple[HeatmapVerdictState, HeatmapVerdictSource]:
    """Classify entry into (verdict_state, verdict_source) cascading council -> epistemic -> heuristic."""
    cat = str(entry.get("category") or "ai_tech").lower()
    analysis = entry.get("analysis") or {}
    meta = entry.get("metadata") or {}
    velocity = int(entry.get("threat_velocity") or analysis.get("threat_velocity") or 0)
    blast = float(analysis.get("blast_radius_score") or 0.0)
    is_security = cat in ("vulnerabilities", "cybersecurity", "exploits_tricks") or bool(
        analysis.get("is_pre_cve_warning")
    )

    # 1. Council review cascade
    if council_review is not None:
        verdict_str = str(council_review.get("consensus_verdict") or "").lower()
        score = float(council_review.get("consensus_score") or 0.0)
        if is_security or "threat" in verdict_str or "critical" in verdict_str:
            return "threat", "council"
        if "reject" in verdict_str or "hype" in verdict_str or score < 0.45:
            return "hype", "council"
        if score >= 0.70 or "approve" in verdict_str or "high" in verdict_str:
            return "signal", "council"
        return "mixed", "council"

    # 2. Epistemic cascade (ClaimVerifier / BlastRadiusAnalyzer)
    analysis_model = str(analysis.get("model") or "").lower()
    has_epistemic = claim_count > 0 or blast > 0.0 or analysis_model in (
        "blast_radius",
        "epistemic",
        "ollama",
        "groq",
    )
    if has_epistemic:
        if is_security or blast >= 80.0:
            return "threat", "epistemic"
        if velocity >= 75 or blast >= 55.0 or claim_count >= 2:
            return "signal", "epistemic"
        if velocity >= 45 or blast >= 30.0:
            return "mixed", "epistemic"
        return "hype", "epistemic"

    # 3. Heuristic fallback
    stars = int(meta.get("stars") or 0)
    if is_security:
        return "threat", "heuristic"
    if velocity >= 70 or stars >= 1000:
        return "signal", "heuristic"
    if velocity >= 40:
        return "mixed", "heuristic"
    return "hype", "heuristic"


def _extract_council_voices(
    entry: dict[str, Any],
    council_review: dict[str, Any] | None,
) -> list[CouncilVoice]:
    """Extract up to 3 concise persona takes (Cynic, Threat Hunter, Strategist) with deterministic fallbacks."""
    voices: list[CouncilVoice] = []
    if council_review and isinstance(council_review.get("persona_evaluations"), dict):
        evals = council_review["persona_evaluations"]
        persona_map = (
            ("Cynic", ("Cynic", "Skeptic")),
            ("Threat Hunter", ("Threat Hunter", "Architect", "Domain Specialist")),
            ("Strategist", ("Strategist", "Practitioner")),
        )
        for display_name, keys in persona_map:
            for k in keys:
                ev = evals.get(k)
                if isinstance(ev, dict):
                    obs = ev.get("observations") or ev.get("reservations") or []
                    text = ""
                    if isinstance(obs, list) and obs:
                        text = str(obs[0]).strip()
                    elif isinstance(ev.get("summary"), str):
                        text = ev["summary"].strip()
                    if text:
                        voices.append(CouncilVoice(persona=display_name, take=text[:140]))
                        break

    analysis = entry.get("analysis") or {}
    if len(voices) < 3:
        existing = {v.persona for v in voices}
        brief = analysis.get("decision_brief")
        if isinstance(brief, dict):
            fallback_pairs = (
                ("Cynic", brief.get("skeptic_note") or brief.get("risk")),
                ("Threat Hunter", brief.get("technical_impact") or brief.get("signal")),
                ("Strategist", brief.get("action") or brief.get("recommendation")),
            )
            for persona, val in fallback_pairs:
                if persona not in existing and isinstance(val, str) and val.strip():
                    voices.append(CouncilVoice(persona=persona, take=val.strip()[:140]))
                    existing.add(persona)

    if len(voices) < 3:
        existing = {v.persona for v in voices}
        bullets = _extract_bullets(entry)
        fallbacks = (
            ("Cynic", analysis.get("risk_assessment") or (bullets[0] if bullets else None)),
            ("Threat Hunter", analysis.get("attack_vector") or (bullets[1] if len(bullets) > 1 else None)),
            ("Strategist", analysis.get("mitigation") or (bullets[-1] if bullets else None)),
        )
        for persona, val in fallbacks:
            if (
                persona not in existing
                and isinstance(val, str)
                and val.strip()
                and not _is_generic_boilerplate(val)
            ):
                voices.append(CouncilVoice(persona=persona, take=val.strip()[:140]))
                existing.add(persona)

    return voices[:3]


def _normalize_area_weights(raw_weights: list[float]) -> list[float]:
    """Linearly map raw log-scaled weights onto [1.0, 8.0] so max:min area ratio <= 8:1."""
    if not raw_weights:
        return []
    min_w = min(raw_weights)
    max_w = max(raw_weights)
    if max_w <= min_w:
        return [4.0 for _ in raw_weights]
    span = max_w - min_w
    return [round(1.0 + 7.0 * ((w - min_w) / span), 3) for w in raw_weights]


@reels_router.get("/heatmap", response_model=HeatmapResponse)
@limiter.limit("60/minute")
async def get_reels_heatmap(
    request: Request,
    window_hours: int = Query(24, ge=1, le=336),
    limit: int = Query(28, ge=1, le=60),
    group_by: str = Query("sector", pattern="^(sector|flat)$"),
) -> HeatmapResponse:
    """Read-only Finviz-style Signal Heatmap feed with bounded 8:1 area weights and 4-state verdicts."""
    effective_window = window_hours
    fetch_limit = min(max(limit * 4, 60), 140)

    entries, _ = await query_serialized_entries(
        category="all",
        sort_by="velocity",
        watchlist_only=False,
        region=None,
        hours=effective_window,
        limit=fetch_limit,
        offset=0,
    )

    if len(entries) < 8 and effective_window < 72:
        effective_window = 72
        entries, _ = await query_serialized_entries(
            category="all",
            sort_by="velocity",
            watchlist_only=False,
            region=None,
            hours=effective_window,
            limit=fetch_limit,
            offset=0,
        )

    # Filter noise, dedupe, enforce max_per_source=2 and ~30% repo cap
    max_per_source = 2
    max_repo_items = max(1, int(round(limit * 0.30)))
    seen_keys: set[str] = set()
    source_counts: Counter[str] = Counter()
    selected_entries: list[dict[str, Any]] = []
    repo_count = 0

    for e in entries:
        if _is_offtopic_noise(e):
            continue
        dedupe_key = _entry_dedupe_key(e)
        if dedupe_key in seen_keys:
            continue
        src_name = str(e.get("source_name") or "Global AI Radar")
        if source_counts[src_name] >= max_per_source:
            continue

        is_repo = _is_repo_release_entry(e)
        if is_repo and repo_count >= max_repo_items:
            continue

        seen_keys.add(dedupe_key)
        source_counts[src_name] += 1
        if is_repo:
            repo_count += 1
        selected_entries.append(e)
        if len(selected_entries) >= limit:
            break

    # Read-only batch DB lookup for CouncilReviewModel, ClaimModel, and EventDocumentModel cluster counts
    entry_ids = [str(e.get("id")) for e in selected_entries if e.get("id")]
    council_map: dict[str, dict[str, Any]] = {}
    claim_counts: dict[str, int] = {}
    cluster_counts: dict[str, int] = {}

    if entry_ids:
        try:
            async with SqlAlchemyUnitOfWork() as uow:
                c_stmt = (
                    select(CouncilReviewModel)
                    .where(CouncilReviewModel.entry_id.in_(entry_ids))
                    .order_by(CouncilReviewModel.created_at.desc())
                )
                c_res = await uow.session.execute(c_stmt)
                for row in c_res.scalars():
                    if row.entry_id not in council_map:
                        council_map[row.entry_id] = {
                            "consensus_verdict": row.consensus_verdict,
                            "consensus_score": row.consensus_score,
                            "consensus_summary": row.consensus_summary,
                            "persona_evaluations": row.persona_evaluations,
                        }

                ev_stmt = (
                    select(
                        DocumentModel.entry_id,
                        EventDocumentModel.event_id,
                    )
                    .join(
                        EventDocumentModel,
                        EventDocumentModel.doc_id == DocumentModel.id,
                    )
                    .where(DocumentModel.entry_id.in_(entry_ids))
                )
                ev_res = await uow.session.execute(ev_stmt)
                entry_to_event: dict[str, str] = {}
                for eid, evid in ev_res.all():
                    if eid and evid:
                        entry_to_event[eid] = evid

                if entry_to_event:
                    event_ids = list(set(entry_to_event.values()))
                    cnt_stmt = (
                        select(
                            EventDocumentModel.event_id,
                            func.count(EventDocumentModel.id),
                        )
                        .where(EventDocumentModel.event_id.in_(event_ids))
                        .group_by(EventDocumentModel.event_id)
                    )
                    cnt_res = await uow.session.execute(cnt_stmt)
                    ev_doc_counts = dict(cnt_res.all())

                    cl_stmt = (
                        select(ClaimModel.event_id, func.count(ClaimModel.id))
                        .where(ClaimModel.event_id.in_(event_ids))
                        .group_by(ClaimModel.event_id)
                    )
                    cl_res = await uow.session.execute(cl_stmt)
                    ev_claim_counts = dict(cl_res.all())

                    for eid, evid in entry_to_event.items():
                        cluster_counts[eid] = max(1, int(ev_doc_counts.get(evid, 1)))
                        claim_counts[eid] = int(ev_claim_counts.get(evid, 0))
        except Exception as db_exc:
            logger.debug(f"Heatmap read-only enrichment fallback: {db_exc}")

    # Compute raw log-scaled weights: log1p(velocity) + 0.35 * log1p(cluster_count)
    raw_weights: list[float] = []
    for e in selected_entries:
        eid = str(e.get("id") or "")
        analysis = e.get("analysis") or {}
        vel = max(0, int(e.get("threat_velocity") or analysis.get("threat_velocity") or 0))
        ccount = cluster_counts.get(eid, 1)
        raw_weights.append(math.log1p(vel) + 0.35 * math.log1p(ccount))

    normalized_weights = _normalize_area_weights(raw_weights)

    tiles: list[HeatmapTile] = []
    sector_counter: Counter[str] = Counter()

    for idx, e in enumerate(selected_entries):
        eid = str(e.get("id") or "")
        card = _format_reel_card(e)
        analysis = e.get("analysis") or {}
        vel = int(e.get("threat_velocity") or analysis.get("threat_velocity") or 0)
        blast = float(analysis.get("blast_radius_score") or 0.0)
        ccount = cluster_counts.get(eid, 1)
        sector = _assign_heatmap_sector(e)
        sector_counter[sector] += 1

        council_rev = council_map.get(eid)
        verdict_state, verdict_source = _classify_heatmap_verdict(
            e, council_rev, claim_counts.get(eid, 0)
        )
        ticker = _synthesize_ticker(e, card.entities)
        voices = _extract_council_voices(e, council_rev)
        weight = normalized_weights[idx]

        tiles.append(
            HeatmapTile(
                id=card.id,
                ticker=ticker,
                title=card.title,
                summary=card.summary,
                source_name=card.source_name,
                time_ago=card.time_ago,
                published_at=card.published_at,
                url=card.url,
                category=card.category,
                sector=sector,
                verdict_state=verdict_state,
                verdict_source=verdict_source,
                area_weight=weight,
                velocity=vel,
                blast_radius=blast,
                cluster_count=ccount,
                bullets=card.bullets,
                entities=card.entities,
                council_voices=voices,
                is_saved=card.is_saved,
                verification_badge=card.verification_badge,
                lang_tag=card.lang_tag,
                stars=card.stars,
            )
        )

    # Deterministic sort: (area_weight DESC, entry_id ASC)
    tiles.sort(key=lambda t: (-t.area_weight, t.id))

    return HeatmapResponse(
        items=tiles,
        requested_window_hours=window_hours,
        effective_window_hours=effective_window,
        group_by=group_by,
        total_candidates=len(entries),
        sector_counts=dict(sector_counter),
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

    async with SqlAlchemyUnitOfWork() as uow:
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
