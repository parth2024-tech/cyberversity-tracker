"""
Pytest configuration and global fixtures.
"""

from __future__ import annotations

import os

# Guarantee that automated test sessions use an isolated throwaway SQLite DB
# per worker/process and never mutate a developer's real local database or production state.
_worker_id = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
_run_scope = _worker_id if _worker_id else f"pid_{os.getpid()}"
TEST_DATA_DIR = f"/tmp/aetherguard_test_data/{_run_scope}"
os.environ["DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE__URL"] = f"sqlite+aiosqlite:///{TEST_DATA_DIR}/monitor.db"
os.environ["DB_URL"] = f"sqlite+aiosqlite:///{TEST_DATA_DIR}/monitor.db"
os.makedirs(TEST_DATA_DIR, exist_ok=True)

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture(scope="session", autouse=True)
def guard_dev_db_immutability():
    """Session fixture that hashes data/monitor.db before and after the run and fails on any change;
    plus an assertion on the resolved URL."""
    from ai_security_monitor.config.settings import settings
    from ai_security_monitor.infrastructure.database.connection import db_manager

    # 1. Assert on the resolved URL
    resolved_settings_url = settings.database.resolved_url
    resolved_db_mgr_url = db_manager.url

    assert (
        "data/monitor.db" not in resolved_settings_url
        or "/tmp" in resolved_settings_url
    ), (
        f"CRITICAL TEST ISOLATION FAILURE: settings.database.resolved_url must not point to data/monitor.db! Resolved: {resolved_settings_url}"
    )
    assert (
        "data/monitor.db" not in resolved_db_mgr_url
        or "/tmp" in resolved_db_mgr_url
    ), (
        f"CRITICAL TEST ISOLATION FAILURE: db_manager.url must not point to data/monitor.db! Resolved: {resolved_db_mgr_url}"
    )

    dev_db = Path("data/monitor.db")
    initial_hash = None
    if dev_db.exists():
        initial_hash = hashlib.sha256(dev_db.read_bytes()).hexdigest()

    yield

    if dev_db.exists() and initial_hash is not None:
        final_hash = hashlib.sha256(dev_db.read_bytes()).hexdigest()
        assert final_hash == initial_hash, (
            f"CRITICAL TEST ISOLATION FAILURE: data/monitor.db was modified during the test suite! "
            f"Initial SHA256: {initial_hash}, Final SHA256: {final_hash}"
        )


@pytest.fixture(autouse=True)
def reset_slm_circuit_breaker():
    """Ensure SLM circuit breaker state is cleanly reset before and after every test."""
    from ai_security_monitor.infrastructure.analyzers.slm_circuit_breaker import (
        slm_circuit_breaker,
    )

    slm_circuit_breaker.reset()
    yield
    slm_circuit_breaker.reset()

from ai_security_monitor.domain.entities import (
    Category,
    Entry,
    Source,
    SourceType,
)
from ai_security_monitor.infrastructure.database.connection import db_manager
from ai_security_monitor.infrastructure.database.models import Base
from ai_security_monitor.infrastructure.database.unit_of_work import UnitOfWork


def pytest_sessionstart(session: pytest.Session) -> None:
    """Ensure database tables exist and initial sources are seeded before running test session."""
    import asyncio
    import os

    from ai_security_monitor.config.settings import settings

    # Assert on resolved database URL, not merely DATA_DIR
    resolved_url = settings.database.url
    assert (
        "sqlite+aiosqlite:////tmp/" in resolved_url
        or "memory" in resolved_url
    ), (
        f"CRITICAL TEST ISOLATION FAILURE: Database URL does not resolve to an isolated test path: {resolved_url}"
    )
    # Strict safeguard: never target real local data/monitor.db
    assert not resolved_url.endswith("/data/monitor.db"), (
        f"CRITICAL TEST ISOLATION FAILURE: Database URL targets real dev/prod DB: {resolved_url}"
    )

    # Wipe stale test database file to guarantee a fresh state on each test session run
    data_dir = os.environ.get("DATA_DIR")
    if data_dir and os.path.exists(data_dir):
        db_file = os.path.join(data_dir, "monitor.db")
        if os.path.exists(db_file):
            try:
                os.remove(db_file)
            except OSError:
                pass

    assert "/tmp/aetherguard_test_data" in settings.database.url, (
        f"CRITICAL SAFETY CHECK FAILED: tests must never target development database! "
        f"Resolved url: {settings.database.url}"
    )

    from ai_security_monitor.application.services.monitor_service import MonitorService

    async def _init_clean_db() -> None:
        await db_manager.init_db()
        monitor_service = MonitorService()
        await monitor_service.init_sources()
        await db_manager.close()

    asyncio.run(_init_clean_db())


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean up per-worker temporary test directory after session completes."""
    import shutil

    if TEST_DATA_DIR.startswith("/tmp/aetherguard_test_data/"):
        shutil.rmtree(TEST_DATA_DIR, ignore_errors=True)


@pytest_asyncio.fixture
async def test_db_engine():
    """Create in-memory SQLite engine for fast testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def test_uow(test_db_engine):
    """Provide isolated UnitOfWork for unit tests."""
    session_factory = async_sessionmaker(
        test_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    session = session_factory()
    uow = UnitOfWork(session=session)
    yield uow
    await session.close()


@pytest.fixture
def sample_source() -> Source:
    return Source(
        id=uuid4(),
        name="Test arXiv Feed",
        category=Category.AI_RESEARCH,
        type=SourceType.ARXIV,
        url="http://export.arxiv.org/api/query",
        query="cat:cs.CR",
        rate_limit_seconds=10,
        enabled=True,
    )


@pytest.fixture
def sample_entry(sample_source: Source) -> Entry:
    return Entry(
        id=uuid4(),
        source_id=sample_source.id,
        title="Zero-Day Jailbreak Attack on Frontier Vision-Language Models",
        url="https://arxiv.org/abs/2401.00001",
        content_hash="a" * 64,
        summary="Novel adversarial prompt injection and jailbreak vector exploiting multimodal alignment.",
        published_at=datetime.now(UTC),
        category=Category.AI_RESEARCH,
        tags=["jailbreak", "llm", "adversarial"],
    )
