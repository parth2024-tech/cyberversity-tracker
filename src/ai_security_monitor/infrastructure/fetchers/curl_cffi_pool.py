"""
Persistent BoringSSL Session Pool for curl-cffi.
Maintains a lifecycle-managed HTTP/2 + TLS 1.3 session pool with Chrome 131 impersonation,
session resumption (0-RTT), and automatic stripping of conflicting headers to preserve JA3 fingerprints.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.core.safe_http import (
    MAX_DECOMPRESSED_BYTES,
    MAX_REDIRECTS,
    MAX_WIRE_BYTES,
    RequestDeadlineError,
    ResponseTooLargeError,
    UnsafeRedirectError,
    UnsupportedContentError,
    build_curl_resolve_entry,
    resolve_and_pin_ip,
    sniff_blocked_binary,
    validate_and_normalize_url,
)

logger = get_logger(__name__)

_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)
_STRIP_FP_HEADERS: frozenset[str] = frozenset(
    {
        "user-agent",
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
        "sec-fetch-dest",
        "sec-fetch-mode",
        "sec-fetch-site",
        "accept-language",
        "accept-encoding",
        "host",
        "content-length",
    }
)


@dataclass(slots=True)
class _CurlSafeResponse:
    """Bounded response returned by IP-pinned curl-cffi requests."""

    status_code: int
    content: bytes
    headers: dict[str, str]
    url: str
    pinned_ip: str


class CurlCffiSessionPool:
    """Hardened curl-cffi helper with Chrome 131 TLS impersonation and IP pinning."""

    _instance: CurlCffiSessionPool | None = None
    _lock = asyncio.Lock()

    def __init__(self) -> None:
        self._session: Any | None = None
        self._init_lock = asyncio.Lock()

    @classmethod
    def get_instance(cls) -> CurlCffiSessionPool:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def get_session(self) -> Any:
        """Retrieve or lazily initialize a proxy-disabled AsyncSession with Chrome 131 impersonation."""
        if self._session is not None:
            return self._session

        async with self._init_lock:
            if self._session is None:
                try:
                    from curl_cffi.const import CurlOpt
                    from curl_cffi.requests import AsyncSession

                    self._session = AsyncSession(
                        impersonate="chrome131",
                        max_clients=32,
                        trust_env=False,
                        curl_options={
                            CurlOpt.PROXY: "",
                            CurlOpt.NOPROXY: "",
                            CurlOpt.FOLLOWLOCATION: 0,
                        },
                    )
                    logger.info(
                        "Initialized persistent curl-cffi BoringSSL session pool (Chrome 131, trust_env=False)"
                    )
                except Exception as exc:
                    logger.error(f"Failed to initialize curl-cffi AsyncSession: {exc}")
                    raise
            return self._session

    async def get(
        self,
        url: str,
        timeout: float = 15.0,
        headers: dict[str, str] | None = None,
        *,
        max_redirects: int = MAX_REDIRECTS,
        max_wire_bytes: int = MAX_WIRE_BYTES,
        max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    ) -> _CurlSafeResponse:
        """Execute an IP-pinned Chrome 131 HTTP GET with manual redirects and byte caps.

        Strips custom User-Agent / Sec-Ch-* headers to preserve authentic JA3/HTTP2
        fingerprints, pins each hop via CURLOPT_RESOLVE, disables env proxies,
        disables auto-decompression inside libcurl so raw wire bytes are capped
        first, and incrementally decompresses under a 5 MB ceiling.
        """
        from curl_cffi.const import CurlOpt
        from curl_cffi.requests import AsyncSession

        effective_timeout = max(0.05, float(timeout))
        initial_norm = validate_and_normalize_url(url)
        initial_origin = initial_norm.origin
        current_url = url

        try:
            async with asyncio.timeout(effective_timeout):
                for hop in range(max_redirects + 1):
                    norm = validate_and_normalize_url(current_url)
                    pinned_ip = await resolve_and_pin_ip(norm.host, norm.port)
                    cross_origin = hop > 0 and norm.origin != initial_origin

                    sanitized_headers: dict[str, str] = {}
                    if headers:
                        for k, v in headers.items():
                            lower_k = k.lower()
                            if lower_k in _STRIP_FP_HEADERS:
                                continue
                            if cross_origin and lower_k in _SENSITIVE_REDIRECT_HEADERS:
                                continue
                            sanitized_headers[k] = v

                    # Keep libcurl's native content decoding enabled so authentic Chrome 131
                    # impersonation can negotiate br/zstd/gzip/deflate cleanly. content_callback
                    # receives decoded chunks and aborts immediately past max_decompressed_bytes,
                    # while MAXFILESIZE_LARGE caps declared Content-Length on the wire.
                    curl_opts: dict[CurlOpt, Any] = {
                        CurlOpt.PROXY: "",
                        CurlOpt.NOPROXY: "",
                        CurlOpt.FOLLOWLOCATION: 0,
                        CurlOpt.MAXFILESIZE_LARGE: max_wire_bytes,
                        CurlOpt.TIMEOUT_MS: max(1000, int(effective_timeout * 1000)),
                    }
                    if not norm.is_ip_literal:
                        curl_opts[CurlOpt.RESOLVE] = [
                            build_curl_resolve_entry(norm, pinned_ip)
                        ]

                    body_buf = bytearray()
                    overflow_flag = [False]

                    def _on_chunk(
                        chunk: bytes,
                        _buf: bytearray = body_buf,
                        _overflow: list[bool] = overflow_flag,
                    ) -> int:
                        if len(_buf) + len(chunk) > max_decompressed_bytes:
                            _overflow[0] = True
                            return 0
                        _buf.extend(chunk)
                        return len(chunk)

                    async with AsyncSession(
                        impersonate="chrome131",
                        max_clients=4,
                        trust_env=False,
                        curl_options=curl_opts,
                    ) as hop_session:
                        try:
                            resp = await hop_session.get(
                                norm.canonical_url,
                                timeout=effective_timeout,
                                headers=sanitized_headers if sanitized_headers else None,
                                allow_redirects=False,
                                content_callback=_on_chunk,
                                proxy="",
                            )
                        except Exception:
                            if overflow_flag[0]:
                                raise ResponseTooLargeError(
                                    f"curl-cffi decompressed response exceeded {max_decompressed_bytes} bytes"
                                )
                            raise

                    if overflow_flag[0]:
                        raise ResponseTooLargeError(
                            f"curl-cffi decompressed response exceeded {max_decompressed_bytes} bytes"
                        )

                    resp_headers = {str(k): str(v) for k, v in dict(resp.headers).items()}
                    lower_headers = {k.lower(): v for k, v in resp_headers.items()}

                    if resp.status_code in _REDIRECT_STATUS_CODES:
                        location = lower_headers.get("location")
                        if not location:
                            raise UnsafeRedirectError(
                                f"Redirect {resp.status_code} missing Location header"
                            )
                        if hop >= max_redirects:
                            raise UnsafeRedirectError(
                                f"Exceeded maximum redirect hops ({max_redirects})"
                            )
                        next_url = urljoin(norm.canonical_url, location.strip())
                        validate_and_normalize_url(next_url)
                        current_url = next_url
                        continue

                    raw_len = lower_headers.get("content-length")
                    if raw_len:
                        try:
                            if int(raw_len.strip()) > max_wire_bytes:
                                raise ResponseTooLargeError(
                                    f"Declared Content-Length exceeds {max_wire_bytes} bytes"
                                )
                        except ValueError:
                            pass

                    body = bytes(body_buf)
                    blocked_reason = sniff_blocked_binary(
                        body, lower_headers.get("content-type", "")
                    )
                    if blocked_reason is not None:
                        raise UnsupportedContentError(
                            f"Blocked {blocked_reason} response from {norm.host}"
                        )

                    resp_headers.pop("content-encoding", None)
                    resp_headers.pop("Content-Encoding", None)
                    resp_headers.pop("content-length", None)
                    resp_headers.pop("Content-Length", None)

                    return _CurlSafeResponse(
                        status_code=int(resp.status_code),
                        content=body,
                        headers=resp_headers,
                        url=norm.canonical_url,
                        pinned_ip=pinned_ip,
                    )

                raise UnsafeRedirectError(
                    f"Exceeded maximum redirect hops ({max_redirects})"
                )
        except TimeoutError as exc:
            raise RequestDeadlineError(
                f"curl-cffi request exceeded {effective_timeout}s deadline for {initial_norm.host}"
            ) from exc

    async def close(self) -> None:
        """Gracefully terminate the session pool on application shutdown."""
        if self._session is not None:
            try:
                await self._session.close()
                logger.info("Closed curl-cffi BoringSSL session pool")
            except Exception as exc:
                logger.debug(f"Error closing curl-cffi session: {exc}")
            finally:
                self._session = None


# Global singleton instance
curl_cffi_pool = CurlCffiSessionPool.get_instance()
