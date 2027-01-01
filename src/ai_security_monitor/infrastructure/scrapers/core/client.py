"""
Resilient HTTP/2 client with realistic TLS/header impersonation and retry logic.
"""

from __future__ import annotations

import asyncio
import urllib.parse
from typing import Any

import httpx

from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.core.safe_http import (
    MAX_REDIRECTS,
    MAX_WIRE_BYTES,
    UnsafeRedirectError,
    build_curl_resolve_entry,
    resolve_and_pin_ip,
    safe_get,
    validate_and_normalize_url,
)
from ai_security_monitor.infrastructure.fetchers.curl_cffi_pool import (
    CurlCffiSessionPool,
)
from ai_security_monitor.infrastructure.scrapers.config.headers import (
    get_rotating_headers,
)
from ai_security_monitor.infrastructure.scrapers.core.rate_limiter import RateLimiter
from ai_security_monitor.infrastructure.scrapers.core.session_pool import (
    SessionPool,
    default_session_pool,
)

logger = get_logger(__name__)


def is_anti_bot_challenge(resp: httpx.Response) -> bool:
    """Detect if response is an anti-bot or Cloudflare challenge."""
    if resp.status_code in (403, 429):
        return True
    if resp.status_code in (503, 400):
        try:
            text_lower = resp.text.lower()
            return any(
                indicator in text_lower
                for indicator in (
                    "cf-browser-verification",
                    "challenge-platform",
                    "just a moment...",
                    "attention required! | cloudflare",
                    "security check",
                    "ddos-guard",
                )
            )
        except Exception:
            pass
    return False


class ResilientScraperClient:
    """Async HTTP/2 client equipped with automatic retries, header spoofing, and rate limiting."""

    def __init__(
        self,
        session_pool: SessionPool | None = None,
        rate_limiter: RateLimiter | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.session_pool = session_pool or default_session_pool
        self.rate_limiter = rate_limiter or RateLimiter()
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> ResilientScraperClient:
        limits = httpx.Limits(max_keepalive_connections=20, max_connections=50)
        try:
            import h2  # noqa: F401

            supports_http2 = True
        except ImportError:
            supports_http2 = False

        self._client = httpx.AsyncClient(
            http2=supports_http2,
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
            limits=limits,
        )
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    @property
    def raw_client(self) -> httpx.AsyncClient:
        """Access underlying httpx AsyncClient."""
        if not self._client:
            raise RuntimeError(
                "Client not opened. Use 'async with ResilientScraperClient() as client:'"
            )
        return self._client

    async def _try_curl_cffi(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response | None:
        """Attempt request using IP-pinned curl_cffi Chrome TLS/JA3 impersonation if installed."""
        norm = validate_and_normalize_url(url)
        pinned_ip = await resolve_and_pin_ip(norm.host, norm.port)

        # Prefer the hardened CurlCffiSessionPool for plain GET requests when curl_cffi.const is available
        if (
            method.upper() == "GET"
            and not cookies
            and not params
            and json_body is None
        ):
            try:
                from curl_cffi.const import (  # type: ignore[import-untyped]
                    CurlOpt as _CheckCurlOpt,  # noqa: F401
                )

                has_curl_const = True
            except Exception:
                has_curl_const = False

            if has_curl_const:
                try:
                    pool_resp = await CurlCffiSessionPool.get_instance().get(
                        norm.canonical_url,
                        timeout=self.timeout,
                        headers=headers,
                    )
                    req = httpx.Request("GET", pool_resp.url, headers=headers)
                    return httpx.Response(
                        status_code=pool_resp.status_code,
                        headers=pool_resp.headers,
                        content=pool_resp.content,
                        request=req,
                    )
                except Exception as e:
                    logger.warning(f"curl_cffi pool attempt error for {url}: {e}")
                    return None

        try:
            from curl_cffi.requests import AsyncSession  # type: ignore[import-untyped]
        except (ImportError, Exception):
            return None

        try:
            logger.info(
                f"Retrying request with curl_cffi Chrome TLS impersonation: {url}"
            )
            curl_opts: dict[Any, Any] = {}
            try:
                from curl_cffi.const import CurlOpt  # type: ignore[import-untyped]

                curl_opts = {
                    CurlOpt.PROXY: "",
                    CurlOpt.NOPROXY: "",
                    CurlOpt.FOLLOWLOCATION: 0,
                    CurlOpt.MAXFILESIZE_LARGE: MAX_WIRE_BYTES,
                }
                if not norm.is_ip_literal:
                    curl_opts[CurlOpt.RESOLVE] = [
                        build_curl_resolve_entry(norm, pinned_ip)
                    ]
            except Exception:
                curl_opts = {}
            session_kwargs: dict[str, Any] = {
                "impersonate": "chrome131",
                "trust_env": False,
                "proxy": "",
            }
            if curl_opts:
                session_kwargs["curl_options"] = curl_opts
            async with AsyncSession(**session_kwargs) as s:
                curl_resp = await s.request(
                    method=method.upper(),
                    url=norm.canonical_url,
                    headers=headers,
                    cookies=cookies,
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                req = httpx.Request(
                    method=method.upper(),
                    url=norm.canonical_url,
                    headers=headers,
                )
                return httpx.Response(
                    status_code=curl_resp.status_code,
                    headers=dict(curl_resp.headers),
                    content=curl_resp.content[:MAX_WIRE_BYTES],
                    request=req,
                )
        except Exception as e:
            logger.warning(f"curl_cffi TLS impersonation attempt error for {url}: {e}")
            return None

    async def _send_validated(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        cookies: dict[str, str],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Send request with per-hop URL + DNS IP validation and manual redirects."""
        current_url = url
        for hop in range(MAX_REDIRECTS + 1):
            norm = validate_and_normalize_url(current_url)
            await resolve_and_pin_ip(norm.host, norm.port)
            # Delegate simple GET on default httpx transport to IP-pinned safe_get
            # only when no custom cookies/params/json are supplied.
            if (
                method.upper() == "GET"
                and not cookies
                and not params
                and json_body is None
                and hop == 0
                and client is self._client
                and isinstance(
                    getattr(client, "_transport", None), httpx.AsyncHTTPTransport
                )
            ):
                safe_resp = await safe_get(
                    current_url,
                    headers=headers,
                    timeout=self.timeout,
                    client=client,
                )
                req = httpx.Request("GET", str(safe_resp.url), headers=headers)
                return httpx.Response(
                    status_code=safe_resp.status_code,
                    headers=dict(safe_resp.headers),
                    content=safe_resp.content,
                    request=req,
                )

            resp = await client.request(
                method=method,
                url=norm.canonical_url,
                headers=headers,
                cookies=cookies,
                params=params if hop == 0 else None,
                json=json_body if hop == 0 else None,
                follow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise UnsafeRedirectError(
                        f"Redirect {resp.status_code} missing Location header"
                    )
                if hop >= MAX_REDIRECTS:
                    raise UnsafeRedirectError(
                        f"Exceeded maximum redirect hops ({MAX_REDIRECTS})"
                    )
                next_url = urllib.parse.urljoin(norm.canonical_url, location.strip())
                next_norm = validate_and_normalize_url(next_url)
                await resolve_and_pin_ip(next_norm.host, next_norm.port)
                current_url = next_norm.canonical_url
                continue
            return resp
        raise UnsafeRedirectError(f"Exceeded maximum redirect hops ({MAX_REDIRECTS})")

    async def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        max_retries: int = 3,
    ) -> httpx.Response:
        """
        Execute HTTP request with automated rate-limiting, backoff, and retry handling.
        """
        client = self.raw_client
        parsed_url = urllib.parse.urlparse(url)
        domain = parsed_url.netloc

        req_headers = dict(headers or {})
        req_cookies = dict(cookies or {})

        last_resp: httpx.Response | None = None
        for attempt in range(max_retries):
            await self.rate_limiter.throttle_domain(domain)
            try:
                resp = await self._send_validated(
                    client,
                    method,
                    url,
                    headers=req_headers,
                    cookies=req_cookies,
                    params=params,
                    json_body=json_body,
                )
                last_resp = resp

                if resp.status_code == 200:
                    return resp

                # Handle Twitter guest token rotation on 401/403
                if resp.status_code in (401, 403) and (
                    "twitter.com" in domain or "x.com" in domain
                ):
                    used_auth_token = req_cookies.get("auth_token")
                    if used_auth_token:
                        for acc in self.session_pool.accounts:
                            if acc.auth_token == used_auth_token:
                                acc.mark_rate_limited()
                                break
                    self.session_pool.guest_token = None
                    (
                        new_headers,
                        new_cookies,
                        _,
                    ) = await self.session_pool.prepare_request(client)
                    req_headers.update(new_headers)
                    req_cookies = dict(new_cookies)
                    backoff = self.rate_limiter.compute_backoff(attempt)
                    logger.info(
                        f"Refreshed Twitter credentials after {resp.status_code}, retrying in {backoff:.2f}s..."
                    )
                    await asyncio.sleep(backoff)
                    continue

                # Anti-bot detection: 403, 429, or Cloudflare challenge pages
                if is_anti_bot_challenge(resp):
                    logger.warning(
                        f"Anti-bot challenge HTTP {resp.status_code} detected on {domain}. "
                        "Attempting browser TLS impersonation fallback..."
                    )
                    # 1. Try curl_cffi Chrome TLS/JA3 impersonation
                    curl_resp = await self._try_curl_cffi(
                        method=method,
                        url=url,
                        headers=req_headers,
                        cookies=req_cookies,
                        params=params,
                        json_body=json_body,
                    )
                    if curl_resp and curl_resp.status_code == 200:
                        logger.info(f"curl_cffi bypass succeeded for {domain}")
                        return curl_resp
                    elif curl_resp:
                        last_resp = curl_resp

                    # 2. Graceful fallback to rotating browser profiles
                    logger.info(
                        f"curl_cffi unavailable or challenged; rotating User-Agent & header profile for {domain}"
                    )
                    rotating_hdrs = get_rotating_headers(domain, attempt=attempt + 1)
                    req_headers.update(rotating_hdrs)

                    retry_wait = self.rate_limiter.extract_retry_delay(resp.headers)
                    if not retry_wait:
                        retry_wait = self.rate_limiter.compute_backoff(attempt)
                    await asyncio.sleep(retry_wait)
                    continue

                if resp.status_code in (429, 503):
                    retry_wait = self.rate_limiter.extract_retry_delay(resp.headers)
                    if not retry_wait:
                        retry_wait = self.rate_limiter.compute_backoff(attempt)
                    logger.warning(
                        f"Rate limit / error HTTP {resp.status_code} for {domain}. "
                        f"Backing off {retry_wait:.2f}s (attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(retry_wait)
                    continue

                # Other HTTP responses
                return resp

            except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.NetworkError) as e:
                backoff = self.rate_limiter.compute_backoff(attempt)
                logger.warning(
                    f"Network error on {domain}: {e}. Retrying in {backoff:.2f}s..."
                )
                await asyncio.sleep(backoff)

        if last_resp is not None:
            return last_resp
        raise httpx.RequestError(
            f"Failed to fetch {url} after {max_retries} retries", request=None
        )  # type: ignore[arg-type]
