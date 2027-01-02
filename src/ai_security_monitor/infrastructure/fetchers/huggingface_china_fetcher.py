"""
Hugging Face Chinese Frontier AI Labs Fetcher.

Directly tracks open-weight model releases, weights, and inference checkpoints
from top Chinese AI research laboratories:
- DeepSeek AI (deepseek-ai)
- Alibaba Cloud Qwen (Qwen)
- Shanghai AI Lab (internlm)
- Tsinghua / Zhipu AI (THUDM)
- 01.AI (01-ai)
- Baichuan AI (baichuan-inc)
- Moonshot AI / Kimi (MoonshotAI)
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.domain.entities import Category, Entry, Source
from ai_security_monitor.domain.value_objects import ContentHash
from ai_security_monitor.infrastructure.fetchers.base import (
    BaseFetcher,
    fetcher_registry,
)

logger = get_logger(__name__)


class HuggingFaceChinaFetcher(BaseFetcher):
    """Fetcher for Hugging Face model repositories authored by Chinese AI labs."""

    BASE_URL = "https://huggingface.co/api/models"
    DEFAULT_AUTHORS: list[str] = [
        "deepseek-ai",
        "Qwen",
        "internlm",
        "zai-org",  # Zhipu AI renamed HF org
        "THUDM",
        "01-ai",
        "baichuan-inc",
        "moonshotai",  # Moonshot AI canonical HF org
        "MoonshotAI",
    ]

    # Deterministic mapping for organizational renames and historical lab migrations (Defect D5)
    KNOWN_ORG_RENAMES: dict[str, str] = {
        "THUDM": "zai-org",
        "QwenLM": "Qwen",
    }

    def __init__(
        self, source: Source, timeout: int | None = None, max_retries: int | None = None
    ):
        super().__init__(source, timeout=timeout or 30, max_retries=max_retries)
        self.org_rename_alerts: list[str] = []

    @property
    def fetcher_type(self) -> str:
        return "huggingface_china"

    async def _fetch_raw(self) -> list[dict[str, Any]]:
        """Fetch models for target Chinese authors from Hugging Face public Hub API."""
        cfg = self.source.config or {}
        configured_author = cfg.get("author")
        authors = [configured_author] if configured_author else self.DEFAULT_AUTHORS
        limit_per_author = min(int(cfg.get("limit_per_author", 5)), 15)

        headers = {
            "User-Agent": settings.fetch.user_agent,
            "Accept": "application/json",
        }

        all_models: list[dict[str, Any]] = []

        async with httpx.AsyncClient(
            timeout=self.timeout or 25.0,
            headers=headers,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for author in authors:
                target_author = author
                if author in self.KNOWN_ORG_RENAMES:
                    target_author = self.KNOWN_ORG_RENAMES[author]
                    alert_msg = f"ALERT: Org rename detected: {author} has migrated to {target_author}"
                    self.org_rename_alerts.append(alert_msg)
                    logger.warning(alert_msg)

                params: dict[str, Any] = {
                    "author": target_author,
                    "sort": cfg.get("sort", "createdAt"),
                    "direction": -1,
                    "limit": limit_per_author,
                }
                try:
                    resp = await client.get(self.BASE_URL, params=params)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        from ai_security_monitor.core.safe_http import (
                            follow_redirect_safe,
                        )

                        resp = await follow_redirect_safe(
                            resp,
                            self.BASE_URL,
                            headers=headers,
                            timeout=self.timeout or 25.0,
                        )  # type: ignore[assignment]
                    items = resp.json() if resp.status_code == 200 else []

                    # Fallback guard: if original author returned empty/404, check known renames
                    if (not items or resp.status_code != 200) and author in self.KNOWN_ORG_RENAMES:
                        target_author = self.KNOWN_ORG_RENAMES[author]
                        logger.warning(
                            "ALERT: Org rename detected: %s returned empty; redirecting to %s",
                            author,
                            target_author,
                        )
                        params["author"] = target_author
                        resp = await client.get(self.BASE_URL, params=params)
                        if resp.status_code in (301, 302, 303, 307, 308):
                            from ai_security_monitor.core.safe_http import (
                                follow_redirect_safe,
                            )

                            resp = await follow_redirect_safe(
                                resp,
                                self.BASE_URL,
                                headers=headers,
                                timeout=self.timeout or 25.0,
                            )  # type: ignore[assignment]
                        items = resp.json() if resp.status_code == 200 else []

                    if isinstance(items, list):
                        for it in items:
                            it["_tracked_author"] = target_author
                        all_models.extend(items)
                except Exception as e:
                    logger.debug(
                        f"Failed to fetch models for Chinese lab {author}: {e}"
                    )
                    continue

        return all_models

    def _parse_entry(self, raw: dict[str, Any]) -> Entry:
        """Parse Hugging Face model entry into domain Entry entity."""
        model_id = raw.get("id") or raw.get("modelId") or "unknown/model"
        author = raw.get("_tracked_author") or (
            model_id.split("/")[0] if "/" in model_id else "China-Lab"
        )

        def _to_int(val: Any) -> int:
            try:
                return int(val)
            except (ValueError, TypeError):
                return 0

        downloads = _to_int(raw.get("downloads"))
        likes = _to_int(raw.get("likes"))
        pipeline_tag = raw.get("pipeline_tag") or "foundation-model"
        tags = raw.get("tags", [])

        # Extract license from tags (e.g. "license:mit", "license:apache-2.0")
        license_str = "open-weight"
        for tag in tags:
            if tag.startswith("license:"):
                license_str = tag.split(":", 1)[1]
                break

        url = f"https://huggingface.co/{model_id}"
        title = f"[{author}] {model_id} ({pipeline_tag.replace('-', ' ').title()})"

        published_at = datetime.now(UTC)
        created_at_str = raw.get("lastModified") or raw.get("createdAt")
        if created_at_str:
            try:
                published_at = datetime.fromisoformat(
                    created_at_str.replace("Z", "+00:00")
                )
            except Exception:
                pass

        content_lines = [
            f"**Chinese Frontier Lab Foundation Model Release**: `{model_id}`",
            f"- **Author / Organization**: {author}",
            f"- **Task Architecture**: `{pipeline_tag}`",
            f"- **License**: `{license_str}`",
            f"- **Momentum**: {likes:,} likes | {downloads:,} monthly downloads",
            f"- **Hugging Face Hub URL**: {url}",
        ]
        content = "\n".join(content_lines)
        summary = f"{model_id} released by {author} for {pipeline_tag}. Licensed under {license_str} with {likes:,} likes."

        metadata = {
            "region": "china",
            "country": "CN",
            "theatre": "china",
            "author": author,
            "model_id": model_id,
            "pipeline_tag": pipeline_tag,
            "license": license_str,
            "likes": likes,
            "downloads": downloads,
            "platform": "huggingface",
            "content": content,
            "original_title": model_id,
            "original_summary": summary,
        }

        category = (
            self.source.category
            if self.source and self.source.category
            else Category.AI_MODELS
        )
        content_hash = ContentHash.from_content(
            "huggingface_china", model_id.lower().strip(), url.lower().strip()
        )

        from uuid import uuid4

        return Entry(
            source_id=self.source.id if self.source and self.source.id else uuid4(),
            title=title,
            url=url,
            content_hash=str(content_hash),
            summary=summary,
            published_at=published_at,
            category=category,
            tags=tags or ["huggingface", "chinese-lab", "open-model"],
            metadata=metadata,
        )


# Register in global fetcher registry
fetcher_registry.register("huggingface_china", HuggingFaceChinaFetcher)
