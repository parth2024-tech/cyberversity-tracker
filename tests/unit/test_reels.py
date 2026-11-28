"""
Unit tests for the Reels Deck API endpoints, card formatting, and page routes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from ai_security_monitor.presentation.api.main import create_app
from ai_security_monitor.presentation.api.routers.reels import (
    _compute_time_ago,
    _extract_bullets,
    _format_reel_card,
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
    assert "PagedAttention" in bullets[0]
    assert "Deploy in production" in bullets[1]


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

        # Dismiss endpoint
        resp_dismiss = await client.post("/api/reels/test-id-123/dismiss")
        assert resp_dismiss.status_code == 200
        assert resp_dismiss.json() == {"status": "ok", "entry_id": "test-id-123", "dismissed": True}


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
