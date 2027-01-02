"""Security tests for Phase 1 (IP-pinned egress guard) and Phase 2 (XSS/CSP/Unicode/LLM bounds)."""

from __future__ import annotations

import asyncio
import gzip
import pathlib
import socket
import zlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from ai_security_monitor.application.services.council_service import (
    BoundedPersonaEvaluationSchema,
    MultiAgentCouncilService,
)
from ai_security_monitor.application.services.deep_analysis_service import (
    BoundedDeepAnalysisDossierSchema,
    DeepAnalysisService,
)
from ai_security_monitor.core.safe_http import (
    BlockedAddressError,
    RequestDeadlineError,
    ResponseTooLargeError,
    UnsafeRedirectError,
    UnsafeURLError,
    UnsupportedContentError,
    build_curl_resolve_entry,
    safe_get,
    sniff_blocked_binary,
    validate_and_normalize_url,
    validate_ip,
)
from ai_security_monitor.core.sanitizer import AIPromptSanitizer
from ai_security_monitor.domain.entities import Category, Entry
from ai_security_monitor.infrastructure.analyzers.structured_output_parser import (
    BoundedLLMAnalysisSchema,
    normalize_slm_analysis_payload,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class _FakeAsyncByteStream(httpx.AsyncByteStream):
    """Async stream yielding pre-built chunks with optional delay per chunk."""

    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self._chunks = chunks
        self._delay = delay

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            yield chunk

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Phase 1: IP validation & URL normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:100.64.0.1",
        "::ffff:168.63.129.16",
        "64:ff9b::169.254.169.254",
        "64:ff9b:1::127.0.0.1",
        "2002:7f00:1::1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        "100.64.0.1",
        "100.127.255.254",
        "168.63.129.16",
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "ff02::1",
        "::1",
        "fe80::1",
        "fc00::1",
    ],
)
def test_validate_ip_rejects_non_global_and_special_addresses(blocked_ip: str) -> None:
    with pytest.raises(BlockedAddressError):
        validate_ip(blocked_ip)


@pytest.mark.parametrize(
    "public_ip",
    [
        "93.184.216.34",
        "1.1.1.1",
        "2606:2800:220:1:248:1893:25c8:1946",
    ],
)
def test_validate_ip_allows_global_unicast(public_ip: str) -> None:
    assert str(validate_ip(public_ip)) == public_ip


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/feed.xml",
        "javascript:alert(1)",
        "https://example.com:8443/feed.xml",
        "http://example.com:8080/api",
        "http://user:pass@example.com/feed.xml",
        "https://token@example.com/feed.xml",
        "http://127.0.0.1/admin",
        "http://[::ffff:127.0.0.1]/admin",
        "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
        "http://100.64.0.1/",
        "http://168.63.129.16/machine",
        "https://example.com/feed\r\nInjected: 1",
    ],
)
def test_validate_url_rejects_unsafe_urls(bad_url: str) -> None:
    with pytest.raises((UnsafeURLError, BlockedAddressError)):
        validate_and_normalize_url(bad_url)


def test_punycode_normalization_and_curl_resolve_entry() -> None:
    norm = validate_and_normalize_url("https://MÜnchen.example/rss.xml")
    assert norm.host == "xn--mnchen-3ya.example"
    assert norm.port == 443
    assert norm.host_header == "xn--mnchen-3ya.example"
    assert (
        build_curl_resolve_entry(norm, "93.184.216.34")
        == "xn--mnchen-3ya.example:443:93.184.216.34"
    )


# ---------------------------------------------------------------------------
# Phase 1: DNS rebinding, redirect validation, decompression bomb, deadline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dns_rebinding_resolves_once_and_pins_public_ip() -> None:
    """Mock DNS returning public IP first and 127.0.0.1 second; safe_get must resolve once and pin."""
    resolve_calls = 0
    seen_requests: list[httpx.Request] = []

    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        if resolve_calls == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml"},
            stream=_FakeAsyncByteStream(
                [b"<rss><channel><title>Safe</title></channel></rss>"]
            ),
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        resp = await safe_get(
            "https://rebind.example.com/feed.xml",
            transport=httpx.MockTransport(_handler),
        )

    assert resp.status_code == 200
    assert resp.pinned_ip == "93.184.216.34"
    assert resolve_calls == 1
    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert req.url.host == "93.184.216.34"
    assert req.headers["host"] == "rebind.example.com"
    assert req.extensions.get("sni_hostname") == "rebind.example.com"
    assert str(resp.url) == "https://rebind.example.com/feed.xml"


@pytest.mark.asyncio
async def test_redirect_to_private_ip_is_blocked() -> None:
    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        if host == "public.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "http://169.254.169.254/latest/meta-data/"},
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        with pytest.raises(BlockedAddressError):
            await safe_get(
                "https://public.example.com/start",
                transport=httpx.MockTransport(_handler),
            )


@pytest.mark.asyncio
async def test_redirect_exceeding_max_hops_is_blocked() -> None:
    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"location": "https://loop.example.com/next"},
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        with pytest.raises(UnsafeRedirectError):
            await safe_get(
                "https://loop.example.com/start",
                transport=httpx.MockTransport(_handler),
                max_redirects=5,
            )


@pytest.mark.asyncio
async def test_gzip_decompression_bomb_is_blocked_at_5mb_cap() -> None:
    """Small gzip payload (< 20 KB on wire) expanding past 5 MB must fail closed."""
    bomb_bytes = gzip.compress(b"A" * (6 * 1024 * 1024), compresslevel=9)
    assert len(bomb_bytes) < 50_000

    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/xml",
                "content-encoding": "gzip",
            },
            stream=_FakeAsyncByteStream([bomb_bytes]),
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        with pytest.raises(ResponseTooLargeError):
            await safe_get(
                "https://bomb.example.com/feed.xml",
                transport=httpx.MockTransport(_handler),
            )


@pytest.mark.asyncio
async def test_deflate_valid_payload_succeeds() -> None:
    payload = b"<rss><channel><title>Deflate OK</title></channel></rss>"
    compressed = zlib.compress(payload)

    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/rss+xml",
                "content-encoding": "deflate",
            },
            stream=_FakeAsyncByteStream([compressed]),
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        resp = await safe_get(
            "https://deflate.example.com/feed.xml",
            transport=httpx.MockTransport(_handler),
        )

    assert resp.content == payload


@pytest.mark.asyncio
async def test_slow_response_hits_total_deadline_timeout() -> None:
    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/xml"},
            stream=_FakeAsyncByteStream([b"<rss>", b"</rss>"], delay=0.15),
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        with pytest.raises(RequestDeadlineError):
            await safe_get(
                "https://slow.example.com/feed.xml",
                timeout=0.08,
                transport=httpx.MockTransport(_handler),
            )


@pytest.mark.asyncio
async def test_binary_magic_bytes_rejected_but_html_and_octet_stream_xml_allowed() -> None:
    assert sniff_blocked_binary(b"\x7fELF\x02\x01\x01\x00", "application/xml") is not None
    assert sniff_blocked_binary(b"PK\x03\x04\x14\x00\x00\x00", "text/plain") is not None
    assert sniff_blocked_binary(b"MZ\x90\x00\x03\x00PE\x00\x00", "text/plain") is not None
    assert (
        sniff_blocked_binary(
            b"<!doctype html><html><body>Feed</body></html>", "text/html"
        )
        is None
    )
    assert (
        sniff_blocked_binary(
            b"<?xml version='1.0'?><rss></rss>", "application/octet-stream"
        )
        is None
    )

    async def _fake_getaddrinfo(host: str, port: int, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _elf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml"},
            stream=_FakeAsyncByteStream([b"\x7fELF\x02\x01\x01\x00fakebinary"]),
        )

    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", side_effect=_fake_getaddrinfo):
        with pytest.raises(UnsupportedContentError):
            await safe_get(
                "https://bin.example.com/feed.xml",
                transport=httpx.MockTransport(_elf_handler),
            )


# ---------------------------------------------------------------------------
# Phase 2: Multilingual-safe Unicode sanitizer
# ---------------------------------------------------------------------------


def test_sanitizer_strips_unicode_tags_and_bidi_controls() -> None:
    tag_payload = "".join(chr(c) for c in (0xE0041, 0xE0042, 0xE007F))
    bidi_payload = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    raw = f"Safe{tag_payload}Headline{bidi_payload}Now"
    cleaned = AIPromptSanitizer.sanitize_text(raw)
    assert cleaned == "SafeHeadlineNow"
    for ch in tag_payload + bidi_payload:
        assert ch not in cleaned


def test_sanitizer_preserves_zwj_zwnj_for_indic_persian_and_emoji() -> None:
    hindi = "क\u200dष क्षत्रिय"
    persian = "می\u200cخواهم"
    emoji_zwj = "👨\u200d💻 👩\u200d🔬"
    raw = f"{hindi} | {persian} | {emoji_zwj}"
    cleaned = AIPromptSanitizer.sanitize_text(raw)
    assert "\u200d" in cleaned
    assert "\u200c" in cleaned
    assert cleaned == raw


def test_sanitizer_preserves_legitimate_security_article_terms() -> None:
    headline = "Research paper analyzes prompt injection defenses and phishing detection benchmarks"
    cleaned = AIPromptSanitizer.sanitize_text(headline)
    assert cleaned == headline


# ---------------------------------------------------------------------------
# Phase 2: CSP header, XSS guards, and bounded LLM schemas
# ---------------------------------------------------------------------------


def test_csp_and_frontend_xss_guards_present() -> None:
    main_py = (REPO_ROOT / "src/ai_security_monitor/presentation/api/main.py").read_text()
    assert "object-src 'none';" in main_py
    assert "base-uri 'self';" in main_py
    assert "form-action 'self';" in main_py
    assert "connect-src 'self' ws: wss:;" in main_py

    clusters_html = (REPO_ROOT / "web/clusters.html").read_text()
    assert "function safeUrl(" in clusters_html
    assert "function escapeHtml(" in clusters_html
    assert "window.open(safeHref" in clusters_html

    reels_js = (REPO_ROOT / "web/js/reels.js").read_text()
    assert "function safeUrl(" in reels_js
    assert "onclick=" not in reels_js

    trust_html = (REPO_ROOT / "web/trust.html").read_text()
    assert "onclick=" not in trust_html
    trust_js = (REPO_ROOT / "web/js/trust.js").read_text()
    assert "function safeUrl(" in trust_js
    assert "function escapeHtml(" in trust_js
    assert "sessionStorage" in trust_js
    assert "localStorage" not in trust_js
    assert "onclick=" not in trust_js


def test_llm_schemas_enforce_strict_bounds_and_ignore_extra_keys() -> None:
    with pytest.raises(ValidationError):
        BoundedLLMAnalysisSchema(
            attack_vector="Test",
            risk_assessment="Risk",
            mitigation="Mitigate",
            threat_velocity=150,  # out of bounds
            severity_index=50,
            blast_radius_score=40,
            affected_ecosystem=["vLLM"],
            attack_archetype="Library",
            weaponization_potential="Ready",
        )

    # Extra unexpected keys are cleanly stripped rather than failing valid analyses
    parsed = BoundedLLMAnalysisSchema(
        attack_vector="Test",
        risk_assessment="Risk",
        mitigation="Mitigate",
        threat_velocity=50,
        severity_index=50,
        blast_radius_score=40,
        affected_ecosystem=["vLLM"],
        attack_archetype="Library",
        weaponization_potential="Ready",
        unexpected_tool_call="ignored-extra",  # type: ignore[call-arg]
    )
    assert "unexpected_tool_call" not in parsed.model_dump()

    normalized = normalize_slm_analysis_payload(
        {
            "attack_vector": "A" * 1000,
            "risk_assessment": "B" * 3000,
            "mitigation": "C" * 3000,
            "threat_velocity": 999,
            "severity_index": -5,
            "blast_radius_score": 200,
            "affected_ecosystem": [f"pkg-{i}" for i in range(40)],
            "injected_extra": "ignored",
        }
    )
    assert len(normalized["attack_vector"]) == 300
    assert len(normalized["risk_assessment"]) == 1200
    assert len(normalized["mitigation"]) == 1200
    assert normalized["threat_velocity"] == 100
    assert normalized["severity_index"] == 1
    assert normalized["blast_radius_score"] == 100
    assert len(normalized["affected_ecosystem"]) == 20
    assert "injected_extra" not in normalized


def test_deep_analysis_and_council_schemas_bounded_without_tool_bindings() -> None:
    entry = Entry(
        id=uuid4(),
        source_id=uuid4(),
        title="vLLM 0.9 Test-Time Compute Engine",
        url="https://github.com/vllm-project/vllm",
        content_hash="a" * 64,
        summary="Open-weights Apache-2.0 inference runtime with FP8 quantization and 94.2% GSM8K.",
        published_at=datetime.now(UTC),
        category=Category.AI_MODELS,
        tags=["vllm", "inference"],
    )

    dossier = DeepAnalysisService().generate_dossier(entry)
    validated_dossier = BoundedDeepAnalysisDossierSchema.model_validate(dossier)
    assert validated_dossier.title == entry.title

    council = MultiAgentCouncilService(uow_factory=lambda: None)  # type: ignore[arg-type]
    persona_eval = council._evaluate_persona_heuristic(
        "Architect", entry, f"{entry.title}\n{entry.summary}"
    )
    validated_persona = BoundedPersonaEvaluationSchema.model_validate(persona_eval)
    assert 0.0 <= validated_persona.score <= 1.0

    for rel_path in (
        "src/ai_security_monitor/infrastructure/analyzers/llm_analyzer.py",
        "src/ai_security_monitor/application/services/deep_analysis_service.py",
        "src/ai_security_monitor/application/services/council_service.py",
    ):
        source = (REPO_ROOT / rel_path).read_text()
        assert "tool_choice" not in source
        assert '"tools"' not in source
        assert "'tools'" not in source
        assert '"functions"' not in source
