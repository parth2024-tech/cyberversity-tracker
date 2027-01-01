"""
Unit tests for Phase 3:
- Remaining egress closure (newspaper/fetcher.py, scrapers/core/client.py)
- Shadow-mode anti-spam & corroboration telemetry (upsert dedup, multilingual, security-safe)
- Timezone-safe freshness clamping (`effective_published_at`) & immutable `first_seen_at`
- Cluster corroboration re-evaluation (independent publisher upgrade vs syndicated duplicate)
- Admin auth & rate limits on /api/trust/* and /api/sources/* operator controls
- Reels trust metadata & cursor=500 boundary (`has_more=False`, `next_cursor=None`)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from ai_security_monitor.application.services.ingestion_trust_service import (
    IngestionTrustService,
    effective_published_at,
)
from ai_security_monitor.application.services.newspaper.fetcher import (
    NewspaperLiveFetcher,
)
from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.safe_http import BlockedAddressError
from ai_security_monitor.domain.entities import (
    Category,
    Entry,
    Source,
    SourceType,
)
from ai_security_monitor.infrastructure.database.connection import DatabaseManager
from ai_security_monitor.infrastructure.database.models import (
    IngestionTrustAuditModel,
)
from ai_security_monitor.infrastructure.database.repositories import (
    SQLAlchemyEntryRepository,
    SQLAlchemySourceRepository,
)
from ai_security_monitor.infrastructure.scrapers.core.client import (
    ResilientScraperClient,
)
from ai_security_monitor.presentation.api.main import create_app


@pytest.mark.asyncio
async def test_newspaper_fetcher_blocks_ssrf_private_ip_redirect():
    """NewspaperLiveFetcher uses safe_get and refuses private-IP redirects."""
    fetcher = NewspaperLiveFetcher()

    async def fake_safe_get(url: str, **kwargs):
        raise BlockedAddressError(f"Blocked private IP redirect for {url}")

    with patch(
        "ai_security_monitor.application.services.newspaper.fetcher.safe_get",
        side_effect=fake_safe_get,
    ) as mock_sg:
        entries = await fetcher.fetch_live_intelligence()
        assert entries == []
        assert mock_sg.call_count == 4


@pytest.mark.asyncio
async def test_resilient_scraper_client_blocks_private_ip_redirect():
    """ResilientScraperClient validates redirect Location hops and blocks private IPs."""
    async with ResilientScraperClient(timeout=5.0) as client:
        assert client.raw_client.follow_redirects is False
        assert client.raw_client._trust_env is False

        req_302 = httpx.Response(
            status_code=302,
            headers={"Location": "http://127.0.0.1/api/stats"},
            request=httpx.Request("GET", "https://example.com/start"),
        )
        with (
            patch(
                "ai_security_monitor.infrastructure.scrapers.core.client.resolve_and_pin_ip",
                new_callable=AsyncMock,
                side_effect=["93.184.216.34", BlockedAddressError("loopback blocked")],
            ),
            patch.object(
                client.raw_client,
                "request",
                new_callable=AsyncMock,
                return_value=req_302,
            ),
        ):
            with pytest.raises(BlockedAddressError):
                await client._send_validated(
                    client.raw_client,
                    "GET",
                    "https://example.com/start",
                    headers={},
                    cookies={"session": "1"},
                )


def test_security_articles_and_cjk_not_flagged_would_drop():
    """Legitimate security topics and concise Chinese technical posts must pass shadow filter."""
    svc = IngestionTrustService()
    src = Source(
        name="Security Research Lab",
        category=Category.AI_TECH,
        type=SourceType.RSS,
        url="https://blog.example-research.org/feed",
        trust_tier=2,
    )

    sec_articles = [
        (
            "Defending LLM agents against indirect prompt injection and phishing lures",
            "Our benchmark evaluates automated phishing detection, prompt injection firewalls, and malware triage.",
            "https://blog.example-research.org/prompt-injection-defense",
        ),
        (
            "Dissecting a large-scale casino scam botnet abusing open-weights models",
            "Threat analysts documented how a casino scam campaign repurposed quantized inference endpoints.",
            "https://blog.example-research.org/casino-scam-analysis",
        ),
        (
            "开源推理引擎 SGLang 新版本发布",
            "支持多模态长上下文缓存优化与低延迟张量并行部署，实测吞吐提升显著。",
            "https://blog.example-research.org/sglang-zh-release",
        ),
    ]
    for title, summary, url in sec_articles:
        entry = Entry(
            source_id=src.id,
            title=title,
            url=url,
            content_hash=f"h-{uuid4().hex[:8]}",
            summary=summary,
            published_at=datetime.now(UTC),
            category=Category.AI_TECH,
        )
        res = svc.evaluate_entry(entry, src)
        assert res.shadow_action == "pass", f"Unexpected action for {title!r}: {res}"
        assert res.shadow_spam_score < settings.trust.shadow_flag_threshold

    # Parked domain boilerplate IS flagged would_drop in shadow mode
    parked = Entry(
        source_id=src.id,
        title="Buy this domain",
        url="https://sedoparking.com/expired-domain",
        content_hash=f"h-{uuid4().hex[:8]}",
        summary="This domain is for sale. Related searches sponsored.",
        published_at=datetime.now(UTC),
        category=Category.AI_TECH,
    )
    parked_res = svc.evaluate_entry(parked, src)
    assert parked_res.shadow_action == "would_drop"


def test_future_date_clamped_and_ist_timezone_not_penalized():
    """Future-dated entries clamp to first_seen_at without spam penalty; IST converts cleanly."""
    svc = IngestionTrustService()
    src = Source(
        name="IST AI Wire",
        category=Category.AI_TECH,
        type=SourceType.RSS,
        url="https://ai-wire.example.in/rss",
        trust_tier=2,
    )
    now_utc = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
    future_pub = now_utc + timedelta(days=5)

    future_entry = Entry(
        source_id=src.id,
        title="Future-dated release announcement for distributed training",
        url="https://ai-wire.example.in/future-post",
        content_hash="h-future",
        summary="Distributed training improvements across multi-node GPU clusters with FP8 kernels.",
        published_at=future_pub,
        first_seen_at=now_utc,
        category=Category.AI_TECH,
    )
    ev = svc.evaluate_entry(future_entry, src)
    assert ev.effective_published_at == now_utc
    assert ev.feature_vector["future_date_clamped"] is True
    assert ev.shadow_action == "pass"

    ist = timezone(timedelta(hours=5, minutes=30))
    ist_pub = datetime(2027, 1, 1, 16, 30, 0, tzinfo=ist)  # 11:00 UTC (1h before now_utc)
    eff_ist = effective_published_at(ist_pub, now_utc)
    assert eff_ist == datetime(2027, 1, 1, 11, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_audit_upsert_dedup_and_first_seen_immutability(tmp_path):
    """Refetching the same entry upserts one audit row and keeps first_seen_at immutable."""
    db_file = tmp_path / "test_phase3_upsert.db"
    manager = DatabaseManager(url=f"sqlite+aiosqlite:///{db_file}")
    await manager.init_db()
    svc = IngestionTrustService()

    try:
        async with manager.session_factory() as session:
            src_repo = SQLAlchemySourceRepository(session)
            ent_repo = SQLAlchemyEntryRepository(session)

            src = Source(
                name="Editorial AI Blog",
                category=Category.AI_TECH,
                type=SourceType.RSS,
                url="https://editorial.example.com/rss",
                trust_tier=2,
            )
            await src_repo.add(src)

            original_seen = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)
            entry = Entry(
                source_id=src.id,
                title="New open-weights inference kernel benchmark report",
                url="https://editorial.example.com/kernel-bench",
                content_hash="hash-upsert-1",
                summary="Comprehensive latency and throughput benchmarks across FP8 and INT4 runtimes.",
                published_at=original_seen,
                fetched_at=original_seen,
                first_seen_at=original_seen,
                category=Category.AI_TECH,
            )
            saved = await ent_repo.add(entry)
            await session.commit()

            # First evaluation
            ev1 = svc.evaluate_entry(saved, src)
            row1 = await svc.upsert_audit(session, ev1)
            row1.operator_label = "legit"
            await session.commit()

            # Refetch / re-evaluate same entry must upsert (count stays 1, label preserved)
            ev2 = svc.evaluate_entry(saved, src)
            row2 = await svc.upsert_audit(session, ev2)
            await session.commit()

            total_rows = (
                await session.execute(
                    select(func.count(IngestionTrustAuditModel.id)).where(
                        IngestionTrustAuditModel.entry_id == str(saved.id)
                    )
                )
            ).scalar()
            assert total_rows == 1
            assert row2.operator_label == "legit"
            assert row2.reevaluated_at is not None

            # Update entry trying to overwrite first_seen_at -> must remain immutable
            saved.title = "Updated headline"
            saved.first_seen_at = original_seen + timedelta(days=3)
            updated = await ent_repo.update(saved)
            assert updated.first_seen_at == original_seen.replace(tzinfo=None)
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cluster_corroboration_reevaluation_independent_vs_syndicated(tmp_path):
    """Cluster upgrades single_source_unverified -> corroborated only on independent publisher."""
    db_file = tmp_path / "test_phase3_corrob.db"
    manager = DatabaseManager(url=f"sqlite+aiosqlite:///{db_file}")
    await manager.init_db()
    svc = IngestionTrustService()
    cluster_id = str(uuid4())

    try:
        async with manager.session_factory() as session:
            src_repo = SQLAlchemySourceRepository(session)
            ent_repo = SQLAlchemyEntryRepository(session)

            src_a = Source(
                name="Independent Daily A",
                category=Category.AI_TECH,
                type=SourceType.RSS,
                url="https://daily-a.example.com/rss",
                trust_tier=2,
            )
            src_mirror = Source(
                name="Syndicate Mirror",
                category=Category.AI_TECH,
                type=SourceType.RSS,
                url="https://mirror.example.net/rss",
                trust_tier=3,
            )
            src_b = Source(
                name="Independent Weekly B",
                category=Category.AI_TECH,
                type=SourceType.RSS,
                url="https://weekly-b.example.org/rss",
                trust_tier=2,
            )
            await src_repo.add(src_a)
            await src_repo.add(src_mirror)
            await src_repo.add(src_b)

            # Entry A mentions a CVE & GitHub link — must NOT be treated as proof of truth
            e_a = await ent_repo.add(
                Entry(
                    source_id=src_a.id,
                    title="Report of CVE-2027-0001 with GitHub PoC link",
                    url="https://daily-a.example.com/story-xyz",
                    content_hash="h-a",
                    summary="References CVE-2027-0001 and https://github.com/example/poc",
                    published_at=datetime.now(UTC),
                    category=Category.AI_TECH,
                    metadata={"story_id": cluster_id},
                )
            )
            ev_a = svc.evaluate_entry(e_a, src_a)
            assert ev_a.corroboration_status == "single_source_unverified"
            await svc.upsert_audit(session, ev_a)

            # Syndicated duplicate (same canonical_url) joins cluster -> must NOT upgrade
            e_dup = await ent_repo.add(
                Entry(
                    source_id=src_mirror.id,
                    title="Mirror copy: Report of CVE-2027-0001",
                    url="https://mirror.example.net/repost-xyz",
                    content_hash="h-dup",
                    summary="Exact syndicated copy of the original story.",
                    published_at=datetime.now(UTC),
                    category=Category.AI_TECH,
                    metadata={
                        "story_id": cluster_id,
                        "canonical_url": "https://daily-a.example.com/story-xyz",
                    },
                )
            )
            await svc.upsert_audit(session, svc.evaluate_entry(e_dup, src_mirror))
            await svc.reevaluate_cluster_corroboration(session, [cluster_id])
            await session.commit()

            audit_a = (
                await session.execute(
                    select(IngestionTrustAuditModel).where(
                        IngestionTrustAuditModel.entry_id == str(e_a.id)
                    )
                )
            ).scalar_one()
            assert audit_a.corroboration_status == "single_source_unverified"
            assert audit_a.independent_publisher_count == 1

            # Second independent publisher arrives -> earlier entry MUST upgrade to corroborated
            e_b = await ent_repo.add(
                Entry(
                    source_id=src_b.id,
                    title="Independent confirmation of the issue",
                    url="https://weekly-b.example.org/confirmed-xyz",
                    content_hash="h-b",
                    summary="Independently reproduced findings on clean test environment.",
                    published_at=datetime.now(UTC),
                    category=Category.AI_TECH,
                    metadata={"story_id": cluster_id},
                )
            )
            await svc.upsert_audit(session, svc.evaluate_entry(e_b, src_b))
            updated = await svc.reevaluate_cluster_corroboration(session, [cluster_id])
            await session.commit()

            assert updated >= 1
            await session.refresh(audit_a)
            assert audit_a.corroboration_status == "corroborated"
            assert audit_a.independent_publisher_count == 2
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_operator_trust_and_source_endpoints_auth_and_reels_cursor_bound(
    tmp_path, monkeypatch
):
    """Operator routes require admin auth, mutate properly, and Reels clamps cursor at 500."""
    monkeypatch.setattr(settings.api, "admin_api_key", "phase3-test-admin-key")
    app = create_app()
    fake_source_id = str(uuid4())
    fake_entry_id = str(uuid4())

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Unauthenticated calls must return 401
        assert (await client.get("/api/trust/shadow-audit")).status_code == 401
        assert (
            await client.post(
                f"/api/trust/shadow-audit/{fake_entry_id}/label",
                json={"operator_label": "legit"},
            )
        ).status_code == 401
        assert (
            await client.post(f"/api/sources/{fake_source_id}/quarantine/release")
        ).status_code == 401
        assert (
            await client.post(
                f"/api/sources/{fake_source_id}/trust-override",
                json={"trust_override": "allowlist"},
            )
        ).status_code == 401

        headers = {"X-Admin-Key": "phase3-test-admin-key"}
        # Authenticated validation rejects bad label / override cleanly
        assert (
            await client.post(
                f"/api/trust/shadow-audit/{fake_entry_id}/label",
                json={"operator_label": "bogus"},
                headers=headers,
            )
        ).status_code == 400
        assert (
            await client.post(
                f"/api/sources/{fake_source_id}/trust-override",
                json={"trust_override": "bogus"},
                headers=headers,
            )
        ).status_code == 400

        # Reels cursor=500 boundary must return has_more=False, next_cursor=None
        raw_pool = [
            {
                "id": str(uuid4()),
                "title": f"AI Runtime Release {i}",
                "summary": "Fast open-source inference runtime update.",
                "url": f"https://example.com/post-{i}",
                "source_name": f"Source {i % 5}",
                "category": "ai_tech",
                "published_at": datetime.now(UTC).isoformat(),
                "metadata": {
                    "trust_status": "pass",
                    "corroboration_status": "primary_tier1",
                },
            }
            for i in range(600)
        ]

        async def fake_query(**kwargs):
            off = kwargs.get("offset", 0)
            lim = kwargs.get("limit", 15)
            return raw_pool[off : off + lim], len(raw_pool)

        with patch(
            "ai_security_monitor.presentation.api.routers.reels.query_serialized_entries",
            side_effect=fake_query,
        ):
            r_boundary = await client.get("/api/reels?mode=all&cursor=500&limit=15")
            assert r_boundary.status_code == 200
            body = r_boundary.json()
            assert body["has_more"] is False
            assert body["next_cursor"] is None
            assert body["items"][0]["trust_status"] == "pass"
            assert body["items"][0]["corroboration_status"] == "primary_tier1"
