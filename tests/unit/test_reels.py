"""
Unit tests for the Reels Deck API endpoints, card formatting, and page routes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
