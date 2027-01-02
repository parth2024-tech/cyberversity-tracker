"""
Hardened IP-pinned outbound HTTP egress guard.

Protects feed fetchers, sitemap pollers, curl-cffi fallbacks, and article
extractors against SSRF, DNS rebinding, proxy bypass, redirect hopping to
internal networks, decompression bombs, slowloris stalls, and binary downloads.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import zlib
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import idna

from ai_security_monitor.core.logging import get_logger

logger = get_logger(__name__)

# Strict egress bounds
ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
ALLOWED_PORTS: frozenset[int] = frozenset({80, 443})
MAX_WIRE_BYTES: int = 5 * 1024 * 1024
MAX_DECOMPRESSED_BYTES: int = 5 * 1024 * 1024
MAX_REDIRECTS: int = 5
DEFAULT_TIMEOUT_SECONDS: float = 20.0
ALLOWED_ACCEPT_ENCODING: str = "gzip, deflate"

# Explicitly denied special-purpose networks beyond Python's is_global checks
_DENIED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("100.64.0.0/10"),  # RFC 6598 CGNAT / Tailscale
    ipaddress.ip_network("168.63.129.16/32"),  # Azure Wire Server / Platform DNS
    ipaddress.ip_network("64:ff9b::/96"),  # RFC 6052 NAT64 well-known prefix
    ipaddress.ip_network("64:ff9b:1::/48"),  # RFC 8215 NAT64 local-use prefix
    ipaddress.ip_network("2002::/16"),  # RFC 3056 6to4
    ipaddress.ip_network("2001::/32"),  # RFC 4380 Teredo
)

_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)
_STRIP_REQUEST_HEADERS: frozenset[str] = frozenset(
    {"host", "accept-encoding", "content-length"}
)
_CTRL_OR_WS_RE = re.compile(r"[\x00-\x20\x7f]")

_BLOCKED_BINARY_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "ELF executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O 32-bit binary"),
    (b"\xfe\xed\xfa\xcf", "Mach-O 64-bit binary"),
    (b"\xce\xfa\xed\xfe", "Mach-O 32-bit binary"),
    (b"\xcf\xfa\xed\xfe", "Mach-O 64-bit binary"),
    (b"\xca\xfe\xba\xbe", "Mach-O fat / Java class binary"),
    (b"\x00asm", "WebAssembly binary"),
    (b"PK\x03\x04", "ZIP archive"),
    (b"PK\x05\x06", "ZIP archive"),
    (b"PK\x07\x08", "ZIP archive"),
    (b"Rar!\x1a\x07", "RAR archive"),
    (b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (b"\x1f\x8b\x08", "nested gzip archive"),
    (b"BZh", "bzip2 archive"),
    (b"\xfd7zXZ\x00", "XZ archive"),
)
_UTF_BOMS: tuple[bytes, ...] = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")


class SafeHTTPError(RuntimeError):
    """Base error for outbound egress guard violations."""


class UnsafeURLError(SafeHTTPError):
    """Raised when an outbound URL fails scheme, port, credential, or hostname checks."""


class BlockedAddressError(SafeHTTPError):
    """Raised when a resolved IP address is not globally routable."""


class UnsafeRedirectError(SafeHTTPError):
    """Raised on malformed, excessive, or unsafe HTTP redirects."""


class ResponseTooLargeError(SafeHTTPError):
    """Raised when compressed wire bytes or decompressed payload exceeds 5 MB."""


class UnsupportedContentError(SafeHTTPError):
    """Raised on unsupported Content-Encoding or blocked executable/archive payloads."""


class RequestDeadlineError(SafeHTTPError):
    """Raised when the total request deadline expires."""


@dataclass(frozen=True, slots=True)
class NormalizedURL:
    """Validated and canonicalized HTTP(S) target URL."""

    original_url: str
    scheme: str
    host: str
    port: int
    path_and_query: str
    host_header: str
    is_ip_literal: bool

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host, self.port)

    @property
    def canonical_url(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 443 if self.scheme == "https" else 80
        authority = (
            formatted_host if self.port == default_port else f"{formatted_host}:{self.port}"
        )
        return f"{self.scheme}://{authority}{self.path_and_query}"

    def pinned_url(self, pinned_ip: str) -> str:
        formatted_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        return f"{self.scheme}://{formatted_ip}:{self.port}{self.path_and_query}"


class SafeHTTPResponse:
    """Bounded, decoded HTTP response compatible with httpx.Response consumers."""

    def __init__(
        self,
        *,
        status_code: int,
        content: bytes,
        headers: Mapping[str, str] | httpx.Headers,
        url: str,
        pinned_ip: str,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = httpx.Headers(headers)
        self.url = httpx.URL(url)
        self.pinned_ip = pinned_ip
        self._request = httpx.Request("GET", self.url)

    @property
    def text(self) -> str:
        charset = "utf-8"
        content_type = self.headers.get("content-type", "")
        match = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", content_type, re.I)
        if match:
            charset = match.group(1)
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self, **kwargs: Any) -> Any:
        """Decode response body as JSON (drop-in parity with httpx.Response)."""
        return json.loads(self.content, **kwargs)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            httpx_resp = httpx.Response(
                status_code=self.status_code,
                headers=self.headers,
                content=self.content,
                request=self._request,
            )
            raise httpx.HTTPStatusError(
                f"HTTP request failed with status {self.status_code} for {self.url}",
                request=self._request,
                response=httpx_resp,
            )


def _normalize_ip(raw_ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP literal (stripping scope zones) and unwrap IPv4-mapped IPv6."""
    candidate = raw_ip.strip()
    if "%" in candidate:
        raise BlockedAddressError(f"Scoped IP address is forbidden: {raw_ip!r}")
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise BlockedAddressError(f"Invalid IP address: {raw_ip!r}") from exc

    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def validate_ip(ip_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Validate that an IP address is globally routable unicast and not on a denied prefix."""
    ip = _normalize_ip(ip_str)

    # Check raw address before and after unwrapping against explicit denied CIDRs
    raw_parsed = ipaddress.ip_address(ip_str.strip())
    for net in _DENIED_NETWORKS:
        if ip in net or (
            isinstance(raw_parsed, ipaddress.IPv6Address)
            and isinstance(net, ipaddress.IPv6Network)
            and raw_parsed in net
        ):
            raise BlockedAddressError(
                f"Blocked non-public or special-purpose IP address: {ip_str}"
            )

    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise BlockedAddressError(f"Blocked non-globally-routable IP address: {ip_str}")

    return ip


def validate_and_normalize_url(url: str) -> NormalizedURL:
    """Validate scheme, port, credentials, and normalize punycode hostname."""
    if not url or not isinstance(url, str):
        raise UnsafeURLError("URL must be a non-empty string")

    stripped = url.strip()
    if _CTRL_OR_WS_RE.search(stripped):
        raise UnsafeURLError("URL contains whitespace or control characters")

    parsed = urlsplit(stripped)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"Disallowed URL scheme: {parsed.scheme!r}")

    if not parsed.netloc:
        raise UnsafeURLError("URL is missing host authority")

    # Reject embedded user:pass@ credentials (including empty user@)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UnsafeURLError("Embedded URL credentials are forbidden")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURLError(f"Invalid URL port in {stripped!r}") from exc

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port not in ALLOWED_PORTS:
        raise UnsafeURLError(
            f"Disallowed port {effective_port}; only ports 80 and 443 are permitted"
        )

    raw_host = parsed.hostname
    if not raw_host:
        raise UnsafeURLError("URL hostname is empty")

    # Remove a single trailing root DNS dot before normalization
    host_candidate = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host_candidate:
        raise UnsafeURLError("URL hostname is empty")

    # Check if host is an IP literal; validate immediately if so
    is_ip_literal = False
    try:
        ip_obj = validate_ip(host_candidate)
        norm_host = str(ip_obj)
        is_ip_literal = True
    except BlockedAddressError as exc:
        # Distinguish a genuine IP literal that failed policy from a DNS hostname
        try:
            ipaddress.ip_address(host_candidate.split("%", 1)[0])
        except ValueError:
            pass
        else:
            raise exc
        try:
            norm_host = idna.encode(host_candidate, uts46=True).decode("ascii").lower()
        except idna.IDNAError as idna_exc:
            raise UnsafeURLError(
                f"Invalid internationalized hostname {raw_host!r}: {idna_exc}"
            ) from idna_exc

    if not norm_host or _CTRL_OR_WS_RE.search(norm_host):
        raise UnsafeURLError(f"Invalid normalized hostname: {norm_host!r}")

    if not is_ip_literal and (".." in norm_host or norm_host.startswith(".")):
        raise UnsafeURLError(f"Malformed hostname: {norm_host!r}")

    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    path_and_query = f"{path}?{parsed.query}" if parsed.query else path

    default_port = 443 if scheme == "https" else 80
    display_host = f"[{norm_host}]" if ":" in norm_host else norm_host
    host_header = (
        display_host if effective_port == default_port else f"{display_host}:{effective_port}"
    )

    return NormalizedURL(
        original_url=stripped,
        scheme=scheme,
        host=norm_host,
        port=effective_port,
        path_and_query=path_and_query,
        host_header=host_header,
        is_ip_literal=is_ip_literal,
    )


async def resolve_and_pin_ip(host: str, port: int) -> str:
    """Resolve host once via asyncio loop getaddrinfo and validate every returned IP."""
    try:
        ip_obj = validate_ip(host)
        return str(ip_obj)
    except BlockedAddressError:
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            pass
        else:
            raise

    loop = asyncio.get_running_loop()
    try:
        addrinfo = await loop.getaddrinfo(
            host,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise UnsafeURLError(f"DNS resolution failed for {host!r}: {exc}") from exc

    if not addrinfo:
        raise UnsafeURLError(f"DNS returned no addresses for {host!r}")

    validated_ips: list[str] = []
    for entry in addrinfo:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        # Fail closed if ANY resolved record points at a non-global/blocked address
        ip_obj = validate_ip(raw_ip)
        ip_str = str(ip_obj)
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)

    if not validated_ips:
        raise BlockedAddressError(f"No globally routable IP resolved for {host!r}")

    return validated_ips[0]


def build_curl_resolve_entry(norm: NormalizedURL, pinned_ip: str) -> str:
    """Build a libcurl CURLOPT_RESOLVE entry pinning hostname:port to a validated IP."""
    return f"{norm.host}:{norm.port}:{pinned_ip}"


def _parse_content_encodings(header_value: str) -> list[str]:
    if not header_value:
        return []
    encodings = [part.strip().lower() for part in header_value.split(",") if part.strip()]
    return [enc for enc in encodings if enc not in ("identity", "none")]


class _IncrementalDecoder:
    """Streaming decompressor enforcing a strict output byte ceiling."""

    def __init__(self, encodings: list[str], max_output_bytes: int) -> None:
        if len(encodings) > 1:
            raise UnsupportedContentError(
                f"Chained Content-Encoding is forbidden: {encodings}"
            )
        self._encoding = encodings[0] if encodings else ""
        if self._encoding not in ("", "gzip", "x-gzip", "deflate"):
            raise UnsupportedContentError(
                f"Unsupported Content-Encoding: {self._encoding!r}"
            )
        self._max_output_bytes = max_output_bytes
        self._total_output = 0
        self._decomp: Any | None = None
        self._deflate_fallback_attempted = False
        self._raw_deflate_buffer = bytearray()

        if self._encoding in ("gzip", "x-gzip"):
            self._decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif self._encoding == "deflate":
            self._decomp = zlib.decompressobj(zlib.MAX_WBITS)

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if self._encoding == "":
            self._total_output += len(chunk)
            if self._total_output > self._max_output_bytes:
                raise ResponseTooLargeError(
                    f"Response body exceeded {self._max_output_bytes} bytes"
                )
            return chunk

        assert self._decomp is not None
        if self._encoding == "deflate" and not self._deflate_fallback_attempted:
            # Buffer only up to remaining wire limit to handle headerless raw deflate
            if len(self._raw_deflate_buffer) <= MAX_WIRE_BYTES:
                self._raw_deflate_buffer.extend(chunk)

        remaining = self._max_output_bytes - self._total_output
        if remaining < 0:
            raise ResponseTooLargeError(
                f"Decompressed response exceeded {self._max_output_bytes} bytes"
            )

        try:
            out = self._decomp.decompress(chunk, remaining + 1)
        except zlib.error as exc:
            if self._encoding == "deflate" and not self._deflate_fallback_attempted:
                self._deflate_fallback_attempted = True
                self._decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                self._total_output = 0
                raw_buf = bytes(self._raw_deflate_buffer)
                self._raw_deflate_buffer.clear()
                try:
                    out = self._decomp.decompress(raw_buf, self._max_output_bytes + 1)
                except zlib.error as inner_exc:
                    raise UnsupportedContentError(
                        f"Malformed deflate stream: {inner_exc}"
                    ) from inner_exc
            else:
                raise UnsupportedContentError(
                    f"Malformed {self._encoding} stream: {exc}"
                ) from exc

        self._total_output += len(out)
        if self._total_output > self._max_output_bytes or self._decomp.unconsumed_tail:
            raise ResponseTooLargeError(
                f"Decompressed response exceeded {self._max_output_bytes} bytes"
            )
        return out

    def flush(self) -> bytes:
        if self._decomp is None:
            return b""
        remaining = self._max_output_bytes - self._total_output
        if remaining < 0:
            raise ResponseTooLargeError(
                f"Decompressed response exceeded {self._max_output_bytes} bytes"
            )
        try:
            tail = self._decomp.flush(remaining + 1)
        except zlib.error as exc:
            raise UnsupportedContentError(
                f"Malformed trailing {self._encoding} stream: {exc}"
            ) from exc
        self._total_output += len(tail)
        if self._total_output > self._max_output_bytes:
            raise ResponseTooLargeError(
                f"Decompressed response exceeded {self._max_output_bytes} bytes"
            )
        return tail


async def read_bounded_and_decompress(
    raw_chunks: AsyncIterator[bytes],
    content_encoding: str,
    *,
    max_wire_bytes: int = MAX_WIRE_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    """Consume raw wire chunks enforcing both wire and incremental decompressed caps."""
    encodings = _parse_content_encodings(content_encoding)
    decoder = _IncrementalDecoder(encodings, max_output_bytes=max_decompressed_bytes)

    wire_total = 0
    output = bytearray()
    async for chunk in raw_chunks:
        if not chunk:
            continue
        wire_total += len(chunk)
        if wire_total > max_wire_bytes:
            raise ResponseTooLargeError(
                f"Compressed wire response exceeded {max_wire_bytes} bytes"
            )
        decoded = decoder.feed(chunk)
        if decoded:
            output.extend(decoded)

    tail = decoder.flush()
    if tail:
        output.extend(tail)
    return bytes(output)


def decompress_bytes_bounded(
    raw_wire_bytes: bytes,
    content_encoding: str,
    *,
    max_wire_bytes: int = MAX_WIRE_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    """Synchronously enforce wire and incremental decompressed byte limits."""
    if len(raw_wire_bytes) > max_wire_bytes:
        raise ResponseTooLargeError(
            f"Compressed wire response exceeded {max_wire_bytes} bytes"
        )
    encodings = _parse_content_encodings(content_encoding)
    decoder = _IncrementalDecoder(encodings, max_output_bytes=max_decompressed_bytes)
    output = bytearray()
    chunk_size = 65536
    for offset in range(0, len(raw_wire_bytes), chunk_size):
        decoded = decoder.feed(raw_wire_bytes[offset : offset + chunk_size])
        if decoded:
            output.extend(decoded)
    tail = decoder.flush()
    if tail:
        output.extend(tail)
    return bytes(output)


def sniff_blocked_binary(payload: bytes, content_type: str = "") -> str | None:
    """Return a reason string if payload matches blocked binary/archive magic bytes.

    Intentionally permits text/html and application/octet-stream feeds that contain
    readable text/XML/JSON, blocking only recognizable executables and archives.
    """
    if not payload:
        return None

    head = payload[:512]
    # PE/DOS executable (guard against plain text starting with "MZ")
    if head.startswith(b"MZ") and (b"\x00" in head[:64] or b"PE\x00\x00" in payload[:1024]):
        return "PE/DOS executable"

    for magic, label in _BLOCKED_BINARY_PREFIXES:
        if head.startswith(magic):
            return label

    # POSIX tar archive marker
    if len(payload) >= 262 and payload[257:262] == b"ustar":
        return "TAR archive"

    # Reject raw binary octet-stream payloads containing NUL bytes unless UTF-16/32 BOM
    ct_base = content_type.lower().split(";", 1)[0].strip()
    if (
        ct_base == "application/octet-stream"
        and b"\x00" in head
        and not head.startswith(_UTF_BOMS)
    ):
        return "binary octet-stream payload"

    return None


def _prepare_hop_headers(
    base_headers: Mapping[str, str] | None,
    norm: NormalizedURL,
    *,
    cross_origin: bool,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if base_headers:
        for key, value in base_headers.items():
            lower_k = key.lower()
            if lower_k in _STRIP_REQUEST_HEADERS:
                continue
            if cross_origin and lower_k in _SENSITIVE_REDIRECT_HEADERS:
                continue
            headers[key] = value
    headers["Host"] = norm.host_header
    headers["Accept-Encoding"] = ALLOWED_ACCEPT_ENCODING
    return headers


def _check_content_length_header(headers: Mapping[str, str], max_wire_bytes: int) -> None:
    raw_len = headers.get("content-length")
    if not raw_len:
        return
    try:
        declared = int(raw_len.strip())
    except ValueError:
        return
    if declared > max_wire_bytes:
        raise ResponseTooLargeError(
            f"Declared Content-Length {declared} exceeds {max_wire_bytes} bytes"
        )


async def safe_get(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
    max_wire_bytes: int = MAX_WIRE_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> SafeHTTPResponse:
    """Execute a hardened, IP-pinned HTTP GET request with manual redirect validation.

    Enforces:
    - Scheme (http/https), port (80/443), credential, and punycode URL checks
    - trust_env=False (ignores HTTP_PROXY / HTTPS_PROXY / ALL_PROXY env vars)
    - Single async DNS resolution + full record validation + IP pinning with SNI
    - Manual redirect following (max 5 hops), re-validating every hop
    - Strict 5 MB cap on both compressed wire bytes and incremental decompressed bytes
    - Hard total request deadline via asyncio.timeout
    - Executable/archive magic-byte rejection without blocking HTML/octet-stream feeds
    """
    effective_timeout = max(0.05, float(timeout))
    initial_norm = validate_and_normalize_url(url)
    initial_origin = initial_norm.origin
    current_url = url
    owns_client = client is None

    try:
        async with asyncio.timeout(effective_timeout):
            active_client = client or httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(effective_timeout),
                transport=transport,
            )
            try:
                for hop in range(max_redirects + 1):
                    norm = validate_and_normalize_url(current_url)
                    pinned_ip = await resolve_and_pin_ip(norm.host, norm.port)
                    cross_origin = hop > 0 and norm.origin != initial_origin
                    hop_headers = _prepare_hop_headers(
                        headers, norm, cross_origin=cross_origin
                    )
                    extensions: dict[str, Any] = {}
                    if norm.scheme == "https" and not norm.is_ip_literal:
                        extensions["sni_hostname"] = norm.host

                    target_pinned_url = norm.pinned_url(pinned_ip)

                    async with active_client.stream(
                        "GET",
                        target_pinned_url,
                        headers=hop_headers,
                        follow_redirects=False,
                        extensions=extensions,
                    ) as resp:
                        if resp.status_code in _REDIRECT_STATUS_CODES:
                            location = resp.headers.get("location")
                            if not location:
                                raise UnsafeRedirectError(
                                    f"Redirect {resp.status_code} missing Location header"
                                )
                            if hop >= max_redirects:
                                raise UnsafeRedirectError(
                                    f"Exceeded maximum redirect hops ({max_redirects})"
                                )
                            next_url = urljoin(norm.canonical_url, location.strip())
                            # Re-validate immediately before looping
                            validate_and_normalize_url(next_url)
                            current_url = next_url
                            continue

                        _check_content_length_header(resp.headers, max_wire_bytes)
                        encoding = resp.headers.get("content-encoding", "")
                        if resp.is_stream_consumed:
                            body = decompress_bytes_bounded(
                                resp.content,
                                encoding,
                                max_wire_bytes=max_wire_bytes,
                                max_decompressed_bytes=max_decompressed_bytes,
                            )
                        else:
                            body = await read_bounded_and_decompress(
                                resp.aiter_raw(),
                                encoding,
                                max_wire_bytes=max_wire_bytes,
                                max_decompressed_bytes=max_decompressed_bytes,
                            )

                        blocked_reason = sniff_blocked_binary(
                            body, resp.headers.get("content-type", "")
                        )
                        if blocked_reason is not None:
                            raise UnsupportedContentError(
                                f"Blocked {blocked_reason} response from {norm.host}"
                            )

                        # Normalize headers after manual decompression so downstream parsers
                        # never try to decompress an already-decoded body.
                        clean_headers = dict(resp.headers.items())
                        clean_headers.pop("content-encoding", None)
                        clean_headers.pop("Content-Encoding", None)
                        clean_headers.pop("content-length", None)
                        clean_headers.pop("Content-Length", None)

                        return SafeHTTPResponse(
                            status_code=resp.status_code,
                            content=body,
                            headers=clean_headers,
                            url=norm.canonical_url,
                            pinned_ip=pinned_ip,
                        )

                raise UnsafeRedirectError(
                    f"Exceeded maximum redirect hops ({max_redirects})"
                )
            finally:
                if owns_client:
                    await active_client.aclose()
    except TimeoutError as exc:
        raise RequestDeadlineError(
            f"Outbound request exceeded {effective_timeout}s deadline for {initial_norm.host}"
        ) from exc


async def follow_redirect_safe(
    resp: httpx.Response | SafeHTTPResponse,
    base_url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> httpx.Response | SafeHTTPResponse:
    """If `resp` is a 3xx redirect with a Location header, follow it via IP-pinned `safe_get`."""
    if resp.status_code not in _REDIRECT_STATUS_CODES:
        return resp
    location = resp.headers.get("location")
    if not location:
        return resp
    try:
        resp_url = str(resp.url)
    except RuntimeError:
        resp_url = ""
    effective_base = resp_url or base_url
    next_url = urljoin(effective_base, location.strip())
    return await safe_get(next_url, headers=headers, timeout=timeout)
