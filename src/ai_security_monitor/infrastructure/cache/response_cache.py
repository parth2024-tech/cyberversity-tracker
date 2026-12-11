"""
Lightweight in-process TTL response cache.

Prevents redundant DB round-trips for data that rarely changes:
  - Sources map  (TTL: 60s)
  - Watchlist rules (TTL: 30s)
  - Stats totals  (TTL: 30s)

Thread-safe for asyncio usage (single-threaded event loop).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

_CACHE: dict[str, tuple[float, Any]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}
_PURGE_INTERVAL = 50  # Run a full sweep every N get_or_set calls
_MAX_CACHE_SIZE = 300  # Cap maximum in-memory cache entries
_call_counter: int = 0  # Tracks calls since last sweep


def _now() -> float:
    return time.monotonic()


def _drop_lock_if_idle(key: str) -> None:
    """Drop a per-key single-flight lock when nobody holds/waits on it."""
    lock = _LOCKS.get(key)
    if lock is not None and not lock.locked():
        _LOCKS.pop(key, None)


def purge_expired() -> int:
    """Remove all stale entries from the cache. Returns number of keys removed."""
    now = _now()
    stale = [k for k, (exp, _) in _CACHE.items() if now >= exp]
    for k in stale:
        del _CACHE[k]
        _drop_lock_if_idle(k)
    return len(stale)


async def get_or_set(
    key: str,
    ttl_seconds: float,
    factory: Callable[[], Awaitable[Any]],
) -> Any:
    """
    Return cached value if fresh, otherwise call factory coroutine,
    store the result, and return it.

    Every _PURGE_INTERVAL calls a full expired-key sweep is performed
    to prevent unbounded memory growth.
    """
    global _call_counter
    _call_counter += 1
    if _call_counter >= _PURGE_INTERVAL:
        _call_counter = 0
        purge_expired()

    entry = _CACHE.get(key)
    if entry is not None:
        expires_at, value = entry
        if _now() < expires_at:
            return value

    # Single-flight: concurrent cache misses on the same key share one
    # factory call instead of stampeding the database (thundering herd).
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    async with lock:
        entry = _CACHE.get(key)
        if entry is not None and _now() < entry[0]:
            return entry[1]
        value = await factory()

        # Memory guard: enforce upper bound on cache dictionary size
        if len(_CACHE) >= _MAX_CACHE_SIZE:
            purge_expired()
            if len(_CACHE) >= _MAX_CACHE_SIZE:
                for old_k in list(_CACHE.keys())[: int(_MAX_CACHE_SIZE * 0.2)]:
                    _CACHE.pop(old_k, None)
                    _drop_lock_if_idle(old_k)

        _CACHE[key] = (_now() + ttl_seconds, value)
        return value


def invalidate(key: str) -> None:
    """Manually invalidate a cache key (e.g. after a write operation)."""
    _CACHE.pop(key, None)
    _drop_lock_if_idle(key)


def invalidate_prefix(prefix: str) -> None:
    """Invalidate all keys starting with prefix."""
    to_remove = [k for k in _CACHE if k.startswith(prefix)]
    for k in to_remove:
        del _CACHE[k]
        _drop_lock_if_idle(k)


def clear() -> None:
    """Clear all cached entries."""
    _CACHE.clear()
    _LOCKS.clear()


def stats() -> dict[str, float]:
    """Return remaining TTLs for all cached keys (for debugging)."""
    now = _now()
    return {k: max(0.0, expires_at - now) for k, (expires_at, _) in _CACHE.items()}
