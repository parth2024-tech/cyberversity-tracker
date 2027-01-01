"""
Application monitor service - orchestrates fetching, analyzing, and dispatching.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from ai_security_monitor.config.settings import settings
from ai_security_monitor.config.sources import (
    load_retired_sources_from_yaml,
    load_sources_from_yaml,
)
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.domain.entities import (
    Analysis,
    AnalysisModel,
    Category,
    Entry,
    FetchLog,
    FetchStatus,
    Source,
    SourceType,
)
from ai_security_monitor.domain.exceptions import DuplicateEntryError
from ai_security_monitor.infrastructure.analyzers.base import analyzer_registry
from ai_security_monitor.infrastructure.database.unit_of_work import (
    SqlAlchemyUnitOfWork,
)
from ai_security_monitor.infrastructure.fetchers.base import fetcher_registry

logger = get_logger(__name__)

_consecutive_failures: dict[str, int] = {}


async def send_source_failure_alert(
    source_name: str, count: int, error_msg: str | None = None
) -> bool:
    """Send alert via Telegram when an intelligence source fails consecutive sweeps."""
    try:
        tg_token = (
            getattr(settings.delivery, "telegram_bot_token", None)
            or getattr(settings, "telegram_bot_token", None)
            or os.getenv("TELEGRAM_BOT_TOKEN")
        )
        tg_chat = (
            getattr(settings.delivery, "telegram_chat_id", None)
            or getattr(settings, "telegram_chat_id", None)
            or os.getenv("TELEGRAM_CHAT_ID")
        )
        if not tg_token or not tg_chat:
            return False

        err_snippet = (
            f"\n<b>Error:</b> <code>{error_msg[:200]}</code>" if error_msg else ""
        )
        text = (
            f"⚠️ <b>AETHERGUARD SOURCE HEALTH ALERT</b>\n\n"
            f"Source: <b>{source_name}</b>\n"
            f"Status: Failed <b>{count}</b> consecutive fetch sweeps{err_snippet}\n\n"
            f"<i>Timestamp: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}</i>"
        )
        import httpx

        async with httpx.AsyncClient(
            timeout=10.0, trust_env=False, follow_redirects=False
        ) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={
                    "chat_id": tg_chat,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
        if resp.status_code == 200:
            from ai_security_monitor.core.diagnostics import diagnostics

            diagnostics.record_failure_alert(source_name, count)
            return True
        return False
    except Exception as e:
        logger.warning(f"Failed to dispatch Telegram consecutive failure alert: {e}")
        return False


class MonitorService:
    """Core application service managing the intelligence lifecycle."""

    def __init__(self, uow_factory: Callable[[], SqlAlchemyUnitOfWork] | None = None):
        # Write transactions by default (BEGIN IMMEDIATE): ingestion,
        # telemetry update, purge/restore/delete all read-then-write and
        # must serialize under busy_timeout against concurrent triage.
        # Pure-read call sites still go through this factory (correctness
        # of injection matters more than the BEGIN mode for reads).
        self._uow_factory = uow_factory or (lambda: SqlAlchemyUnitOfWork(write=True))
        self._broadcast_callback: Callable[[dict], None] | None = None
        self._ingest_queue: asyncio.Queue[tuple[Entry, Source]] = asyncio.Queue()

    async def publish_raw_entry(self, entry: Entry, source: Source) -> None:
        """Publish raw ingested entry into the internal event-driven ingestion bus."""
        await self._ingest_queue.put((entry, source))

    def set_broadcast_callback(self, cb: Callable[[dict], None]) -> None:
        """Set WebSocket broadcast callback."""
        self._broadcast_callback = cb

    def _broadcast(self, msg: dict) -> None:
        """Broadcast event to WebSocket clients via callback or manager fallback."""
        if self._broadcast_callback:
            try:
                self._broadcast_callback(msg)
                return
            except Exception as ws_err:
                logger.warning(f"WebSocket broadcast error: {ws_err}")
        try:
            from ai_security_monitor.presentation.api.websocket.manager import (
                manager as _ws_manager,
            )

            try:
                loop = asyncio.get_running_loop()
                if loop.is_running():
                    asyncio.create_task(_ws_manager.broadcast(msg))
            except RuntimeError:
                pass
        except Exception:
            pass

    async def init_sources(self, config_path: str | None = None) -> int:
        """Initialize sources from YAML config into the database and reconcile orphaned YAML sources."""
        sources_cfg = load_sources_from_yaml(config_path)
        count = 0
        deactivated_count = 0

        async with self._uow_factory() as uow:
            # Load all current sources from the database for stable URL/name resolution
            all_db_sources = await uow.sources.list(enabled_only=False)
            db_by_name = {s.name.strip().lower(): s for s in all_db_sources}
            db_by_url = {
                s.url.strip().lower(): s
                for s in all_db_sources
                if s.url and s.url.strip()
            }

            yaml_names: set[str] = set()
            yaml_urls: set[str] = set()

            for s_cfg in sources_cfg:
                cfg_name_key = s_cfg.name.strip().lower()
                cfg_url_key = s_cfg.url.strip().lower() if s_cfg.url else ""
                yaml_names.add(cfg_name_key)
                if cfg_url_key:
                    yaml_urls.add(cfg_url_key)

                # Match by stable name first, then fall back to stable URL (handles renames cleanly)
                existing = db_by_name.get(cfg_name_key)
                if not existing and cfg_url_key:
                    existing = db_by_url.get(cfg_url_key)

                cfg_dict = dict(s_cfg.config or {})
                cfg_dict["region"] = getattr(s_cfg, "region", "global")
                cfg_dict["country"] = getattr(s_cfg, "country", "GLOBAL")
                cfg_dict["tier"] = getattr(s_cfg, "tier", 2.0)
                cfg_dict["origin"] = "yaml"

                if not existing:
                    new_source = Source(
                        name=s_cfg.name,
                        category=Category(s_cfg.category)
                        if isinstance(s_cfg.category, str)
                        else s_cfg.category,
                        type=SourceType(s_cfg.type)
                        if isinstance(s_cfg.type, str)
                        else s_cfg.type,
                        url=s_cfg.url or "",
                        query=s_cfg.query,
                        rate_limit_seconds=s_cfg.rate_limit_seconds,
                        enabled=s_cfg.enabled,
                        tier=getattr(s_cfg, "tier", 2.0),
                        config=cfg_dict,
                    )
                    await uow.sources.add(new_source)
                    db_by_name[cfg_name_key] = new_source
                    if cfg_url_key:
                        db_by_url[cfg_url_key] = new_source
                    count += 1
                else:
                    changed = False
                    # Update name if matched by URL (rename reconciliation)
                    if existing.name != s_cfg.name:
                        existing.name = s_cfg.name
                        changed = True
                    if s_cfg.url and existing.url != s_cfg.url:
                        existing.url = s_cfg.url
                        changed = True
                    if s_cfg.category and existing.category.value != s_cfg.category:
                        existing.category = (
                            Category(s_cfg.category)
                            if isinstance(s_cfg.category, str)
                            else s_cfg.category
                        )
                        changed = True
                    if s_cfg.type and existing.type.value != s_cfg.type:
                        existing.type = (
                            SourceType(s_cfg.type)
                            if isinstance(s_cfg.type, str)
                            else s_cfg.type
                        )
                        changed = True
                    if (
                        s_cfg.rate_limit_seconds
                        and existing.rate_limit_seconds != s_cfg.rate_limit_seconds
                    ):
                        existing.rate_limit_seconds = s_cfg.rate_limit_seconds
                        changed = True
                    if s_cfg.query and existing.query != s_cfg.query:
                        existing.query = s_cfg.query
                        changed = True
                    if existing.enabled != s_cfg.enabled:
                        existing.enabled = s_cfg.enabled
                        changed = True
                    # Fully synchronize config dictionary including frequency and filter_mode
                    new_cfg = dict(s_cfg.config or {})
                    since_val = getattr(s_cfg, "since", None)
                    if since_val:
                        new_cfg["frequency"] = str(since_val)
                    new_cfg["region"] = getattr(s_cfg, "region", "global")
                    new_cfg["country"] = getattr(s_cfg, "country", "GLOBAL")
                    new_cfg["tier"] = getattr(s_cfg, "tier", 2.0)
                    new_cfg["origin"] = "yaml"
                    if existing.config != new_cfg:
                        existing.config = {**(existing.config or {}), **new_cfg}
                        existing.tier = getattr(s_cfg, "tier", 2.0)
                        changed = True
                    if changed:
                        await uow.sources.update(existing)
                        count += 1

            # Phase 1: Unconditional deactivation of explicitly retired / decommissioned sources
            retired_cfg = load_retired_sources_from_yaml(config_path)
            retired_names = {
                r["name"].strip().lower()
                for r in retired_cfg
                if "name" in r and r["name"]
            }
            retired_urls = {
                r["url"].strip().lower() for r in retired_cfg if "url" in r and r["url"]
            }

            for db_s in all_db_sources:
                db_name_key = db_s.name.strip().lower()
                db_url_key = db_s.url.strip().lower() if db_s.url else ""

                # Invariant: Active sources explicitly listed in sources.yaml must never be retired
                if db_name_key in yaml_names:
                    continue

                if db_s.enabled and (
                    db_name_key in retired_names
                    or (db_url_key and db_url_key in retired_urls)
                ):
                    db_s.enabled = False
                    cfg = dict(db_s.config or {})
                    cfg["origin"] = "yaml"
                    cfg["retired"] = True
                    db_s.config = cfg
                    await uow.sources.update(db_s)
                    deactivated_count += 1
                    logger.info(
                        f"Soft-deactivated explicitly retired source in DB: {db_s.name} (id={db_s.id})"
                    )

            # Phase 2: Reconciliation guardrail: only run general orphan deactivation if YAML contains sufficient sources
            # (protects against partial or corrupt YAML configs mass-disabling sources on startup)
            min_expected = 50
            if len(sources_cfg) < min_expected:
                logger.warning(
                    f"Sources config contains {len(sources_cfg)} sources (< {min_expected}). "
                    "Skipping deactivation reconciliation to protect feed catalog."
                )
            else:
                # Reconcile orphaned sources: soft-deactivate sources that are YAML-managed but missing from YAML
                for db_s in all_db_sources:
                    db_name_key = db_s.name.strip().lower()
                    db_url_key = db_s.url.strip().lower() if db_s.url else ""
                    # Safe reconciliation default: only touch sources explicitly tagged as YAML-managed.
                    # Untagged legacy sources and user-created sources are preserved untouched.
                    origin_val = (db_s.config or {}).get("origin")
                    is_yaml_managed = origin_val == "yaml"
                    if is_yaml_managed and db_s.enabled:
                        if db_name_key not in yaml_names and (
                            not db_url_key or db_url_key not in yaml_urls
                        ):
                            db_s.enabled = False
                            await uow.sources.update(db_s)
                            deactivated_count += 1
                            logger.info(
                                f"Soft-deactivated orphaned YAML source in DB: {db_s.name} (id={db_s.id})"
                            )

            # Seed canonical entities and aliases for native document intelligence
            try:
                from ai_security_monitor.application.services.native_document_ingestion_service import (
                    native_document_ingestion_service,
                )

                await native_document_ingestion_service.seed_canonical_entities(uow.session)
            except Exception as seed_err:
                logger.debug(f"Canonical entity seeding notice: {seed_err}")

            await uow.commit()

        if deactivated_count > 0:
            logger.info(
                f"Reconciled sources: {count} updated/added, {deactivated_count} orphaned sources soft-deactivated"
            )
        else:
            logger.info(f"Initialized {count} sources from configuration")
        return count

    async def fetch_source(self, source: Source) -> FetchLog:
        """Fetch intelligence from a single source and analyze newly ingested entries."""
        start_time = datetime.now(UTC)
        new_entries_count = 0
        entries_total = 0
        status = FetchStatus.SUCCESS
        error_msg = None

        logger.info(f"Fetching from {source.name} ({source.type.value})")

        try:
            # Query stored entries count to guard against ETag lockout (Defect Ledger D3)
            try:
                async with self._uow_factory() as uow:
                    if hasattr(uow.entries, "count_by_source"):
                        stored_count = await uow.entries.count_by_source(source.id)
                        if source.config is None:
                            source.config = {}
                        source.config["stored_entries_count"] = stored_count
            except Exception as cnt_err:
                logger.debug(f"Unable to query source entry count: {cnt_err}")

            fetcher_cls = fetcher_registry.get(source.type.value)
            fetcher = fetcher_cls(source)
            fetch_result = await fetcher.fetch()
            entries_total = fetch_result.entries_total

            if fetch_result.status != FetchStatus.SUCCESS:
                status = fetch_result.status
                error_msg = fetch_result.error_message

            analyzer = analyzer_registry.create(settings.analyzer.default_model)
            blast_engine = analyzer_registry.create("blast_radius")

            # 1. Batch Deduplication: pre-fetch existing hashes in single query
            candidate_hashes = [
                e.content_hash for e in fetch_result.entries if e.content_hash
            ]
            existing_hashes: set[str] = set()
            if candidate_hashes:
                async with self._uow_factory() as uow:
                    existing_hashes = await uow.entries.get_existing_hashes(
                        candidate_hashes
                    )

            new_raw_entries = [
                e for e in fetch_result.entries if e.content_hash not in existing_hashes
            ]

            # Ingestion Freshness Guard: Skip historical archive dumps from feeds (> max_ingest_age_days, max 14d)
            from ai_security_monitor.application.services.ingestion_trust_service import (
                effective_published_at as compute_effective_published_at,
            )
            from ai_security_monitor.application.services.ingestion_trust_service import (
                ingestion_trust_service,
            )

            max_age_days = getattr(settings.database, "max_ingest_age_days", 14)
            if max_age_days and max_age_days > 0:
                cutoff_ingest = datetime.now(UTC) - timedelta(days=max_age_days)
                fresh_entries = []
                for e in new_raw_entries:
                    eff_pub = compute_effective_published_at(
                        e.published_at, e.first_seen_at
                    )
                    e.metadata = dict(e.metadata or {})
                    e.metadata["effective_published_at"] = eff_pub.isoformat()
                    if eff_pub < cutoff_ingest:
                        logger.debug(
                            f"Skipping historical entry '{e.title}' effective_published_at={eff_pub} (> {max_age_days}d ago)"
                        )
                        continue
                    fresh_entries.append(e)
                new_raw_entries = fresh_entries

            # Cross-Source Deduplication & Story Clustering
            from ai_security_monitor.application.services.deduplication_service import (
                deduplication_service,
            )

            clustered_entries: list[Entry] = []
            for candidate in new_raw_entries:
                proc_entry, story, _ = deduplication_service.process_candidate(
                    candidate, source_name=source.name
                )
                proc_entry.metadata = dict(proc_entry.metadata or {})
                proc_entry.metadata["story_confidence"] = story.confidence_score
                proc_entry.metadata["corroborating_sources"] = list(story.sources)
                proc_entry.metadata["story_id"] = str(story.id)
                clustered_entries.append(proc_entry)
            new_raw_entries = clustered_entries

            # 2. In-Memory Enrichment & Analysis (OUTSIDE write transaction)
            prepared_items: list[tuple[Entry, Analysis, bool, str, bool]] = []
            is_chinese_source = (
                source.config.get("spoken_language_code") == "zh"
                or source.config.get("region") == "china"
                or source.config.get("country") in ("CN", "HK")
                or source.config.get("language") in ("zh", "zh-CN", "zh-TW")
            )
            is_english_source = not is_chinese_source and (
                source.type.value in ("arxiv", "hackernews")
                or (
                    source.type.value == "github_trending"
                    and source.config.get("spoken_language_code") != "zh"
                    and source.config.get("region") != "china"
                )
                or source.config.get("country")
                in (
                    "US",
                    "GB",
                    "CA",
                    "AU",
                    "IE",
                    "IN",
                    "SG",
                    "GLOBAL",
                    "EU",
                )
                or source.config.get("language") == "en"
            )

            from ai_security_monitor.application.services.china_repo_intelligence import (
                china_repo_intelligence,
            )
            from ai_security_monitor.application.services.translation_service import (
                translation_service,
            )

            # Pre-Translation Community Noise Gate: Discard generic tutorials (入门教程, 面试题, 环境安装)
            # from tier_3_community / developer_community sources at zero translation and embedding cost.
            is_community_source = (
                source.config.get("china_category") == "developer_community"
                or source.config.get("trust_tier") == "tier_3_community"
                or any(
                    k in (source.name or "").lower()
                    for k in (
                        "csdn",
                        "juejin",
                        "cnblogs",
                        "segmentfault",
                        "v2ex",
                        "oschina",
                    )
                )
            )

            if is_chinese_source and is_community_source:
                filtered_entries: list[Entry] = []
                for entry in new_raw_entries:
                    if china_repo_intelligence.is_community_noise(
                        entry.title or "", entry.summary or ""
                    ):
                        logger.debug(
                            f"Pre-translation noise gate: Discarding generic tutorial {entry.title!r} from {source.name!r} at zero cost"
                        )
                        continue
                    filtered_entries.append(entry)
                new_raw_entries = filtered_entries

            for entry in new_raw_entries:
                if (
                    not is_english_source
                    or translation_service.has_foreign_text(entry.title)
                    or translation_service.has_foreign_text(entry.summary)
                ):
                    try:
                        await translation_service.translate_entry_async(entry)
                    except Exception as trans_e:
                        logger.debug(f"Translation skipped: {trans_e}")
                entry.metadata = entry.metadata or {}
                entry.metadata["region"] = source.config.get("region", "global")
                entry.metadata["country"] = source.config.get("country", "GLOBAL")
                default_prov = (
                    "model_release"
                    if source.category == Category.AI_MODELS
                    else "trending_repo"
                    if source.category == Category.GITHUB_TRENDING
                    else "ai_research"
                    if source.category == Category.AI_RESEARCH
                    else "developer_infra"
                    if source.category == Category.CYBER_TOOLS
                    else "ai_ecosystem"
                )
                entry.metadata["provenance_type"] = source.config.get(
                    "provenance_type", default_prov
                )

                # Heuristic & blast radius analysis
                analysis_res = await analyzer.analyze(entry)
                blast_res = await blast_engine.analyze(entry)

                import re

                has_cve = bool(
                    re.search(
                        r"\bcve-\d{4}-\d{4,}\b",
                        f"{entry.title} {entry.summary}".lower(),
                    )
                )
                is_security_cat = entry.category in (
                    Category.VULNERABILITIES,
                    Category.CYBERSECURITY,
                    Category.EXPLOITS_TRICKS,
                )
                is_ai_innovation = not has_cve and not is_security_cat

                if is_ai_innovation:
                    combined_ecosystem = sorted(
                        set(
                            (analysis_res.affected_ecosystem or [])
                            + (blast_res.affected_ecosystem or [])
                        )
                    )
                    analysis = Analysis(
                        entry_id=entry.id,
                        attack_vector=analysis_res.attack_vector
                        or blast_res.attack_vector
                        or "AI Architecture Specification",
                        risk_assessment=analysis_res.risk_assessment
                        or blast_res.risk_assessment
                        or "Production Capability & Performance",
                        mitigation=analysis_res.mitigation
                        or blast_res.mitigation
                        or "Integration & Deployment Guide",
                        threat_velocity=analysis_res.threat_velocity,
                        severity_index=analysis_res.severity_index,
                        blast_radius_score=0,
                        affected_ecosystem=combined_ecosystem,
                        is_pre_cve_warning=False,
                        attack_archetype=analysis_res.attack_archetype
                        or blast_res.attack_archetype
                        or "AI Ecosystem Development",
                        weaponization_potential=analysis_res.weaponization_potential
                        or "Production Ready",
                        mitre_attack_id=None,
                        mitre_technique=None,
                        model=AnalysisModel.HEURISTIC,
                    )
                else:
                    analysis = Analysis(
                        entry_id=entry.id,
                        attack_vector=analysis_res.attack_vector or "Standard vector",
                        risk_assessment=analysis_res.risk_assessment or "Standard risk",
                        mitigation=analysis_res.mitigation or "Standard patch",
                        threat_velocity=analysis_res.threat_velocity,
                        severity_index=analysis_res.severity_index,
                        blast_radius_score=blast_res.blast_radius_score,
                        affected_ecosystem=blast_res.affected_ecosystem or [],
                        is_pre_cve_warning=blast_res.is_pre_cve_warning,
                        attack_archetype=blast_res.attack_archetype,
                        weaponization_potential=analysis_res.weaponization_potential
                        or blast_res.weaponization_potential,
                        mitre_attack_id=analysis_res.mitre_attack_id,
                        mitre_technique=analysis_res.mitre_technique,
                        model=AnalysisModel.HEURISTIC,
                    )

                title_lower = (entry.title or "").lower()
                cat_val = (
                    entry.category.value
                    if hasattr(entry.category, "value")
                    else str(entry.category)
                )
                # ── Landmark AI event detection ─────────────────────────────────────────
                # Multi-signal detection: frontier labs, flagship models, reasoning
                # architectures, inference infra milestones, and open-source releases.
                landmark_any_lower = (
                    # Frontier labs
                    "deepseek",
                    "anthropic",
                    "openai",
                    "google deepmind",
                    "xai",
                    "mistral ai",
                    # Flagship model series
                    "gpt-5",
                    "gpt-4",
                    "o1",
                    "o3",
                    "claude",
                    "gemini",
                    "gemma",
                    "grok",
                    "llama",
                    "llama-3",
                    "llama3",
                    "qwen",
                    "r1",
                    "deepseek-r1",
                    "deepseek-v3",
                    "kimi",
                    "moonshot",
                    "internlm",
                    "phi-",
                    "falcon",
                    # Inference infrastructure
                    "vllm",
                    "sglang",
                    "llama.cpp",
                    "ollama",
                    "tensorrt-llm",
                    "nvidia nim",
                    "mlx",
                    # Reasoning / test-time compute
                    "reasoning",
                    "reasoner",
                    "chain-of-thought",
                    "test-time compute",
                    "inference-time scaling",
                    "extended thinking",
                    "long thinking",
                    # Research milestones
                    "breakthrough",
                    "frontier",
                    "sota",
                    "state-of-the-art",
                    "human-level",
                    # AI hardware
                    "nvidia h100",
                    "nvidia h200",
                    "gb200",
                    "blackwell",
                    "amd mi300",
                    # Agentic frameworks
                    "autogen",
                    "crewai",
                    "langgraph",
                    # Open-source milestones
                    "open weights",
                    "weights released",
                    "open-source release",
                )
                landmark_ai_model_signals = (
                    "release",
                    "weights",
                    "checkpoint",
                    "model",
                    "moe",
                    "mixture",
                    "parameters",
                    "billion",
                    "trillion",
                    "preview",
                    "launch",
                    "announce",
                    "available",
                    "access",
                    "download",
                )
                landmark_github_signals = (
                    "trending",
                    "record",
                    "milestone",
                    "new release",
                    "major release",
                    "v1.0",
                    "v2.0",
                    "v3.0",
                )
                is_landmark = (
                    analysis.threat_velocity >= 82
                    or any(k in title_lower for k in landmark_any_lower)
                    or (
                        cat_val == "ai_models"
                        and any(k in title_lower for k in landmark_ai_model_signals)
                    )
                    or (
                        cat_val == "github_trending"
                        and any(k in title_lower for k in landmark_github_signals)
                    )
                    or (cat_val == "ai_research" and analysis.threat_velocity >= 72)
                )
                if is_landmark:
                    entry.metadata["is_important"] = True
                    # Richer 7-category importance reason classification
                    if any(
                        k in title_lower
                        for k in (
                            "reasoning",
                            "r1",
                            "o1",
                            "o3",
                            "chain-of-thought",
                            "test-time compute",
                            "extended thinking",
                        )
                    ):
                        importance_reason = (
                            "Frontier Reasoning Architecture & Test-Time Compute"
                        )
                    elif any(
                        k in title_lower
                        for k in (
                            "vllm",
                            "sglang",
                            "llama.cpp",
                            "tensorrt",
                            "nim",
                            "serving",
                            "runtime",
                            "engine",
                            "inference",
                        )
                    ):
                        importance_reason = (
                            "Critical AI Inference Infrastructure Milestone"
                        )
                    elif any(
                        k in title_lower
                        for k in (
                            "open weights",
                            "weights released",
                            "open-source release",
                            "checkpoint",
                        )
                    ):
                        importance_reason = "Major Open-Source Model Weights Release"
                    elif cat_val == "ai_models":
                        importance_reason = "Frontier Foundation Model Launch"
                    elif cat_val == "ai_research":
                        importance_reason = "High-Impact Academic Research Breakthrough"
                    elif cat_val == "github_trending":
                        importance_reason = "Rapidly Trending AI Developer Repository"
                    elif any(
                        k in title_lower
                        for k in (
                            "hardware",
                            "chip",
                            "silicon",
                            "gpu",
                            "npu",
                            "blackwell",
                            "mi300",
                        )
                    ):
                        importance_reason = "AI Hardware & Accelerator Milestone"
                    else:
                        importance_reason = "High-Impact AI Ecosystem Development"
                    entry.metadata["importance_reason"] = importance_reason

                prepared_items.append(
                    (entry, analysis, is_landmark, cat_val, is_ai_innovation)
                )

            # 3. Atomic Database Commit (Very short transaction holding write lock)
            pending_broadcasts: list[dict] = []
            pending_triage_entries: list[tuple[UUID, Entry]] = []
            pending_telegram_alerts: list[tuple[Entry, Analysis]] = []

            if prepared_items and settings.analyzer.autonomous_triage_enabled:
                try:
                    from ai_security_monitor.application.services.vault_feedback_service import (
                        vault_feedback_service,
                    )

                    await vault_feedback_service.refresh_profile()
                except Exception:
                    pass

            touched_cluster_ids: set[str] = set()
            async with self._uow_factory() as uow:
                for (
                    entry,
                    analysis,
                    is_landmark,
                    cat_name,
                    is_ai_innovation,
                ) in prepared_items:
                    try:
                        added_entry = await uow.entries.add(entry)
                        analysis.entry_id = added_entry.id
                        await uow.analyses.add(analysis)
                        added_entry.analysis = analysis
                        new_entries_count += 1

                        # Phase 3 Shadow-Mode Anti-Spam & Corroboration Telemetry (ZERO drops)
                        try:
                            trust_eval = ingestion_trust_service.evaluate_entry(
                                added_entry, source
                            )
                            await ingestion_trust_service.upsert_audit(
                                uow.session, trust_eval
                            )
                            added_entry.metadata = dict(added_entry.metadata or {})
                            added_entry.metadata["corroboration_status"] = (
                                trust_eval.corroboration_status
                            )
                            added_entry.metadata["independent_publisher_count"] = (
                                trust_eval.independent_publisher_count
                            )
                            added_entry.metadata["trust_status"] = (
                                trust_eval.shadow_action
                            )
                            sid_str = str(added_entry.metadata.get("story_id") or "")
                            if sid_str:
                                touched_cluster_ids.add(sid_str)
                        except Exception as trust_err:
                            logger.debug(
                                f"Shadow trust telemetry notice (non-blocking): {trust_err}"
                            )

                        # Ingest native document into multilingual event architecture
                        try:
                            from ai_security_monitor.application.services.native_document_ingestion_service import (
                                native_document_ingestion_service,
                            )

                            await native_document_ingestion_service.ingest_entry(
                                uow.session, entry=added_entry, source_id=source.id
                            )
                        except Exception as doc_err:
                            logger.debug(f"Native document ingestion notice: {doc_err}")

                        # Buffer WebSocket payload
                        pending_broadcasts.append(
                            {
                                "type": "new_entry",
                                "data": {
                                    "id": str(added_entry.id),
                                    "title": added_entry.title,
                                    "url": added_entry.url,
                                    "summary": added_entry.summary,
                                    "category": added_entry.category.value
                                    if hasattr(added_entry.category, "value")
                                    else str(added_entry.category),
                                    "source_name": source.name,
                                    "region": source.config.get("region", "global"),
                                    "country": source.config.get("country", "GLOBAL"),
                                    "published_at": added_entry.published_at.isoformat(),
                                    "tags": added_entry.tags,
                                    "analysis": {
                                        "threat_velocity": analysis.threat_velocity,
                                        "severity_index": analysis.severity_index,
                                        "blast_radius_score": analysis.blast_radius_score,
                                        "affected_ecosystem": analysis.affected_ecosystem,
                                        "is_pre_cve_warning": analysis.is_pre_cve_warning,
                                        "attack_archetype": analysis.attack_archetype,
                                        "weaponization_potential": analysis.weaponization_potential,
                                        "mitre_attack_id": analysis.mitre_attack_id,
                                        "mitre_technique": analysis.mitre_technique,
                                        "attack_vector": analysis.attack_vector,
                                        "risk_assessment": analysis.risk_assessment,
                                        "mitigation": analysis.mitigation,
                                    },
                                },
                            }
                        )

                        # Auto-triage qualification using pluggable ScoringPipeline
                        if settings.analyzer.autonomous_triage_enabled:
                            from ai_security_monitor.application.services.triage_scoring_pipeline import (
                                scoring_pipeline,
                            )

                            score_res = scoring_pipeline.score(
                                added_entry,
                                context={"source_type": source.type.value},
                            )
                            added_entry.metadata = dict(added_entry.metadata or {})
                            added_entry.metadata["triage_score"] = (
                                score_res.composite_score
                            )
                            added_entry.metadata["triage_explanation"] = (
                                score_res.explanation
                            )
                            added_entry.metadata["triage_breakdown"] = (
                                score_res.breakdown
                            )

                            should_auto_triage = (
                                is_landmark
                                or score_res.priority <= 1
                                or cat_name in ("ai_models", "ai_research")
                                or analysis.threat_velocity
                                >= settings.analyzer.triage_velocity_threshold
                            )
                            if should_auto_triage:
                                pending_triage_entries.append(
                                    (added_entry.id, added_entry)
                                )

                        # Autonomous Milestone / Emergency Broadcast
                        if (
                            analysis.threat_velocity >= 80
                            or analysis.is_pre_cve_warning
                            or is_landmark
                        ):
                            event_type = (
                                "landmark_ai_breakthrough"
                                if is_ai_innovation
                                else "emergency_threat_alert"
                            )
                            pending_broadcasts.append(
                                {
                                    "type": event_type,
                                    "data": {
                                        "id": str(added_entry.id),
                                        "title": added_entry.title,
                                        "url": added_entry.url,
                                        "velocity": analysis.threat_velocity,
                                        "is_pre_cve": analysis.is_pre_cve_warning,
                                        "archetype": analysis.attack_archetype,
                                        "source_name": source.name,
                                        "category": cat_name,
                                    },
                                }
                            )
                            pending_telegram_alerts.append((added_entry, analysis))

                    except (DuplicateEntryError, IntegrityError):
                        continue

                # Re-evaluate corroboration across touched story clusters
                if touched_cluster_ids:
                    try:
                        await ingestion_trust_service.reevaluate_cluster_corroboration(
                            uow.session, list(touched_cluster_ids)
                        )
                    except Exception as corrob_err:
                        logger.debug(
                            f"Cluster corroboration re-evaluation notice: {corrob_err}"
                        )

                # Update source telemetry
                source.last_fetched_at = datetime.now(UTC)
                source.last_status = status
                source.last_entries_new = new_entries_count
                await uow.sources.update(source)
                await uow.commit()

            # 4. Post-Commit Safe Broadcasting & Triage Enqueue (Guaranteed No Phantom Entries)
            for bc in pending_broadcasts:
                self._broadcast(bc)

            if pending_triage_entries:
                try:
                    from ai_security_monitor.application.services.autonomous_triage_service import (
                        get_triage_service,
                    )

                    triage_svc = get_triage_service()
                    for entry_id, ent in pending_triage_entries:
                        p = triage_svc.calculate_priority(ent)
                        await triage_svc.enqueue(entry_id, priority=p)
                except Exception as triage_err:
                    logger.warning(
                        f"Failed to auto-enqueue entry for LLM triage: {triage_err}"
                    )

            # Telegram auto-alerts (post-commit)
            for alert_entry, alert_analysis in pending_telegram_alerts:
                try:
                    tg_token = getattr(
                        settings, "telegram_bot_token", None
                    ) or os.getenv("TELEGRAM_BOT_TOKEN")
                    tg_chat = getattr(settings, "telegram_chat_id", None) or os.getenv(
                        "TELEGRAM_CHAT_ID"
                    )
                    if tg_token and tg_chat:
                        from ai_security_monitor.infrastructure.delivery.telegram_delivery import (
                            TelegramDelivery,
                        )

                        tg_delivery = TelegramDelivery(
                            {"bot_token": tg_token, "chat_id": tg_chat}
                        )
                        asyncio.create_task(
                            tg_delivery.send_alert(alert_entry, alert_analysis)
                        )
                except Exception as tg_err:
                    logger.debug(f"Telegram auto-alert error: {tg_err}")

        except Exception as e:
            logger.error(f"Error fetching from {source.name}: {e}")
            status = FetchStatus.ERROR
            error_msg = str(e)
        duration_ms = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
        from ai_security_monitor.application.services.source_health_service import (
            source_health_service,
        )

        if status == FetchStatus.SUCCESS:
            source_health_service.record_success(
                source_name=source.name,
                duration_ms=duration_ms,
                entries_new=new_entries_count,
                source_type=source.type.value,
                category=source.category.value
                if hasattr(source.category, "value")
                else str(source.category),
                region=source.config.get("region", "global"),
            )
        elif status == FetchStatus.NOT_MODIFIED:
            # HTTP 304 Not Modified is neutral: unchanged, not an error or failure
            pass
        else:
            source_health_service.record_failure(
                source_name=source.name,
                duration_ms=duration_ms,
                error_message=error_msg or "Unknown error",
                source_type=source.type.value,
                category=source.category.value
                if hasattr(source.category, "value")
                else str(source.category),
                region=source.config.get("region", "global"),
            )

        log = FetchLog(
            source_id=source.id,
            source_name=source.name,
            status=status,
            entries_new=new_entries_count,
            entries_total=entries_total,
            error_message=error_msg,
            duration_ms=duration_ms,
            fetched_at=datetime.now(UTC),
        )

        source.last_fetched_at = log.fetched_at
        source.last_status = log.status
        source.last_entries_new = log.entries_new

        async with self._uow_factory() as uow:
            try:
                await uow.sources.update(source)
            except Exception as update_err:
                logger.debug(f"Failed to update source telemetry: {update_err}")
            await uow.fetch_logs.add(log)
            await uow.commit()

        return log

    async def fetch_all(
        self, force: bool = False, max_concurrency: int | None = None
    ) -> dict:
        """Fetch intelligence from all enabled sources with priority ordering and adaptive concurrency."""
        async with self._uow_factory() as uow:
            sources = await uow.sources.list(enabled_only=True)

        if not sources:
            await self.init_sources()
            async with self._uow_factory() as uow:
                sources = await uow.sources.list(enabled_only=True)

        # Priority queue ordering: Frontier Models -> AI Research -> GitHub Trending -> AI Tools -> Global Tech
        source_priority_order = {
            Category.AI_MODELS: 1,
            Category.AI_RESEARCH: 2,
            Category.GITHUB_TRENDING: 3,
            Category.CYBER_TOOLS: 4,
            Category.AI_TECH: 5,
        }
        sources.sort(key=lambda s: (source_priority_order.get(s.category, 99), s.name))

        # Respect source-level adaptive rate limits and cooldown unless force=True
        if not force:
            now_utc = datetime.now(UTC)
            eligible_sources = []
            from ai_security_monitor.application.services.source_health_service import (
                source_health_service,
            )

            for s in sources:
                last = s.last_fetched_at
                if last:
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=UTC)
                    # Adaptive dynamic scheduling (Technique 4)
                    base_sec = s.rate_limit_seconds or settings.fetch.rate_limit_default
                    adaptive_sec = source_health_service.get_adaptive_interval(
                        s.name, fallback_seconds=base_sec
                    )
                    limit_sec = (
                        min(base_sec, adaptive_sec)
                        if s.rate_limit_seconds
                        else adaptive_sec
                    )
                    if (now_utc - last).total_seconds() < limit_sec:
                        continue
                eligible_sources.append(s)
            sources = eligible_sources

        # Resource-governed concurrency scaling with AutoscaledPool (Technique 7)
        from ai_security_monitor.infrastructure.fetchers.autoscaled_pool import (
            AutoscaledPool,
        )

        target_concurrency = (
            max_concurrency
            if max_concurrency is not None
            else settings.fetch.max_concurrency
        )
        pool = AutoscaledPool(
            max_concurrency=max(1, min(len(sources), target_concurrency))
            if sources
            else 4
        )
        total_new = 0
        success = 0
        error = 0
        lock = asyncio.Lock()

        async def _worker(src: Source) -> None:
            nonlocal total_new, success, error
            async with pool:
                try:
                    # arXiv, Reddit, and GitHub/HuggingFace trending sources require multi-step scraping
                    # and search API fallbacks. Give them 150s so they complete cleanly.
                    source_timeout = (
                        150.0
                        if src.type.value
                        in (
                            "arxiv",
                            "github_trending",
                            "huggingface_trending",
                            "twitter_x",
                            "reddit",
                        )
                        else 75.0
                    )
                    log = await asyncio.wait_for(
                        self.fetch_source(src), timeout=source_timeout
                    )
                    async with lock:
                        if log.status == FetchStatus.SUCCESS:
                            success += 1
                            total_new += log.entries_new
                            _consecutive_failures[src.name] = 0
                        else:
                            error += 1
                            failures = _consecutive_failures.get(src.name, 0) + 1
                            _consecutive_failures[src.name] = failures
                            threshold = settings.fetch.consecutive_failure_threshold
                            if failures == threshold or (
                                failures > threshold and failures % 5 == 0
                            ):
                                logger.warning(
                                    f"Source {src.name} has failed {failures} consecutive sweeps. Alerting."
                                )
                                asyncio.create_task(
                                    send_source_failure_alert(
                                        src.name, failures, log.error_message
                                    )
                                )
                except TimeoutError:
                    err_msg = f"Watchdog timeout exceeded ({source_timeout}s)"
                    async with lock:
                        error += 1
                        failures = _consecutive_failures.get(src.name, 0) + 1
                        _consecutive_failures[src.name] = failures
                        threshold = settings.fetch.consecutive_failure_threshold
                        if failures == threshold or (
                            failures > threshold and failures % 5 == 0
                        ):
                            logger.warning(
                                f"Source {src.name} has failed {failures} consecutive sweeps. Alerting."
                            )
                            asyncio.create_task(
                                send_source_failure_alert(src.name, failures, err_msg)
                            )
                    logger.warning(
                        f"Concurrent sweep timeout for {src.name}: {err_msg}"
                    )
                except Exception as e:
                    err_msg = (
                        f"{type(e).__name__}: {e}"
                        if str(e).strip()
                        else type(e).__name__
                    )
                    async with lock:
                        error += 1
                        failures = _consecutive_failures.get(src.name, 0) + 1
                        _consecutive_failures[src.name] = failures
                        threshold = settings.fetch.consecutive_failure_threshold
                        if failures == threshold or (
                            failures > threshold and failures % 5 == 0
                        ):
                            logger.warning(
                                f"Source {src.name} has failed {failures} consecutive sweeps. Alerting."
                            )
                            asyncio.create_task(
                                send_source_failure_alert(src.name, failures, err_msg)
                            )
                    logger.warning(f"Concurrent sweep error for {src.name}: {err_msg}")
                finally:
                    # Balanced cooperative yield to keep SQLite and event loop fluid for user HTTP requests
                    await asyncio.sleep(0.02)

        # Execute all sources concurrently across the worker pool
        await asyncio.gather(*[_worker(src) for src in sources], return_exceptions=True)

        # Invalidate response caches so freshly ingested entries and updated stats are immediately visible on website
        from ai_security_monitor.infrastructure.cache import response_cache

        response_cache.invalidate_prefix("entries_")
        response_cache.invalidate_prefix("sources_list_all_")
        response_cache.invalidate("sources_map")
        response_cache.invalidate("total_unfiltered_count")
        response_cache.invalidate("stats_totals")
        response_cache.invalidate("sweep_status")

        # Broadcast sweep completion and telemetry refresh to all live UI clients
        self._broadcast(
            {
                "type": "sweep_completed",
                "data": {
                    "total_sources": len(sources),
                    "success": success,
                    "error": error,
                    "total_new": total_new,
                },
            }
        )
        if total_new > 0:
            self._broadcast({"type": "feed_updated", "data": {"count": total_new}})
            self._broadcast({"type": "stats_updated", "data": {}})

        # Reclaim memory from temporary feed parsing buffers, XML trees, and HTTP payloads
        import gc

        gc.collect()

        return {
            "total_sources": len(sources),
            "success": success,
            "error": error,
            "total_new": total_new,
        }

    async def purge_stale_entries(
        self,
        older_than_days: int | None = None,
        hard_delete: bool = False,
        include_vaulted: bool = False,
        categories: list[str] | None = None,
    ) -> dict:
        """Remove entries, logs, and digests older than retention window (defaults to settings.database.retention_days = 7).

        - older_than_days: 0 means purge all active entries up to now.
        - hard_delete: If True, permanently removes matching records from SQLite disk.
        - include_vaulted: If True, overrides vault protection and purges all matching entries.
        - categories: If provided, targets only entries matching the specified categories.

        Returns a summary dict with the count of purged items.
        """
        days = (
            older_than_days
            if older_than_days is not None
            else settings.database.retention_days
        )
        async with self._uow_factory() as uow:
            purged = await uow.entries.purge_old_entries(
                older_than_days=days,
                hard_delete=hard_delete,
                include_vaulted=include_vaulted,
                categories=categories,
            )
            # Hard-delete previously soft-purged records ONLY when the user explicitly
            # requests it via hard_delete=True. Never silently wipe records automatically.
            hard_purged = 0
            if hard_delete:
                hard_purged = await uow.entries.hard_delete_purged(grace_days=0)
            purged_logs = await uow.fetch_logs.purge_old_logs(older_than_days=days)
            purged_digests = await uow.digests.purge_old_digests(older_than_days=days)
            # Defect Ledger D3: Clear stale ETag/Last-Modified validators on sources with < 3 entries
            await uow.sources.clear_stale_validators(min_entries=3)
            try:
                from sqlalchemy import text

                await uow.session.execute(text("PRAGMA optimize"))
            except Exception:
                pass
            await uow.commit()

        # Invalidate all caches after data hygiene purge
        from ai_security_monitor.infrastructure.cache import response_cache

        response_cache.clear()

        self._broadcast(
            {
                "type": "feed_updated",
                "data": {"purged": purged, "hard_delete": hard_delete},
            }
        )
        self._broadcast({"type": "stats_updated", "data": {}})

        logger.info(
            f"Data hygiene purge complete: removed {purged} entries (hard_delete={hard_delete}, include_vaulted={include_vaulted}, categories={categories}), "
            f"{purged_logs} logs, {purged_digests} digests older than {days} days"
        )
        return {
            "purged": purged,
            "purged_entries": purged,
            "hard_deleted_purged": hard_purged,
            "purged_logs": purged_logs,
            "purged_digests": purged_digests,
            "older_than_days": days,
            "hard_delete": hard_delete,
            "include_vaulted": include_vaulted,
            "categories": categories,
        }

    async def restore_purged_entries(self) -> dict:
        """Restore all soft-purged entries back to active visibility and invalidate caches."""
        async with self._uow_factory() as uow:
            restored = await uow.entries.restore_purged_entries()
            await uow.commit()

        from ai_security_monitor.infrastructure.cache import response_cache

        response_cache.clear()

        self._broadcast({"type": "feed_updated", "data": {"restored": restored}})
        self._broadcast({"type": "stats_updated", "data": {}})

        logger.info(
            f"Manual restoration complete: restored {restored} previously soft-purged entries."
        )
        return {"restored": restored, "success": True}

    async def delete_entry(self, entry_id: UUID, hard_delete: bool = True) -> bool:
        """Explicit manual deletion of a single intelligence entry."""
        async with self._uow_factory() as uow:
            deleted = await uow.entries.delete(entry_id, hard_delete=hard_delete)
            await uow.commit()

        if deleted:
            from ai_security_monitor.infrastructure.cache import response_cache

            response_cache.clear()
            self._broadcast(
                {
                    "type": "feed_updated",
                    "data": {"deleted_id": str(entry_id), "hard_delete": hard_delete},
                }
            )
            self._broadcast({"type": "stats_updated", "data": {}})
            logger.info(
                f"Explicit manual deletion: entry {entry_id} removed (hard_delete={hard_delete})"
            )
        return deleted

    async def delete_entries_batch(
        self, entry_ids: list[UUID], hard_delete: bool = True
    ) -> int:
        """Explicit manual bulk deletion of selected intelligence entries."""
        if not entry_ids:
            return 0
        async with self._uow_factory() as uow:
            count = await uow.entries.delete_entries_by_ids(
                entry_ids, hard_delete=hard_delete
            )
            await uow.commit()

        if count > 0:
            from ai_security_monitor.infrastructure.cache import response_cache

            response_cache.clear()
            self._broadcast(
                {
                    "type": "feed_updated",
                    "data": {
                        "deleted_ids": [str(eid) for eid in entry_ids],
                        "deleted_count": count,
                        "hard_delete": hard_delete,
                    },
                }
            )
            self._broadcast({"type": "stats_updated", "data": {}})
            logger.info(
                f"Explicit manual selection cleanup: {count} entries deleted (hard_delete={hard_delete})"
            )
        return count

    async def get_retention_status(
        self,
        older_than_days: int = 7,
        include_vaulted: bool = False,
        categories: list[str] | None = None,
    ) -> dict:
        """Retrieve retention policy and entry counts for manual cleanup planning."""
        async with self._uow_factory() as uow:
            counts = await uow.entries.get_retention_counts(
                older_than_days=older_than_days,
                include_vaulted=include_vaulted,
                categories=categories,
            )

        counts["auto_purge_enabled"] = getattr(
            settings.database, "auto_purge_enabled", False
        )
        counts["default_retention_days"] = settings.database.retention_days
        counts["max_ingest_age_days"] = getattr(
            settings.database, "max_ingest_age_days", 14
        )
        return counts

    async def get_sweep_status(self) -> dict:
        """Return live sweep freshness data: last sweep time, next sweep ETA, per-source freshness."""
        from ai_security_monitor.application.services.scheduler_service import (
            _last_sweep_at,
            _server_started_at,
            _sweep_count,
        )

        now = datetime.now(UTC)
        interval_minutes = settings.scheduler.fetch_interval_minutes

        def _to_utc(dt: datetime | None) -> datetime | None:
            if dt is None:
                return None
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

        sweep_at = _to_utc(_last_sweep_at)
        started_at = _to_utc(_server_started_at) or now

        last_sweep_iso = sweep_at.isoformat() if sweep_at else None
        seconds_since = int((now - sweep_at).total_seconds()) if sweep_at else None
        next_sweep_in = (
            max(0, interval_minutes * 60 - seconds_since)
            if seconds_since is not None
            else None
        )
        server_uptime_seconds = int((now - started_at).total_seconds())

        async with self._uow_factory() as uow:
            sources = await uow.sources.list(enabled_only=True)

        source_freshness = []
        for src in sources:
            last = _to_utc(src.last_fetched_at)
            age_seconds = int((now - last).total_seconds()) if last else None
            source_freshness.append(
                {
                    "name": src.name,
                    "last_fetched_at": last.isoformat() if last else None,
                    "age_seconds": age_seconds,
                    "status": src.last_status.value if src.last_status else "never",
                    "last_new": src.last_entries_new or 0,
                }
            )

        # Sort: stale sources (longest since last fetch) first
        source_freshness.sort(
            key=lambda x: (
                x["age_seconds"] if x["age_seconds"] is not None else 999999999
            ),
            reverse=True,
        )

        from ai_security_monitor.core.diagnostics import diagnostics

        return {
            "last_sweep_at": last_sweep_iso,
            "seconds_since_last_sweep": seconds_since,
            "next_sweep_in_seconds": next_sweep_in,
            "sweep_interval_minutes": interval_minutes,
            "total_sources": len(sources),
            "sweep_count": _sweep_count,
            "server_uptime_seconds": server_uptime_seconds,
            "sources": source_freshness,
            "self_healing": diagnostics.get_summary(),
        }

    async def get_stats(self) -> dict:
        """Get aggregate system metrics and stats using high-performance scalar and group-by queries."""
        from sqlalchemy import func, select, text

        from ai_security_monitor.infrastructure.database.models import (
            AnalysisModel,
            EntryModel,
            SourceModel,
            WatchlistRuleModel,
        )

        async with self._uow_factory() as uow:
            # Fast scalar count queries (single table index scans, no entity conversions)
            total_entries = (
                await uow.session.execute(
                    select(func.count(EntryModel.id)).where(
                        EntryModel.is_purged.is_(False)
                    )
                )
            ).scalar() or 0
            total_sources = (
                await uow.session.execute(
                    select(func.count(SourceModel.id)).where(
                        SourceModel.enabled.is_(True)
                    )
                )
            ).scalar() or 0
            high_velocity = (
                await uow.session.execute(
                    select(func.count(AnalysisModel.id))
                    .join(EntryModel, AnalysisModel.entry_id == EntryModel.id)
                    .where(EntryModel.is_purged.is_(False))
                    .where(AnalysisModel.threat_velocity >= 70)
                )
            ).scalar() or 0
            pre_cve_warnings = (
                await uow.session.execute(
                    select(func.count(AnalysisModel.id))
                    .join(EntryModel, AnalysisModel.entry_id == EntryModel.id)
                    .where(EntryModel.is_purged.is_(False))
                    .where(AnalysisModel.is_pre_cve_warning.is_(True))
                )
            ).scalar() or 0
            watchlist_rules = (
                await uow.session.execute(select(func.count(WatchlistRuleModel.id)))
            ).scalar() or 0

            # Single group-by query for all categories (replaces 8 sequential table scans)
            cat_stmt = (
                select(EntryModel.category, func.count(EntryModel.id))
                .where(EntryModel.is_purged.is_(False))
                .group_by(EntryModel.category)
            )
            cat_rows = (await uow.session.execute(cat_stmt)).all()
            cats = {cat.value: 0 for cat in Category} | dict(cat_rows)

            recent_logs = await uow.fetch_logs.get_recent(hours=24, limit=15)

            # Compute affected AI framework exposures from database
            framework_exposure = []
            try:
                import json

                stmt = text(
                    "SELECT affected_ecosystem, blast_radius_score "
                    "FROM entry_analysis WHERE affected_ecosystem IS NOT NULL AND affected_ecosystem != '[]' "
                    "ORDER BY id DESC LIMIT 500"
                )
                raw_rows = (await uow.session.execute(stmt)).fetchall()
                f_stats: dict[str, dict[str, float]] = {}
                for eco_json, blast in raw_rows:
                    try:
                        ecos = (
                            json.loads(eco_json)
                            if isinstance(eco_json, str)
                            else eco_json
                        )
                        if isinstance(ecos, list):
                            for e in ecos:
                                e_clean = str(e).strip()
                                if not e_clean:
                                    continue
                                if e_clean not in f_stats:
                                    f_stats[e_clean] = {"count": 0, "total_blast": 0}
                                f_stats[e_clean]["count"] += 1
                                f_stats[e_clean]["total_blast"] += blast or 0
                    except Exception:
                        pass

                for name, data in sorted(
                    f_stats.items(), key=lambda x: x[1]["count"], reverse=True
                )[:8]:
                    cnt = int(data["count"])
                    avg_b = round(data["total_blast"] / cnt, 1) if cnt > 0 else 0.0
                    if avg_b == 0.0:
                        risk_label = "HIGH ADOPTION" if cnt >= 5 else "ACTIVE"
                    else:
                        risk_label = (
                            "HIGH RISK"
                            if avg_b >= 75
                            else (
                                "ELEVATED"
                                if avg_b >= 60
                                else ("MODERATE" if avg_b >= 35 else "MONITORED")
                            )
                        )
                    framework_exposure.append(
                        {
                            "name": name,
                            "count": cnt,
                            "avg_blast": avg_b,
                            "risk_level": risk_label,
                        }
                    )
            except Exception:
                pass

            try:
                from ai_security_monitor.core.metrics import update_business_metrics

                update_business_metrics(
                    entries_by_category=cats,
                    high_vel_count=high_velocity,
                    pre_cve_count=pre_cve_warnings,
                )
            except Exception:
                pass

            return {
                "total_entries": total_entries,
                "total_sources": total_sources,
                "high_velocity_entries": high_velocity,
                "pre_cve_warnings": pre_cve_warnings,
                "watchlist_rules": watchlist_rules,
                "by_category": cats,
                "framework_exposure": framework_exposure,
                "recent_fetches": [
                    {
                        "source_name": log_item.source_name,
                        "status": log_item.status.value,
                        "entries_new": log_item.entries_new,
                        "fetched_at": log_item.fetched_at.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    for log_item in recent_logs
                ],
            }
