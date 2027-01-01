"""
Unit tests for the Reels Deck API endpoints, card formatting, and page routes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from ai_security_monitor.config.settings import settings
from ai_security_monitor.domain.entities import Category, Entry, Source, SourceType
from ai_security_monitor.infrastructure.database.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from ai_security_monitor.presentation.api.main import create_app
from ai_security_monitor.presentation.api.routers.reels import (
    _compute_time_ago,
    _extract_bullets,
    _format_reel_card,
    _is_offtopic_noise,
    _is_repo_release_entry,
    _select_balanced_top_cards,
)


def test_compute_time_ago():
    now = datetime.now(UTC)

    # Just now
    iso_recent = (now - timedelta(seconds=20)).isoformat()
    assert _compute_time_ago(iso_recent) == "Just now"

    # Minutes ago
    iso_mins = (now - timedelta(minutes=15)).isoformat()
    assert _compute_time_ago(iso_mins) == "15m ago"

    # Hours ago
    iso_hours = (now - timedelta(hours=4)).isoformat()
    assert _compute_time_ago(iso_hours) == "4h ago"

    # Days ago
    iso_days = (now - timedelta(days=3)).isoformat()
    assert _compute_time_ago(iso_days) == "3d ago"

    # None / Invalid
    assert _compute_time_ago(None) == "Recent"
    assert _compute_time_ago("invalid-date") == "Recent"


def test_extract_bullets_from_analysis():
    entry = {
        "title": "vLLM v0.7.0 High-Throughput Inference Engine",
        "summary": "Full summary text here.",
        "analysis": {
            "capability_summary": "PagedAttention v2 kernel with zero-copy KV cache memory reduction.",
            "actionable_insight": "Deploy in production clusters to reduce inference latency by 40%.",
            "tech_focus": "High-Throughput LLM Inference Runtime",
            "affected_ecosystem": ["CUDA", "vLLM", "Triton"],
        },
    }
    bullets = _extract_bullets(entry)
    assert len(bullets) <= 3
    assert any("PagedAttention" in b for b in bullets)
    assert any("Deploy in production" in b for b in bullets)


def test_extract_bullets_strips_scraper_metadata_and_headline_duplicates():
    entry = {
        "title": "DeepSeek-R2 Open Weights Released With Sparse Attention Kernel",
        "summary": (
            "Source: GitHub Releases\n"
            "Author: deepseek-ai\n"
            "Twitter/X | @deepseek_ai: DeepSeek-R2 Open Weights Released With Sparse Attention Kernel.\n"
            "DeepSeek-R2 Open Weights Released With Sparse Attention Kernel.\n"
            "Delivers 3.2x faster long-context decoding on H100 clusters with Apache 2.0 weights."
        ),
        "analysis": {
            "capability_summary": "Sparse MLA attention cuts KV cache footprint by 68% at 128k context.",
        },
    }
    bullets = _extract_bullets(entry)
    assert bullets
    assert not any(b.startswith(("Source:", "Author:", "Twitter/X")) for b in bullets)
    assert not any(
        b.lower().rstrip(".") == "deepseek-r2 open weights released with sparse attention kernel"
        for b in bullets
    )
    assert any("3.2x faster" in b for b in bullets)
    assert any("68% at 128k" in b for b in bullets)


def test_format_reel_card():
    entry = {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "title": "vLLM v0.7.0 High-Throughput Engine",
        "source_name": "GitHub Trending",
        "published_at": datetime.now(UTC).isoformat(),
        "url": "https://github.com/vllm-project/vllm",
        "category": "github_trending",
        "metadata": {"stars": 42500, "is_translated": True, "detected_language": "zh", "detected_language_flag": "🇨🇳"},
        "analysis": {
            "capability_summary": "Kernel optimizations for multi-GPU serving.",
            "actionable_insight": "Upgrade container images.",
        },
        "is_important": True,
        "heat_score": 92.5,
        "tags": ["vllm", "cuda"],
    }
    card = _format_reel_card(entry)
    assert card.id == entry["id"]
    assert card.title == entry["title"]
    assert card.source_name == "GitHub Trending"
    assert card.accent_class == "accent-cyan"
    assert "★ 42,500" in card.verification_badge
    assert card.lang_tag == "🇨🇳 ZH → EN"
    assert card.is_saved is True
    assert card.heat_score == 92.5


@pytest.mark.asyncio
async def test_reels_feed_endpoint():
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Default top mode
        resp = await client.get("/api/reels?mode=top&cursor=0&limit=5")
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert "total" in data
        assert data["mode"] == "top"
        assert len(data["items"]) <= 5
        if data["items"]:
            first = data["items"][0]
            assert "id" in first
            assert "title" in first
            assert "source_name" in first
            assert "bullets" in first
            assert "accent_class" in first

        # China mode
        resp_cn = await client.get("/api/reels?mode=china&limit=3")
        assert resp_cn.status_code == 200
        assert resp_cn.json()["mode"] == "china"

        # Watchlist mode
        resp_wl = await client.get("/api/reels?mode=watchlist&limit=3")
        assert resp_wl.status_code == 200
        assert resp_wl.json()["mode"] == "watchlist"

        # All mode
        resp_all = await client.get("/api/reels?mode=all&limit=3")
        assert resp_all.status_code == 200
        assert resp_all.json()["mode"] == "all"


@pytest.mark.asyncio
async def test_dismiss_persistence_and_auth(monkeypatch):
    """Verify dismissal persists soft-purge to database and enforces administrative auth when enabled."""
    app = create_app()

    # 1. Setup sample entry in isolated test DB
    entry_id = uuid4()
    source_id = uuid4()
    source = Source(
        id=source_id,
        name="Dismissal Test Source",
        category=Category.AI_MODELS,
        type=SourceType.RSS,
        url=f"https://test.ai/source-{source_id}",
    )
    entry = Entry(
        id=entry_id,
        source_id=source_id,
        title="Candidate For Dismissal Triage",
        url=f"https://test.ai/dismiss-{entry_id}",
        content_hash=f"hash_{entry_id}",
        summary="Entry to test soft-purge dismissal persistence.",
        published_at=datetime.now(UTC),
        category=Category.AI_MODELS,
    )

    async with SqlAlchemyUnitOfWork() as uow:
        await uow.sources.add(source)
        await uow.entries.add(entry)
        await uow.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Invalid UUID
        resp_inv = await client.post("/api/reels/not-a-uuid/dismiss")
        assert resp_inv.status_code == 400

        # Non-existent UUID
        resp_missing = await client.post(f"/api/reels/{uuid4()}/dismiss")
        assert resp_missing.status_code == 404

        # Valid dismissal (no admin key configured in dev -> succeeds)
        resp_ok = await client.post(f"/api/reels/{entry_id}/dismiss")
        assert resp_ok.status_code == 200
        data = resp_ok.json()
        assert data["status"] == "ok"
        assert data["entry_id"] == str(entry_id)
        assert data["persisted"] is True

        # Verify entry is soft-purged in DB
        async with SqlAlchemyUnitOfWork() as uow:
            persisted = await uow.entries.get(entry_id, include_purged=True)
            assert persisted is not None
            assert persisted.is_purged is True

        # 2. Test Admin Auth requirement when key configured
        monkeypatch.setattr(settings.api, "admin_api_key", "secret-reels-admin-key")

        # Unauthenticated dismiss fails 401
        resp_unauth = await client.post(f"/api/reels/{entry_id}/dismiss")
        assert resp_unauth.status_code == 401

        # Authenticated dismiss with X-Admin-Key succeeds
        resp_auth = await client.post(
            f"/api/reels/{entry_id}/dismiss",
            headers={"X-Admin-Key": "secret-reels-admin-key"},
        )
        assert resp_auth.status_code == 200


@pytest.mark.asyncio
async def test_reels_static_page():
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/reels")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        assert "Reels Radar" in resp.text

        resp_slash = await client.get("/reels/")
        assert resp_slash.status_code == 200
        assert "Reels Radar" in resp_slash.text


def test_reels_filters_boilerplate_and_offtopic_noise():
    noisy_politics = {
        "title": "Australian state election provides 'dry run' for federal contest",
        "summary": "Voters head to the polls this Saturday.",
        "category": "ai_tech",
    }
    assert _is_offtopic_noise(noisy_politics) is True

    valid_ai = {
        "title": "NVIDIA TensorRT-LLM v1.3.0 adds DeepSeek-V4 support",
        "summary": "Kernel optimizations for Blackwell GPUs.",
        "category": "ai_tech",
    }
    assert _is_offtopic_noise(valid_ai) is False

    boilerplate_entry = {
        "title": "vLLM v0.7.0",
        "summary": "PagedAttention kernel lowers KV cache fragmentation by 40%.",
        "analysis": {
            "capability_summary": "Ecosystem Footprint: Universal integration across standard Python / GPU environments.",
            "actionable_insight": "Integration Guide: Deployable via standard container runtimes, Hugging Face, or local inference engines.",
            "affected_ecosystem": ["General AI Stack", "vLLM"],
        },
    }
    bullets = _extract_bullets(boilerplate_entry)
    assert any("PagedAttention" in b for b in bullets)
    assert all("Universal integration across standard Python" not in b for b in bullets)


def test_top_mode_caps_repos_leads_with_news_and_filters_low_signal_research():
    now_iso = datetime.now(UTC).isoformat()
    synthetic_entries = []

    # 8 GitHub repos at top of raw list
    for i in range(8):
        synthetic_entries.append(
            {
                "id": str(uuid4()),
                "title": f"org/ai-repo-{i}",
                "summary": "Open-source inference runtime release on GitHub.",
                "source_name": f"GitHub Source {i}",
                "url": f"https://github.com/org/ai-repo-{i}",
                "category": "github_trending",
                "published_at": now_iso,
                "threat_velocity": 98,
                "heat_score": 1.0,
            }
        )

    # 2 low-signal research papers (must be filtered in mode=top) + 1 high-signal paper
    synthetic_entries.append(
        {
            "id": str(uuid4()),
            "title": "Routine Incremental Benchmark Study",
            "summary": "Minor ablation on small dataset.",
            "source_name": "arXiv AI",
            "url": "https://arxiv.org/abs/2611.00001",
            "category": "ai_research",
            "published_at": now_iso,
            "threat_velocity": 60,
            "heat_score": 0.4,
        }
    )
    synthetic_entries.append(
        {
            "id": str(uuid4()),
            "title": "Seminal Frontier Scaling Breakthrough",
            "summary": "High-velocity test-time compute scaling architecture.",
            "source_name": "arXiv Frontier",
            "url": "https://arxiv.org/abs/2611.99999",
            "category": "ai_research",
            "published_at": now_iso,
            "threat_velocity": 95,
            "heat_score": 1.5,
        }
    )

    # Non-repo AI news / tooling entries
    for idx, (cat, src) in enumerate(
        [
            ("ai_tech", "The Decoder"),
            ("cyber_tools", "Simon Willison AI"),
            ("ai_models", "OpenAI Newsroom"),
            ("ai_tech", "Hacker News"),
            ("cyber_tools", "Anthropic Engineering"),
        ]
    ):
        synthetic_entries.append(
            {
                "id": str(uuid4()),
                "title": f"LLM Platform Update #{idx}",
                "summary": "Frontier model inference optimization and agent tooling.",
                "source_name": src,
                "url": f"https://news.example.com/ai-{idx}",
                "category": cat,
                "published_at": now_iso,
                "threat_velocity": 92,
                "heat_score": 1.1,
            }
        )

    cards = _select_balanced_top_cards(
        synthetic_entries, limit=15, max_repo_items=2, max_per_source=2
    )

    # Slot #1 must be non-repo AI news/tooling
    assert not _is_repo_release_entry(cards[0].model_dump())

    # Repo count capped at <= 2
    repo_count = sum(1 for c in cards if _is_repo_release_entry(c.model_dump()))
    assert repo_count <= 2

    # Low-signal research excluded, high-signal research included
    titles = [c.title for c in cards]
    assert "Routine Incremental Benchmark Study" not in titles
    assert "Seminal Frontier Scaling Breakthrough" in titles


@pytest.mark.asyncio
async def test_reels_modes_repos_research_and_cursor_progression():
    now_iso = datetime.now(UTC).isoformat()

    # Build 20 raw rows where first 5 rows are noisy/filtered and remaining are valid
    raw_pool = [
        {
            "id": str(uuid4()),
            "title": f"Australian state election #{i}",
            "summary": "Election coverage.",
            "source_name": "Nikkei Asia",
            "url": f"https://nikkei.example.com/elec-{i}",
            "category": "ai_tech",
            "published_at": now_iso,
            "threat_velocity": 70,
        }
        for i in range(5)
    ] + [
        {
            "id": str(uuid4()),
            "title": f"Qwen Inference Tool #{i}",
            "summary": "Fast GPU runtime for LLM deployment.",
            "source_name": f"Tool Source {i}",
            "url": f"https://tools.example.com/item-{i}",
            "category": "ai_tech",
            "published_at": now_iso,
            "threat_velocity": 90,
        }
        for i in range(15)
    ]

    async def fake_query(
        *,
        category="all",
        sort_by="top",
        watchlist_only=False,
        region=None,
        hours=336,
        limit=15,
        offset=0,
    ):
        if category == "ai_research":
            research_row = {
                "id": str(uuid4()),
                "title": "Reasoning Paper 2026",
                "summary": "Novel LLM test-time compute method.",
                "source_name": "arXiv AI",
                "url": "https://arxiv.org/abs/2611.12345",
                "category": "ai_research",
                "published_at": now_iso,
                "threat_velocity": 90,
            }
            return [research_row], 1
        return raw_pool[offset : offset + limit], len(raw_pool)

    app = create_app()
    with patch(
        "ai_security_monitor.presentation.api.routers.reels.query_serialized_entries",
        side_effect=fake_query,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Verify mode=all with cursor=0, limit=5 skips 5 noisy rows, scans 10 raw rows total
            r1 = await client.get("/api/reels?mode=all&cursor=0&limit=5")
            assert r1.status_code == 200
            d1 = r1.json()
            assert len(d1["items"]) == 5
            assert d1["next_cursor"] == 10  # Advanced by raw rows scanned (5 skipped + 5 kept), not len(items)
            assert d1["has_more"] is True

            # Verify mode=research returns ai_research
            r_res = await client.get("/api/reels?mode=research&limit=5")
            assert r_res.status_code == 200
            assert r_res.json()["mode"] == "research"
            assert r_res.json()["items"][0]["category"] == "ai_research"

            # Verify mode=repos endpoint works
            r_rep = await client.get("/api/reels?mode=repos&limit=5")
            assert r_rep.status_code == 200
            assert r_rep.json()["mode"] == "repos"


@pytest.mark.asyncio
async def test_dismiss_schedules_background_profile_refresh():
    app = create_app()
    entry_id = uuid4()
    source_id = uuid4()

    async with SqlAlchemyUnitOfWork() as uow:
        await uow.sources.add(
            Source(
                id=source_id,
                name="BG Dismiss Test Source",
                category=Category.AI_MODELS,
                type=SourceType.RSS,
                url=f"https://bgtest.ai/source-{source_id}",
            )
        )
        await uow.entries.add(
            Entry(
                id=entry_id,
                source_id=source_id,
                title="Background Dismiss Test Card",
                url=f"https://bgtest.ai/card-{entry_id}",
                content_hash=f"bghash_{entry_id}",
                summary="Verifies BackgroundTasks runs vault_feedback_service.refresh_profile.",
                published_at=datetime.now(UTC),
                category=Category.AI_MODELS,
            )
        )
        await uow.commit()

    with patch(
        "ai_security_monitor.presentation.api.routers.reels.vault_feedback_service.refresh_profile",
        new_callable=AsyncMock,
    ) as mock_refresh:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(f"/api/reels/{entry_id}/dismiss")
            assert resp.status_code == 200
            assert resp.json()["persisted"] is True

        mock_refresh.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_top_mode_pagination_across_multiple_pages():
    """mode='top' must paginate across >15 balanced cards without dropping items."""
    now_iso = datetime.now(UTC).isoformat()
    raw_pool = [
        {
            "id": str(uuid4()),
            "title": f"Qwen Model Release #{i}",
            "summary": "New open-weights frontier model benchmarked.",
            "source_name": f"AI Lab {i}",
            "url": f"https://labs.example.com/release-{i}",
            "category": "ai_models",
            "published_at": now_iso,
            "threat_velocity": 95 - i,
        }
        for i in range(25)
    ]

    async def fake_query(**kwargs):
        offset = kwargs.get("offset", 0)
        limit = kwargs.get("limit", 15)
        return raw_pool[offset : offset + limit], len(raw_pool)

    app = create_app()
    with patch(
        "ai_security_monitor.presentation.api.routers.reels.query_serialized_entries",
        side_effect=fake_query,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.get("/api/reels?mode=top&cursor=0&limit=15")
            assert r1.status_code == 200
            d1 = r1.json()
            assert len(d1["items"]) == 15
            assert d1["next_cursor"] == 15
            assert d1["has_more"] is True

            r2 = await client.get(f"/api/reels?mode=top&cursor={d1['next_cursor']}&limit=15")
            assert r2.status_code == 200
            d2 = r2.json()
            assert len(d2["items"]) == 10
            assert d2["next_cursor"] is None
            assert d2["has_more"] is False

            ids1 = {item["id"] for item in d1["items"]}
            ids2 = {item["id"] for item in d2["items"]}
            assert len(ids1 | ids2) == 25
            assert ids1.isdisjoint(ids2)

            r_over = await client.get("/api/reels?mode=top&cursor=501&limit=15")
            assert r_over.status_code == 422
