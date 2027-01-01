"""
Phase 3 Shadow-Mode Anti-Spam & Corroboration Telemetry Service.

Strictly zero-LLM, deterministic, multilingual-safe, and shadow-only by default
(`settings.trust.trust_enforcement_enabled == False`):
- Zero item drops
- Zero auto-quarantine
- Never penalizes security topics (phishing, prompt injection, malware, exploit, casino scam)
- Script-aware length handling so CJK / non-Latin technical posts are never penalized
- Upsert deduplication on `ingestion_trust_audit.entry_id`
- Cluster corroboration re-evaluation when new independent publishers join a cluster
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_security_monitor.config.settings import settings
from ai_security_monitor.core.logging import get_logger
from ai_security_monitor.domain.entities import Entry, Source
from ai_security_monitor.infrastructure.database.models import (
    EntryModel,
    IngestionTrustAuditModel,
    SourceModel,
)

logger = get_logger(__name__)

# Valid operator feedback labels
VALID_OPERATOR_LABELS: frozenset[str] = frozenset(
    {"legit", "true_spam", "false_claim", "false_positive"}
)
VALID_TRUST_OVERRIDES: frozenset[str] = frozenset(
    {"allowlist", "force_quarantine"}
)
VALID_CORROBORATION_STATUSES: frozenset[str] = frozenset(
    {"primary_tier1", "corroborated", "single_source_unverified"}
)

# CJK / Kana / Hangul Unicode ranges for script-aware effective length
_CJK_CHAR_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)
_URL_RE = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)
_WORD_RE = re.compile(r"[\w\u4e00-\u9fff]{2,}", re.UNICODE)

# Genuine parked-domain / empty-template indicators (NOT security topic terms)
_PARKED_DOMAIN_HOSTS: frozenset[str] = frozenset(
    {
        "sedoparking.com",
        "dan.com",
        "afternic.com",
        "parkingcrew.net",
        "bodis.com",
        "hugedomains.com",
    }
)
_PARKED_TEMPLATE_PHRASES: tuple[str, ...] = (
    "this domain is for sale",
    "buy this domain",
    "domain may be for sale",
    "parked free, courtesy of",
    "related searches sponsored",
    "lorem ipsum dolor sit amet",
    "default web site page",
    "account suspended",
    "this site is under construction",
)

# Known benign redirect/mirror domains that should not trigger mismatch warnings
_BENIGN_REDIRECT_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("feedproxy.google.com", "google.com"),
        ("news.google.com", "google.com"),
        ("t.co", "x.com"),
        ("t.co", "twitter.com"),
        ("arxiv.org", "export.arxiv.org"),
    }
)


def to_utc_aware(dt: datetime | None) -> datetime:
    """Normalize a datetime to timezone-aware UTC (naive assumed UTC)."""
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def effective_published_at(
    published_at: datetime | None, first_seen_at: datetime | None
) -> datetime:
    """Timezone-safe freshness timestamp: min(published_at_utc, first_seen_at_utc).

    Prevents future-dated spam from jumping to the top of chronological feeds
    while never penalizing valid local-timezone feeds (e.g., IST +05:30).
    """
    pub_utc = to_utc_aware(published_at)
    seen_utc = to_utc_aware(first_seen_at) if first_seen_at is not None else datetime.now(UTC)
    return min(pub_utc, seen_utc)


def compute_url_hash(url: str) -> str:
    """Canonical SHA-256 hash of a normalized entry URL."""
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower().removeprefix("www.")
        path = parts.path.rstrip("/")
        canonical = f"{parts.scheme.lower()}://{host}{path}"
        if parts.query:
            canonical += f"?{parts.query}"
    except Exception:
        canonical = raw.lower()
    return hashlib.sha256(canonical.encode("utf-8", errors="ignore")).hexdigest()


def extract_registrable_domain(url_or_host: str) -> str:
    """Extract normalized publisher domain key (handles multi-part ccTLDs heuristically)."""
    raw = (url_or_host or "").strip().lower()
    if not raw:
        return ""
    host = urlsplit(raw).hostname if "://" in raw else raw.split("/")[0].split(":")[0]
    host = (host or "").strip(".").removeprefix("www.")
    if not host:
        return ""
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    # Common 2-part public suffixes
    if labels[-2] in {"co", "com", "org", "net", "gov", "ac", "edu"} and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def effective_text_length(text: str) -> float:
    """Script-aware effective information length (CJK chars weighted 2.2x Latin)."""
    if not text:
        return 0.0
    stripped = text.strip()
    if not stripped:
        return 0.0
    cjk_count = len(_CJK_CHAR_RE.findall(stripped))
    non_cjk_count = max(0, len(stripped) - cjk_count)
    return float(non_cjk_count) + (cjk_count * 2.2)


def _normalize_publisher_key(source_name: str | None, url: str | None) -> str:
    """Compute an independent-publisher identity key (domain preferred over display alias)."""
    domain = extract_registrable_domain(url or "")
    # Aggregators share the same domain across distinct items; still treat as one publisher key
    if domain:
        return domain
    return (source_name or "").strip().lower()


def _is_canonical_duplicate_url(url_a: str, url_b: str) -> bool:
    """True when two URLs represent the exact same canonical article (syndicated duplicate)."""
    if not url_a or not url_b:
        return False
    return compute_url_hash(url_a) == compute_url_hash(url_b)


@dataclass(slots=True)
class ShadowTrustEvaluation:
    """Result of evaluating a single entry under Phase 3 shadow-mode rules."""

    entry_id: str
    source_id: str
    url_hash: str
    shadow_spam_score: float
    feature_vector: dict[str, Any]
    corroboration_status: str
    independent_publisher_count: int
    shadow_action: str
    effective_published_at: datetime


class IngestionTrustService:
    """Deterministic shadow-mode anti-spam and corroboration telemetry engine."""

    def compute_features(
        self,
        *,
        title: str,
        summary: str,
        url: str,
        source_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[float, dict[str, Any], str]:
        """Compute deterministic, multilingual-safe structural anti-spam features.

        Explicitly does NOT penalize security keywords (phishing, prompt injection,
        malware, exploit, casino scam) and weights CJK characters fairly.
        """
        meta = metadata or {}
        combined = f"{title or ''}\n{summary or ''}".strip()
        text_no_urls = _URL_RE.sub(" ", combined)
        eff_len = effective_text_length(text_no_urls)
        urls_found = _URL_RE.findall(combined)
        url_chars = sum(len(u) for u in urls_found)
        cjk_chars = len(_CJK_CHAR_RE.findall(text_no_urls))

        # 1. Script-aware very short content signal
        short_content_penalty = 0.0
        if eff_len < 12:
            short_content_penalty = 0.30
        elif eff_len < 28:
            short_content_penalty = 0.12

        # 2. Outbound link-to-text ratio (link-farm / bare URL dump)
        link_ratio = (url_chars / max(1.0, eff_len + url_chars)) if urls_found else 0.0
        link_penalty = 0.0
        if len(urls_found) >= 4 and link_ratio > 0.55:
            link_penalty = 0.35
        elif len(urls_found) >= 2 and link_ratio > 0.70 and eff_len < 60:
            link_penalty = 0.25

        # 3. Parked-domain / empty template indicator
        entry_domain = extract_registrable_domain(url)
        combined_lower = combined.lower()
        parked_domain_hit = entry_domain in _PARKED_DOMAIN_HOSTS
        parked_phrase_hit = any(p in combined_lower for p in _PARKED_TEMPLATE_PHRASES)
        parked_penalty = 0.0
        if parked_domain_hit:
            parked_penalty += 0.65
        if parked_phrase_hit:
            parked_penalty += 0.55

        # 4. Unexpected cross-domain redirect mismatch
        redirect_mismatch = False
        orig_url = str(meta.get("original_url") or "")
        final_url = str(meta.get("redirect_final_url") or "")
        if orig_url and final_url:
            orig_dom = extract_registrable_domain(orig_url)
            final_dom = extract_registrable_domain(final_url)
            if (
                orig_dom
                and final_dom
                and orig_dom != final_dom
                and (orig_dom, final_dom) not in _BENIGN_REDIRECT_PAIRS
                and (final_dom, orig_dom) not in _BENIGN_REDIRECT_PAIRS
            ):
                redirect_mismatch = True
        redirect_penalty = 0.25 if redirect_mismatch else 0.0

        # 5. Near-duplicate token repetition / keyword stuffing ratio
        tokens = _WORD_RE.findall(text_no_urls.lower())
        repetition_ratio = 0.0
        if len(tokens) >= 12:
            unique_ratio = len(set(tokens)) / len(tokens)
            repetition_ratio = round(max(0.0, 1.0 - unique_ratio), 3)
        repetition_penalty = 0.0
        if len(tokens) >= 18 and repetition_ratio >= 0.78:
            repetition_penalty = 0.35

        raw_score = (
            short_content_penalty
            + link_penalty
            + parked_penalty
            + redirect_penalty
            + repetition_penalty
        )
        score = round(min(1.0, max(0.0, raw_score)), 4)

        drop_thr = float(getattr(settings.trust, "shadow_flag_threshold", 0.75))
        review_thr = float(getattr(settings.trust, "shadow_review_threshold", 0.45))
        if score >= drop_thr:
            shadow_action = "would_drop"
        elif score >= review_thr:
            shadow_action = "would_review"
        else:
            shadow_action = "pass"

        features: dict[str, Any] = {
            "effective_text_length": round(eff_len, 1),
            "cjk_char_count": cjk_chars,
            "outbound_url_count": len(urls_found),
            "link_to_text_ratio": round(link_ratio, 3),
            "parked_domain_hit": parked_domain_hit,
            "parked_template_hit": parked_phrase_hit,
            "redirect_mismatch": redirect_mismatch,
            "repetition_ratio": repetition_ratio,
            "source_domain": extract_registrable_domain(source_url or ""),
            "entry_domain": entry_domain,
            "enforcement_enabled": bool(
                getattr(settings.trust, "trust_enforcement_enabled", False)
            ),
        }
        return score, features, shadow_action

    @staticmethod
    def classify_corroboration(
        *,
        source_trust_tier: int,
        source_trust_override: str | None,
        independent_publisher_count: int,
    ) -> str:
        """Classify corroboration status without treating CVEs or GitHub links as proof of truth."""
        if source_trust_tier == 1 or source_trust_override == "allowlist":
            return "primary_tier1"
        if independent_publisher_count >= 2:
            return "corroborated"
        return "single_source_unverified"

    @staticmethod
    def count_independent_publishers(
        entries_in_cluster: list[tuple[str, str, str | None]],
    ) -> int:
        """Count independent publishers in a cluster, excluding syndicated/canonical duplicates.

        Each tuple is `(publisher_source_name, entry_url, canonical_or_orig_url)`.
        """
        seen_canonical_hashes: set[str] = set()
        seen_publishers: set[str] = set()
        for source_name, url, orig_url in entries_in_cluster:
            canon_url = orig_url or url
            u_hash = compute_url_hash(canon_url)
            if u_hash and u_hash in seen_canonical_hashes:
                # Exact canonical duplicate (syndicated mirror) — do not count as independent
                continue
            if u_hash:
                seen_canonical_hashes.add(u_hash)
            pub_key = _normalize_publisher_key(source_name, canon_url)
            if pub_key:
                seen_publishers.add(pub_key)
        return max(1, len(seen_publishers))

    def evaluate_entry(
        self,
        entry: Entry,
        source: Source,
        *,
        cluster_members: list[tuple[str, str, str | None]] | None = None,
    ) -> ShadowTrustEvaluation:
        """Evaluate an entry in shadow mode without mutating persistence or dropping it."""
        score, features, shadow_action = self.compute_features(
            title=entry.title,
            summary=entry.summary,
            url=entry.url,
            source_url=source.url,
            metadata=entry.metadata,
        )
        eff_pub = effective_published_at(entry.published_at, entry.first_seen_at)
        # Clamping a future timestamp is recorded transparently (never penalized as spam)
        features["future_date_clamped"] = to_utc_aware(entry.published_at) > to_utc_aware(
            entry.first_seen_at
        )

        members = list(cluster_members or [])
        if not members:
            members.append(
                (
                    source.name,
                    entry.url,
                    (entry.metadata or {}).get("canonical_url"),
                )
            )
        indep_count = self.count_independent_publishers(members)
        corrob = self.classify_corroboration(
            source_trust_tier=int(getattr(source, "trust_tier", 2) or 2),
            source_trust_override=getattr(source, "trust_override", None),
            independent_publisher_count=indep_count,
        )

        return ShadowTrustEvaluation(
            entry_id=str(entry.id),
            source_id=str(source.id),
            url_hash=compute_url_hash(entry.url),
            shadow_spam_score=score,
            feature_vector=features,
            corroboration_status=corrob,
            independent_publisher_count=indep_count,
            shadow_action=shadow_action,
            effective_published_at=eff_pub,
        )

    async def upsert_audit(
        self, session: AsyncSession, evaluation: ShadowTrustEvaluation
    ) -> IngestionTrustAuditModel:
        """Idempotently upsert shadow telemetry keyed uniquely by `entry_id`."""
        now_utc = datetime.now(UTC)
        bind = session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else "sqlite"

        if dialect_name == "sqlite":
            stmt = sqlite_insert(IngestionTrustAuditModel).values(
                id=str(uuid4()),
                entry_id=evaluation.entry_id,
                source_id=evaluation.source_id,
                url_hash=evaluation.url_hash,
                shadow_spam_score=evaluation.shadow_spam_score,
                feature_vector_json=evaluation.feature_vector,
                corroboration_status=evaluation.corroboration_status,
                independent_publisher_count=evaluation.independent_publisher_count,
                shadow_action=evaluation.shadow_action,
                evaluated_at=now_utc,
                reevaluated_at=None,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["entry_id"],
                set_={
                    "source_id": stmt.excluded.source_id,
                    "url_hash": stmt.excluded.url_hash,
                    "shadow_spam_score": stmt.excluded.shadow_spam_score,
                    "feature_vector_json": stmt.excluded.feature_vector_json,
                    "corroboration_status": stmt.excluded.corroboration_status,
                    "independent_publisher_count": stmt.excluded.independent_publisher_count,
                    "shadow_action": stmt.excluded.shadow_action,
                    "reevaluated_at": now_utc,
                },
            )
            await session.execute(stmt)
            await session.flush()
            res = await session.execute(
                select(IngestionTrustAuditModel)
                .where(IngestionTrustAuditModel.entry_id == evaluation.entry_id)
                .execution_options(populate_existing=True)
            )
            return res.scalar_one()

        # Portable fallback for non-SQLite engines
        existing = (
            await session.execute(
                select(IngestionTrustAuditModel).where(
                    IngestionTrustAuditModel.entry_id == evaluation.entry_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.source_id = evaluation.source_id
            existing.url_hash = evaluation.url_hash
            existing.shadow_spam_score = evaluation.shadow_spam_score
            existing.feature_vector_json = evaluation.feature_vector
            existing.corroboration_status = evaluation.corroboration_status
            existing.independent_publisher_count = evaluation.independent_publisher_count
            existing.shadow_action = evaluation.shadow_action
            existing.reevaluated_at = now_utc
            await session.flush()
            return existing

        row = IngestionTrustAuditModel(
            id=str(uuid4()),
            entry_id=evaluation.entry_id,
            source_id=evaluation.source_id,
            url_hash=evaluation.url_hash,
            shadow_spam_score=evaluation.shadow_spam_score,
            feature_vector_json=evaluation.feature_vector,
            corroboration_status=evaluation.corroboration_status,
            independent_publisher_count=evaluation.independent_publisher_count,
            shadow_action=evaluation.shadow_action,
            evaluated_at=now_utc,
            reevaluated_at=None,
        )
        session.add(row)
        await session.flush()
        return row

    async def reevaluate_cluster_corroboration(
        self,
        session: AsyncSession,
        cluster_ids: list[str | UUID],
    ) -> int:
        """Re-evaluate corroboration_status for all entries in the given story cluster IDs.

        Upgrades earlier `single_source_unverified` rows to `corroborated` once >= 2
        independent publishers cover the story (excluding syndicated canonical duplicates).
        Returns the number of audit rows updated.
        """
        if not cluster_ids:
            return 0

        target_cluster_strs = {str(cid) for cid in cluster_ids if cid}
        if not target_cluster_strs:
            return 0

        # Load recent entries & sources so we can match cluster_id from metadata_json safely
        stmt = (
            select(EntryModel, SourceModel)
            .join(SourceModel, EntryModel.source_id == SourceModel.id)
            .where(EntryModel.is_purged.is_(False))
        )
        rows = (await session.execute(stmt)).all()

        clusters: dict[str, list[tuple[EntryModel, SourceModel]]] = {}
        for entry_m, source_m in rows:
            meta = entry_m.extra_metadata or {}
            sid = str(meta.get("story_id") or "")
            if sid in target_cluster_strs:
                clusters.setdefault(sid, []).append((entry_m, source_m))

        if not clusters:
            return 0

        now_utc = datetime.now(UTC)
        updated_count = 0

        for _sid, member_pairs in clusters.items():
            tuple_list: list[tuple[str, str, str | None]] = [
                (
                    src_m.name,
                    ent_m.url,
                    (ent_m.extra_metadata or {}).get("canonical_url"),
                )
                for ent_m, src_m in member_pairs
            ]
            indep_count = self.count_independent_publishers(tuple_list)
            entry_ids = [ent_m.id for ent_m, _ in member_pairs]

            audit_rows = (
                await session.execute(
                    select(IngestionTrustAuditModel).where(
                        IngestionTrustAuditModel.entry_id.in_(entry_ids)
                    )
                )
            ).scalars().all()
            audits_by_entry = {a.entry_id: a for a in audit_rows}

            for ent_m, src_m in member_pairs:
                new_status = self.classify_corroboration(
                    source_trust_tier=int(getattr(src_m, "trust_tier", 2) or 2),
                    source_trust_override=getattr(src_m, "trust_override", None),
                    independent_publisher_count=indep_count,
                )
                audit = audits_by_entry.get(ent_m.id)
                if audit is not None:
                    if (
                        audit.corroboration_status != new_status
                        or audit.independent_publisher_count != indep_count
                    ):
                        audit.corroboration_status = new_status
                        audit.independent_publisher_count = indep_count
                        audit.reevaluated_at = now_utc
                        updated_count += 1
                    # Keep metadata_json in sync for Reels/HUD non-blocking badges
                    meta = dict(ent_m.extra_metadata or {})
                    if (
                        meta.get("corroboration_status") != new_status
                        or meta.get("independent_publisher_count") != indep_count
                    ):
                        meta["corroboration_status"] = new_status
                        meta["independent_publisher_count"] = indep_count
                        ent_m.extra_metadata = meta

        if updated_count > 0:
            await session.flush()
        return updated_count


ingestion_trust_service = IngestionTrustService()
