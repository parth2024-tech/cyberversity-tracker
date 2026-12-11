"""Unit tests for the audit-diff regression fixes.

Covers:
  (a) commit failure must NOT silently succeed after rollback
      (DatabaseManager.session + UnitOfWork.commit);
  (b) concurrent _get_model() waits for initialization instead of
      returning None mid-load (double-checked locking);
  (c) byte-budget backup pruning keeps newest, drops oldest;
  (d) toggle_importance stores real JSON booleans (true/false, not
      "true"/"false" strings) in the raw metadata_json document.
"""

from __future__ import annotations

import pytest

from ai_security_monitor.application.services.backup_service import BackupService
from ai_security_monitor.infrastructure.analyzers.embedding_service import (
    EmbeddingService,
)
from ai_security_monitor.infrastructure.database.connection import DatabaseManager
from ai_security_monitor.infrastructure.database.models import (
    Base,
    EntryModel,
    SourceModel,
)
from ai_security_monitor.infrastructure.database.unit_of_work import UnitOfWork

# --------------------------------------------------------------------------
# (a) Silent data loss: rollback -> retry-commit loops removed
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_commit_failure_propagates_and_writes_nothing(tmp_path):
    """A commit-time failure raises (not silently swallowed) and the
    pending insert is rolled back — no partial writes survive."""
    manager = DatabaseManager(url=f"sqlite+aiosqlite:///{tmp_path / 'sess.db'}")
    async with manager.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    class _ExplodingCommitSession:
        """Delegates to a real session but fails the exit-time commit."""

        def __init__(self, real):
            self._real = real

        async def commit(self):
            raise RuntimeError("simulated commit failure")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real = manager.session_factory()
    wrapped = _ExplodingCommitSession(real)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        async with UnitOfWork(session=wrapped) as uow:
            uow.session.add(
                SourceModel(
                    name="must not persist",
                    type="rss",
                    url="http://example.com/x",
                    category="ai_tech",
                    enabled=True,
                )
            )
            await uow.commit()  # explodes; __aexit__ must NOT retry silently

    # Nothing was written: count is still zero on a fresh read session.
    from sqlalchemy import func, select

    async with manager.session() as session:
        result = await session.execute(select(func.count(SourceModel.id)))
        assert result.scalar() == 0
    await manager.engine.dispose()


@pytest.mark.asyncio
async def test_session_context_rolls_back_on_body_error(tmp_path):
    """Exception inside the session body -> rollback + re-raise (not a
    silent commit of whatever happened to flush)."""
    manager = DatabaseManager(url=f"sqlite+aiosqlite:///{tmp_path / 'sess2.db'}")
    async with manager.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    with pytest.raises(ValueError, match="boom"):
        async with manager.session() as session:
            session.add(
                SourceModel(
                    name="gone",
                    type="rss",
                    url="http://example.com/y",
                    category="ai_tech",
                    enabled=True,
                )
            )
            raise ValueError("boom")

    from sqlalchemy import func, select

    async with manager.session() as session:
        result = await session.execute(select(func.count(SourceModel.id)))
        assert result.scalar() == 0
    await manager.engine.dispose()


# --------------------------------------------------------------------------
# (b) Double-checked locking: concurrent _get_model() waits for init
# --------------------------------------------------------------------------


def test_concurrent_get_model_waits_for_initialization(monkeypatch):
    """While one thread loads the model, another must block on the init
    lock and then receive the *same* model — never a spurious None from a
    half-published `_initialized` flag."""
    import threading

    svc = EmbeddingService(use_fallback_only=False)
    entered = threading.Event()
    release = threading.Event()

    class _FakeTextEmbedding:
        def __init__(self, model_name):
            entered.set()
            release.wait(timeout=5)

    import fastembed

    monkeypatch.setattr(fastembed, "TextEmbedding", _FakeTextEmbedding)
    # Pretend the host has plenty of memory so we take the load branch.
    monkeypatch.setenv("USE_LIGHTWEIGHT_EMBEDDINGS", "false")

    results: dict[str, object] = {}

    def _load(name: str) -> None:
        results[name] = svc._get_model()

    t1 = threading.Thread(target=_load, args=("first",))
    t1.start()
    assert entered.wait(timeout=5), "first thread never started loading"

    # While the first thread is still loading, _initialized must NOT be
    # published yet — this is the regression: the flag must not precede
    # assignment of _model.
    assert svc._initialized is False

    t2 = threading.Thread(target=_load, args=("second",))
    t2.start()
    # Second thread must be blocked in _get_model (waiting), not finished.
    assert t2.is_alive()
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()

    # Both received the model (the fake returns an instance, not None).
    assert results["first"] is not None
    assert results["second"] is results["first"]
    assert svc._initialized is True
    assert svc._model is results["first"]


# --------------------------------------------------------------------------
# (c) Byte-budget backup pruning
# --------------------------------------------------------------------------


def test_backup_byte_budget_pruning_keeps_newest(tmp_path, monkeypatch):
    """With a 1 MB budget, prune_backups deletes oldest *backup*.db* files
    until under budget and always keeps the newest."""
    import os
    import time

    from ai_security_monitor.config.settings import settings

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)
    service = BackupService(backup_dir=backup_dir)

    files = []
    for i in range(5):
        p = backup_dir / f"monitor_backup_2026010{i}_000000.db"
        p.write_bytes(b"y" * (600 * 1024))  # 600 KB each; 5 x 600KB = 3MB
        files.append(p)
    now = time.time()
    for i, p in enumerate(files):  # files[4] newest ... files[0] oldest
        os.utime(p, (now - (5 - i) * 10, now - (5 - i) * 10))

    monkeypatch.setattr(settings.database, "backup_max_total_mb", 1, raising=False)

    pruned = service.prune_backups(backup_dir)

    remaining = sorted(p.name for p in backup_dir.glob("monitor_backup_*.db"))
    assert files[4].name in remaining  # newest always kept
    total = sum((backup_dir / n).stat().st_size for n in remaining)
    assert total <= 1 * 1024 * 1024
    assert len(pruned) >= 3


def test_backup_byte_budget_disabled_with_zero(tmp_path, monkeypatch):
    """backup_max_total_mb == 0 disables byte pruning (count cap still
    applies but keeps everything under the default 60)."""
    from ai_security_monitor.config.settings import settings

    backup_dir = tmp_path / "backups0"
    backup_dir.mkdir(parents=True)
    service = BackupService(backup_dir=backup_dir)
    for i in range(3):
        (backup_dir / f"monitor_backup_2026010{i}_000000.db").write_bytes(b"z" * 100)

    monkeypatch.setattr(settings.database, "backup_max_total_mb", 0, raising=False)
    pruned = service.prune_backups(backup_dir)
    assert len(list(backup_dir.glob("monitor_backup_*.db"))) == 3
    assert pruned == []


# --------------------------------------------------------------------------
# (d) toggle_importance: raw metadata_json holds real JSON booleans
# --------------------------------------------------------------------------

_VAULT_FLAG_KEYS = ("is_important", "is_saved", "is_pinned", "is_user_saved")


def _assert_vault_flags_are_json_booleans(raw: str, expected: dict[str, bool]) -> None:
    """Parse the raw stored document and assert real JSON booleans.

    ``_model_to_entity`` normalizes values on read, so only the raw
    ``metadata_json`` text can catch string-stored "true"/"false" values.
    """
    import json

    doc = json.loads(raw)
    for key in _VAULT_FLAG_KEYS:
        assert key in doc, f"{key} missing from stored metadata_json"
        value = doc[key]
        # Strict: bool, never the strings "true"/"false" or ints 1/0.
        assert isinstance(value, bool), (
            f"{key} stored as {value!r} ({type(value).__name__}), "
            "expected a real JSON boolean"
        )
        assert value is expected[key], f"{key}={value!r}, expected {expected[key]!r}"


@pytest.mark.asyncio
async def test_toggle_importance_stores_real_json_booleans(tmp_path):
    """toggle_importance must store JSON true/false (not "true"/"false"
    strings) for all four vault flags — on toggle-on, toggle-off, and the
    system path (is_user_action=False, where $.is_user_saved is preserved
    through the CASE/ELSE branch)."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import text

    manager = DatabaseManager(url=f"sqlite+aiosqlite:///{tmp_path / 'toggle.db'}")
    async with manager.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    source_id = str(uuid4())
    entry_id = uuid4()
    async with manager.write_transaction() as session:
        assert session is not None
        session.add(
            SourceModel(
                id=source_id,
                name="Toggle Source",
                type="rss",
                url="http://example.com/feed",
                category="ai_tech",
                enabled=True,
            )
        )
        session.add(
            EntryModel(
                id=str(entry_id),
                source_id=source_id,
                title="Toggle me",
                url="http://example.com/entry",
                content_hash=f"hash-{uuid4().hex[:8]}",
                summary="",
                published_at=datetime.now(UTC),
                category="ai_tech",
                extra_metadata={"is_important": False},
            )
        )

    async def _raw_metadata() -> str:
        async with manager.session() as session:
            result = await session.execute(
                text("SELECT metadata_json FROM entries WHERE id = :eid"),
                {"eid": str(entry_id)},
            )
            raw = result.scalar_one()
        assert isinstance(raw, str)
        return raw

    async def _toggle(**kwargs) -> None:
        async with manager.write_transaction() as session:
            repo_uow = UnitOfWork(session=session)
            await repo_uow.entries.toggle_importance(entry_id, **kwargs)
            await repo_uow.commit()

    # 1) System action first (is_user_action=False): flags flip on,
    #    is_user_saved stays false — exercised through the ELSE branch.
    await _toggle(is_important=True, is_user_action=False)
    _assert_vault_flags_are_json_booleans(
        await _raw_metadata(),
        {
            "is_important": True,
            "is_saved": True,
            "is_pinned": True,
            "is_user_saved": False,
        },
    )

    # 2) User toggle-on: all four flags true.
    await _toggle(is_important=True, is_user_action=True)
    _assert_vault_flags_are_json_booleans(
        await _raw_metadata(),
        {
            "is_important": True,
            "is_saved": True,
            "is_pinned": True,
            "is_user_saved": True,
        },
    )

    # 3) User toggle-off: all four flags false.
    await _toggle(is_important=False, is_user_action=True)
    _assert_vault_flags_are_json_booleans(
        await _raw_metadata(),
        {
            "is_important": False,
            "is_saved": False,
            "is_pinned": False,
            "is_user_saved": False,
        },
    )

    # 4) System toggle-off after a user save: is_user_saved must be
    #    *preserved* as a real JSON boolean true (ELSE-branch round-trip).
    await _toggle(is_important=True, is_user_action=True)
    await _toggle(is_important=False, is_user_action=False)
    _assert_vault_flags_are_json_booleans(
        await _raw_metadata(),
        {
            "is_important": False,
            "is_saved": False,
            "is_pinned": False,
            "is_user_saved": True,
        },
    )

    await manager.engine.dispose()
