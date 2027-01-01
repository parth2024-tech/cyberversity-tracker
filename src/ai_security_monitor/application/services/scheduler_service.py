"""
Application scheduler service for periodic intelligence sweeps.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any

from ai_security_monitor.application.services.monitor_service import MonitorService
from ai_security_monitor.application.services.newspaper_delivery_tracker import (
    delivery_tracker,
)
from ai_security_monitor.application.services.newspaper_service import NewspaperService
from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.logging import get_logger

logger = get_logger(__name__)

# Module-level: last sweep timestamp and count accessible to MonitorService.get_sweep_status()
_last_sweep_at: datetime | None = None
_sweep_count: int = 0
_last_backup_at: datetime | None = None
_server_started_at: datetime = datetime.now(UTC)


class SchedulerService:
    """Manages background polling loop for real-time intelligence feeds and 5-hour newspapers."""

    def __init__(
        self,
        monitor_service: MonitorService | None = None,
        newspaper_service: NewspaperService | None = None,
    ):
        self._monitor = monitor_service or MonitorService()
        self._newspaper = newspaper_service or NewspaperService()
        self._task: asyncio.Task | None = None
        self._newspaper_task: asyncio.Task | None = None
        self._backup_task: asyncio.Task | None = None
        self._running = False
        self._sweep_count = 0  # Total sweeps since service start

    async def start(self) -> None:
        """Start periodic background radar sweeps, 5-hour newspaper compiler, and automated database backups."""
        if self._running:
            return

        self._running = True
        self._task = asyncio.create_task(self._loop())
        self._newspaper_task = asyncio.create_task(self._newspaper_loop())
        self._backup_task = asyncio.create_task(self._backup_loop())
        logger.info(
            "Background radar scheduler, 5-hour newspaper compiler & auto-backup loop started"
        )

    async def stop(self) -> None:
        """Stop background sweeps, newspaper compiler, and backup tasks."""
        self._running = False
        for task in (self._task, self._newspaper_task, self._backup_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info(
            "Background radar scheduler, newspaper compiler and auto-backup stopped"
        )

    async def _loop(self) -> None:
        """Periodic sweep loop with automatic data hygiene."""
        global _last_sweep_at, _sweep_count

        # Initial warm-up wait before first sweep (3 seconds allows Uvicorn to bind cleanly)
        await asyncio.sleep(3)

        interval = max(60, settings.scheduler.fetch_interval_minutes * 60)

        while self._running:
            try:
                logger.info("Executing scheduled intelligence radar sweep...")
                results = await self._monitor.fetch_all()
                _last_sweep_at = datetime.now(UTC)
                _sweep_count += 1
                self._sweep_count = _sweep_count  # keep local copy in sync

                logger.info(
                    f"Sweep #{self._sweep_count} complete: "
                    f"{results.get('total_new', 0)} new items from "
                    f"{results.get('success', 0)}/{results.get('total_sources', 0)} sources."
                )

                # Workstream B1: Background entity daily rollup aggregation
                try:
                    from ai_security_monitor.application.services.entity_rollup_service import (
                        EntityRollupService,
                    )
                    rollup_svc = EntityRollupService()
                    await rollup_svc.aggregate_daily_counts(days=3)
                    logger.info("Entity daily count rollup successfully updated after sweep.")
                except Exception as rollup_err:
                    logger.warning(f"Entity daily rollup update failed: {rollup_err}")

                # Rolling Data Retention Purge:
                # Disabled by default: data is preserved indefinitely until the user manually triggers a cleanup.
                if getattr(settings.database, "auto_purge_enabled", False):
                    try:
                        retention = settings.database.retention_days
                        purge_result = await self._monitor.purge_stale_entries(
                            older_than_days=retention
                        )
                        if purge_result.get("purged", 0) > 0:
                            logger.info(
                                f"Automatic retention hygiene: purged {purge_result['purged']} expired entries "
                                f"(retaining all intelligence strictly for {retention} days)."
                            )
                    except Exception as purge_err:
                        logger.warning(
                            f"Data hygiene retention purge failed: {purge_err}"
                        )
                else:
                    logger.debug(
                        "Automatic retention purge is disabled. Data is kept indefinitely until manually purged by user."
                    )

            except Exception as e:
                logger.error(f"Scheduler execution error: {e}")

            await asyncio.sleep(interval)

    async def _newspaper_loop(self) -> None:
        """Periodic 5-hour loop generating authentic Newspaper Intelligence Documents."""
        # Initial 10-second warm-up: ensures first edition is published quickly on server boot
        await asyncio.sleep(10)
        five_hours_seconds = 5 * 3600

        while self._running:
            try:
                logger.info(
                    "Executing scheduled 5-hour Newspaper Chronicle compilation..."
                )
                meta = await self._newspaper.generate_edition(window_hours=5)
                logger.info(
                    f"Published Newspaper Edition #{meta['edition_number']} "
                    f"({meta.get('total_stories', meta.get('total_threats', 0))} global AI stories compiled into {meta['md_path']})"
                )

                # Auto-email PDF if email delivery is enabled
                if settings.delivery.email_enabled and settings.delivery.email_to:
                    pdf_path = meta.get("pdf_path")
                    edition_num = meta["edition_number"]
                    lead_story = meta.get("lead_story", "")
                    stories_count = meta.get(
                        "total_stories", meta.get("total_threats", 0)
                    )

                    can_send, reason = delivery_tracker.should_dispatch(
                        channel="email",
                        edition_number=edition_num,
                        lead_story=lead_story,
                        min_cooldown_hours=4.0,
                    )
                    if can_send and pdf_path:
                        try:
                            from ai_security_monitor.infrastructure.delivery.base import (
                                delivery_registry,
                            )

                            email_delivery = delivery_registry.create(
                                "email",
                                {
                                    "smtp_server": settings.delivery.email_smtp_server,
                                    "smtp_port": settings.delivery.email_smtp_port,
                                    "username": settings.delivery.email_username or "",
                                    "password": settings.delivery.email_password or "",
                                    "from_email": settings.delivery.email_from
                                    or settings.delivery.email_username
                                    or "noreply@aetherguard.ai",
                                    "to_email": settings.delivery.email_to,
                                },
                            )
                            email_res = await email_delivery.send_newspaper_pdf(
                                pdf_path=pdf_path,
                                edition_number=edition_num,
                                to_email=settings.delivery.email_to,
                                lead_story=lead_story,
                                total_threats=stories_count,
                            )
                            if email_res.success:
                                delivery_tracker.record_dispatch(
                                    channel="email",
                                    edition_number=edition_num,
                                    lead_story=lead_story,
                                )
                                logger.info(
                                    f"Auto-emailed Newspaper PDF Edition #{edition_num} to {settings.delivery.email_to}"
                                )
                            else:
                                logger.warning(
                                    f"Auto-email PDF delivery notice: {email_res.error}"
                                )
                        except Exception as mail_err:
                            logger.warning(
                                f"Auto-email newspaper dispatch failed: {mail_err}"
                            )
                    else:
                        logger.info(f"Skipping scheduled Email dispatch: {reason}")

                # Auto-dispatch PDF to Telegram if configured
                tg_token = settings.delivery.telegram_bot_token
                tg_chat = settings.delivery.telegram_chat_id
                if settings.delivery.telegram_enabled and tg_token and tg_chat:
                    pdf_path = meta.get("pdf_path")
                    edition_num = meta["edition_number"]
                    lead_story = meta.get("lead_story", "")
                    stories_count = meta.get(
                        "total_stories", meta.get("total_threats", 0)
                    )

                    can_send, reason = delivery_tracker.should_dispatch(
                        channel="telegram",
                        edition_number=edition_num,
                        lead_story=lead_story,
                        min_cooldown_hours=4.0,
                    )
                    if can_send and pdf_path:
                        try:
                            from ai_security_monitor.infrastructure.delivery.base import (
                                delivery_registry,
                            )

                            tg_delivery = delivery_registry.create(
                                "telegram",
                                {
                                    "bot_token": tg_token,
                                    "chat_id": tg_chat,
                                },
                            )
                            tg_res = await tg_delivery.send_newspaper_document(
                                pdf_path=pdf_path,
                                edition_number=edition_num,
                                lead_story=lead_story,
                                total_threats=stories_count,
                            )
                            if tg_res.success:
                                delivery_tracker.record_dispatch(
                                    channel="telegram",
                                    edition_number=edition_num,
                                    lead_story=lead_story,
                                )
                                logger.info(
                                    f"Auto-delivered Newspaper PDF Edition #{edition_num} to Telegram chat {tg_chat}"
                                )
                            else:
                                logger.warning(
                                    f"Telegram PDF delivery notice: {tg_res.error}"
                                )
                        except Exception as tg_err:
                            logger.warning(
                                f"Auto-telegram newspaper dispatch failed: {tg_err}"
                            )
                    else:
                        logger.info(f"Skipping scheduled Telegram dispatch: {reason}")
            except Exception as e:
                logger.error(f"Error in 5-hour newspaper compilation loop: {e}")

            await asyncio.sleep(five_hours_seconds)

    async def _backup_loop(self) -> None:
        """Automated SQLite database backup loop with age encryption, offsite S3/R2 push and missed-run alerting."""
        import html
        import os
        from pathlib import Path

        from ai_security_monitor.application.services.backup_service import (
            BackupService,
        )
        from ai_security_monitor.core.diagnostics import diagnostics

        global _last_backup_at

        # Initial delay before first backup to let server start cleanly
        await asyncio.sleep(120)
        interval = getattr(settings.database, "backup_interval_hours", 12) * 3600

        while self._running:
            try:
                # Run FTS segment optimization and incremental vacuum before snapshot
                try:
                    from ai_security_monitor.infrastructure.database.connection import (
                        db_manager,
                    )

                    await db_manager.maintain_fts_and_storage()
                except Exception as maint_err:
                    logger.warning(
                        f"Storage maintenance before backup warning: {maint_err}"
                    )

                pub_key = settings.backup.age_public_key or os.environ.get("BACKUP_AGE_PUBLIC_KEY")
                if pub_key:
                    service = BackupService(public_key=pub_key)
                    upload_remote = bool(settings.backup.s3_bucket_name)
                    result = await service.create_backup(upload_remote=upload_remote, record_in_db=True)
                    _last_backup_at = datetime.now(UTC)

                    size_kb = result.encrypted_size_bytes / 1024.0
                    diagnostics.record_backup_completed(
                        filename=result.filename,
                        size_kb=size_kb,
                        retained_count=7,
                    )
                    logger.info(
                        "Automated encrypted backup cycle completed",
                        filename=result.filename,
                        encrypted_kb=round(size_kb, 1),
                        uploaded_remote=result.uploaded_to_remote,
                    )
                else:
                    # Fallback unencrypted backup if age public key not yet provisioned by human
                    db_url = settings.database.url
                    db_path_str = (
                        db_url.replace("sqlite+aiosqlite:///", "")
                        .replace("sqlite:///", "")
                        .split("?")[0]
                    )
                    db_file = Path(db_path_str)
                    if db_file.exists() and db_file.is_file():
                        backup_dir = db_file.parent / "backups"
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
                        dest_file = backup_dir / f"monitor_backup_{timestamp}.db"

                        def _safe_sqlite_backup(src_p: Path, dst_p: Path) -> None:
                            import sqlite3

                            with sqlite3.connect(str(src_p), timeout=30.0) as src_conn:
                                with sqlite3.connect(str(dst_p), timeout=30.0) as dst_conn:
                                    src_conn.backup(dst_conn)

                        await asyncio.to_thread(_safe_sqlite_backup, db_file, dest_file)
                        _last_backup_at = datetime.now(UTC)
                        size_kb = dest_file.stat().st_size / 1024.0
                        logger.info(
                            f"Automated SQLite backup created (unencrypted fallback): {dest_file.name} "
                            f"({size_kb:.1f} KB). Notice: configure BACKUP_AGE_PUBLIC_KEY for zero-knowledge encryption."
                        )

                        # Retain rolling unencrypted backups via the shared
                        # pruner (count cap + byte budget); the encrypted
                        # path prunes inside create_backup().
                        from ai_security_monitor.application.services.backup_service import (
                            BackupService,
                        )

                        pruned = BackupService(backup_dir=backup_dir).prune_backups()
                        if pruned:
                            logger.info(
                                "Pruned %d over-retention unencrypted backups",
                                len(pruned),
                            )
            except asyncio.CancelledError:
                break
            except Exception as backup_err:
                logger.error("Automated database backup failed", error=str(backup_err))
                # Dispatch immediate operator failure alert via Telegram
                if getattr(settings.delivery, "telegram_enabled", False):
                    try:
                        from ai_security_monitor.infrastructure.delivery.telegram_delivery import (
                            TelegramDelivery,
                        )

                        tg = TelegramDelivery({
                            "bot_token": settings.delivery.telegram_bot_token or "",
                            "chat_id": settings.delivery.telegram_chat_id or "",
                        })
                        await tg.send_message(
                            f"🚨 <b>AETHERGUARD BACKUP FAILED</b>\n\n"
                            f"Automated scheduled backup encountered an error:\n"
                            f"<code>{html.escape(str(backup_err))}</code>\n\n"
                            f"Time: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
                            f"Immediate operator inspection advised."
                        )
                    except Exception as tg_err:
                        logger.warning("Failed to dispatch backup failure alert to Telegram", error=str(tg_err))

            await asyncio.sleep(interval)

    @classmethod
    def get_backup_status(cls) -> dict[str, Any]:
        """Telemetry on background backup health and freshness."""
        global _last_backup_at
        interval_hours = getattr(settings.database, "backup_interval_hours", 12)
        is_overdue = False
        if _last_backup_at:
            age_hours = (datetime.now(UTC) - _last_backup_at).total_seconds() / 3600.0
            if age_hours > (interval_hours * 1.5):
                is_overdue = True
        return {
            "last_backup_at": _last_backup_at.isoformat() if _last_backup_at else None,
            "interval_hours": interval_hours,
            "is_overdue": is_overdue,
            "age_encryption_enabled": bool(
                settings.backup.age_public_key or os.environ.get("BACKUP_AGE_PUBLIC_KEY")
            ),
            "remote_s3_enabled": bool(settings.backup.s3_bucket_name),
        }
