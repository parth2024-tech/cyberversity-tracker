"""
Abstract base fetcher and fetcher registry.
Plugin architecture for extensible feed fetching.
"""

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime

from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.core.safe_http import (
    SafeHTTPResponse,
    safe_get,
)
from ai_security_monitor.core.sanitizer import AIPromptSanitizer
from ai_security_monitor.domain.entities import Entry, FetchStatus, Source
from ai_security_monitor.domain.events import (
    FetchFailedEvent,
    event_bus,
)
from ai_security_monitor.domain.exceptions import (
    FetchError,
    FetchNotModifiedError,
    FetchRateLimitedError,
    FetchTimeoutError,
)
from ai_security_monitor.infrastructure.fetchers.robotstxt import robots_manager
from ai_security_monitor.infrastructure.fetchers.throttle import (
    domain_throttle,
)

logger = get_logger(__name__)


@dataclass
class FetchResult:
    """Result of a fetch operation."""

    entries: list[Entry]
    entries_new: int
    entries_total: int
    status: FetchStatus
    error_message: str | None = None
    duration_ms: int = 0


class BaseFetcher(ABC):
    """Abstract base class for all fetchers."""

    def __init__(
        self,
        source: Source,
        timeout: int | None = None,
        max_retries: int | None = None,
    ):
        self.source = source
        self.timeout = timeout or settings.fetch.timeout
        self.max_retries = max_retries or settings.fetch.max_retries
        self._rate_limit_seconds = (
            source.rate_limit_seconds
            if source.rate_limit_seconds is not None
            else settings.fetch.rate_limit_default
        )
        self._last_fetch_time: datetime | None = None

    @property
    @abstractmethod
    def fetcher_type(self) -> str:
        """Unique identifier for this fetcher type."""
        ...

    async def _safe_get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> SafeHTTPResponse:
        """Execute an IP-pinned, byte-capped outbound HTTP GET via safe_http."""
        return await safe_get(
            url,
            headers=headers,
            timeout=float(timeout if timeout is not None else self.timeout),
        )

    @abstractmethod
    async def _fetch_raw(self) -> list[dict]:
        """Fetch raw data from source. Returns list of raw entry dicts."""
        ...

    @abstractmethod
    def _parse_entry(self, raw: dict) -> Entry:
        """Parse raw entry dict into Entry entity."""
        ...

    async def fetch(self) -> FetchResult:
        """Main fetch method with rate limiting, retries, and error handling."""
        start_time = datetime.now(UTC)

        # Rate limiting
        await self._respect_rate_limit()

        # Retry logic
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                raw_entries = await asyncio.wait_for(
                    self._fetch_raw(),
                    timeout=self.timeout,
                )

                # Parse entries
                entries = []
                for raw in raw_entries:
                    try:
                        entry = self._parse_entry(raw)
                        entry.source_id = self.source.id
                        entry.category = self.source.category
                        if entry.url:
                            entry.url = AIPromptSanitizer.clean_url(entry.url)
                        entries.append(entry)
                    except Exception as e:
                        # Log parse error but continue
                        logger.warning(
                            f"Failed to parse entry from {self.source.name}: {e}"
                        )
                        continue

                duration_ms = int(
                    (datetime.now(UTC) - start_time).total_seconds() * 1000
                )

                domain = domain_throttle.extract_domain(
                    self.source.url if self.source else None
                )
                domain_throttle.record(
                    domain,
                    latency=duration_ms / 1000.0,
                    ok=True,
                    floor=self._rate_limit_seconds,
                )

                return FetchResult(
                    entries=entries,
                    entries_new=len(
                        entries
                    ),  # Will be adjusted by deduplication in service
                    entries_total=len(raw_entries),
                    status=FetchStatus.SUCCESS,
                    duration_ms=duration_ms,
                )

            except FetchNotModifiedError:
                duration_ms = int(
                    (datetime.now(UTC) - start_time).total_seconds() * 1000
                )
                domain = domain_throttle.extract_domain(
                    self.source.url if self.source else None
                )
                domain_throttle.record(
                    domain,
                    latency=duration_ms / 1000.0,
                    ok=True,
                    floor=self._rate_limit_seconds,
                )
                return FetchResult(
                    entries=[],
                    entries_new=0,
                    entries_total=0,
                    status=FetchStatus.NOT_MODIFIED,
                    duration_ms=duration_ms,
                )
            except TimeoutError:
                last_error = FetchTimeoutError(self.source.name, self.timeout)
            except FetchRateLimitedError:
                domain = domain_throttle.extract_domain(
                    self.source.url if self.source else None
                )
                domain_throttle.record(
                    domain,
                    latency=(datetime.now(UTC) - start_time).total_seconds(),
                    ok=False,
                    floor=self._rate_limit_seconds,
                )
                raise  # Don't retry rate limiting
            except Exception as e:
                last_error = FetchError(str(e))

            # Wait before retry
            if attempt < self.max_retries:
                delay = settings.fetch.retry_delay * (2**attempt)  # Exponential backoff
                await asyncio.sleep(delay)

        # All retries exhausted
        duration_ms = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
        error_msg = str(last_error) if last_error else "Unknown error"

        domain = domain_throttle.extract_domain(
            self.source.url if self.source else None
        )
        domain_throttle.record(
            domain,
            latency=duration_ms / 1000.0,
            ok=False,
            floor=self._rate_limit_seconds,
        )

        await event_bus.publish(
            FetchFailedEvent(
                aggregate_id=self.source.id,
                source_id=self.source.id,
                source_name=self.source.name,
                error_message=error_msg,
                duration_ms=duration_ms,
            )
        )

        return FetchResult(
            entries=[],
            entries_new=0,
            entries_total=0,
            status=FetchStatus.ERROR,
            error_message=error_msg,
            duration_ms=duration_ms,
        )

    async def fetch_stream(self) -> AsyncGenerator[Entry, None]:
        """Streaming generator yielding parsed entries in real time as they arrive."""
        await self._respect_rate_limit()
        start_time = datetime.now(UTC)

        raw_entries = await asyncio.wait_for(
            self._fetch_raw(),
            timeout=self.timeout,
        )

        domain = domain_throttle.extract_domain(
            self.source.url if self.source else None
        )
        duration_ms = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
        domain_throttle.record(
            domain,
            latency=duration_ms / 1000.0,
            ok=True,
            floor=self._rate_limit_seconds,
        )

        for raw in raw_entries:
            try:
                entry = self._parse_entry(raw)
                entry.source_id = self.source.id
                entry.category = self.source.category
                yield entry
            except Exception as e:
                logger.warning(
                    f"Failed to parse streaming entry from {self.source.name}: {e}"
                )
                continue

    _last_fetch_times_by_source: dict[str, datetime] = {}

    async def _respect_rate_limit(self) -> None:
        """Enforce rate limiting between fetches using per-domain AutoThrottle and Robots.txt."""
        domain = domain_throttle.extract_domain(
            self.source.url if self.source else None
        )
        floor_delay: float = float(self._rate_limit_seconds)
        if floor_delay <= 0.0:
            return

        # Check robots.txt crawl-delay if enabled by source config
        if (
            self.source
            and self.source.url
            and self.source.config
            and self.source.config.get("respect_robots_txt", False)
        ):
            crawl_delay = await robots_manager.get_crawl_delay(self.source.url)
            if crawl_delay is not None:
                floor_delay = max(floor_delay, crawl_delay)

        await domain_throttle.wait_for_domain(domain, floor=floor_delay)

        source_key = (
            str(self.source.id)
            if self.source and self.source.id
            else (self.source.name if self.source else "default")
        )
        now = datetime.now(UTC)
        BaseFetcher._last_fetch_times_by_source[source_key] = now
        self._last_fetch_time = now


class FetcherRegistry:
    """Registry for fetcher plugins."""

    def __init__(self):
        self._fetchers: dict[str, type[BaseFetcher]] = {}

    def register(self, fetcher_type: str, fetcher_class: type[BaseFetcher]) -> None:
        """Register a fetcher class for a type."""
        self._fetchers[fetcher_type] = fetcher_class

    def get(self, fetcher_type: str) -> type[BaseFetcher]:
        """Get fetcher class by type."""
        if fetcher_type not in self._fetchers:
            raise ValueError(f"No fetcher registered for type: {fetcher_type}")
        return self._fetchers[fetcher_type]

    def create(self, fetcher_type: str, source: Source) -> BaseFetcher:
        """Create fetcher instance for source."""
        fetcher_class = self.get(fetcher_type)
        return fetcher_class(source)

    def list_types(self) -> list[str]:
        """List all registered fetcher types."""
        return list(self._fetchers.keys())


# Global fetcher registry
fetcher_registry = FetcherRegistry()
