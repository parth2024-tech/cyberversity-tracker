"""phase3_shadow_trust_and_first_seen

Revision ID: c3d4e5f6a7b8
Revises: a1b2c3d4e5f6
Create Date: 2027-01-01 14:35:00.000000

Adds Phase 3 shadow-mode trust telemetry schema:
- sources.trust_tier (Integer, NOT NULL, default 2; backfilled Tier 1/2/3)
- sources.trust_override (String(32), nullable: 'allowlist' | 'force_quarantine')
- entries.first_seen_at (DateTime UTC, NOT NULL after backfill from fetched_at/created_at)
- ingestion_trust_audit table with UNIQUE constraint on entry_id
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _classify_source_trust_tier(name: str, source_type: str, url: str) -> int:
    """Deterministic Tier 1 / 2 / 3 classification for backfill."""
    nl = (name or "").lower()
    tl = (source_type or "").lower()
    ul = (url or "").lower()

    # Tier 3: social networks, community forums, and broad aggregators
    tier3_types = {"twitter", "x", "reddit", "hackernews", "google_news", "social"}
    tier3_tokens = (
        "twitter",
        "reddit",
        "hacker news",
        "hackernews",
        "v2ex",
        "google news",
        "news.google.com",
        "juejin",
        "csdn",
        "cnblogs",
        "segmentfault",
        "oschina",
    )
    if tl in tier3_types or any(tok in nl or tok in ul for tok in tier3_tokens):
        return 3

    # Tier 1: official advisories, vendors, frontier labs, arXiv, verified GitHub orgs
    tier1_types = {"arxiv", "github_org", "huggingface_daily_papers", "huggingface_trending", "modelscope"}
    tier1_tokens = (
        "arxiv.org",
        "export.arxiv.org",
        "openai.com",
        "anthropic.com",
        "deepmind.google",
        "ai.meta.com",
        "mistral.ai",
        "deepseek.com",
        "huggingface.co",
        "nvidia.com",
        "aws.amazon.com/blogs/machine-learning",
        "github.com/org",
        "api.github.com/orgs",
        "nvd.nist.gov",
        "cisa.gov",
        "microsoft.com/en-us/research",
        "qwenlm.github.io",
        "blog.google",
        "pytorch.org",
    )
    if tl in tier1_types or any(tok in ul or tok in nl for tok in tier1_tokens):
        return 1

    # Tier 2: vetted editorial, research blogs, and curated feeds
    return 2


def upgrade() -> None:
    """Upgrade schema for Phase 3 shadow-mode trust and corroboration telemetry."""
    conn = op.get_bind()
    insp = sa.inspect(conn)
    tables = set(insp.get_table_names())

    # 1. sources.trust_tier & sources.trust_override
    # Use native ALTER TABLE ADD COLUMN (avoids SQLite batch copy/rename that fails on legacy triggers)
    if "sources" in tables:
        src_cols = {c["name"] for c in insp.get_columns("sources")}
        if "trust_tier" not in src_cols:
            op.add_column(
                "sources",
                sa.Column(
                    "trust_tier",
                    sa.Integer(),
                    nullable=False,
                    server_default=sa.text("2"),
                ),
            )
        if "trust_override" not in src_cols:
            op.add_column(
                "sources",
                sa.Column("trust_override", sa.String(length=32), nullable=True),
            )

        # Backfill trust_tier deterministically across existing sources
        rows = conn.execute(
            sa.text("SELECT id, name, type, COALESCE(url, '') FROM sources")
        ).fetchall()
        for row_id, name, src_type, url in rows:
            tier = _classify_source_trust_tier(str(name or ""), str(src_type or ""), str(url or ""))
            conn.execute(
                sa.text("UPDATE sources SET trust_tier = :tier WHERE id = :id"),
                {"tier": tier, "id": row_id},
            )

    # 2. entries.first_seen_at (immutable UTC first-seen timestamp, NOT NULL after backfill)
    # SQLite forbids non-constant defaults (e.g. CURRENT_TIMESTAMP) in ALTER TABLE ADD COLUMN,
    # so use a constant epoch literal default and immediately backfill from fetched_at/created_at.
    if "entries" in tables:
        entry_cols = {c["name"] for c in insp.get_columns("entries")}
        is_new_col = "first_seen_at" not in entry_cols
        if is_new_col:
            op.add_column(
                "entries",
                sa.Column(
                    "first_seen_at",
                    sa.DateTime(),
                    nullable=False,
                    server_default=sa.text("'1970-01-01 00:00:00'"),
                ),
            )
            op.create_index(
                "ix_entries_first_seen_at", "entries", ["first_seen_at"], unique=False
            )

        if is_new_col:
            conn.execute(
                sa.text(
                    "UPDATE entries "
                    "SET first_seen_at = COALESCE(fetched_at, created_at, CURRENT_TIMESTAMP)"
                )
            )
        else:
            conn.execute(
                sa.text(
                    "UPDATE entries "
                    "SET first_seen_at = COALESCE(fetched_at, created_at, CURRENT_TIMESTAMP) "
                    "WHERE first_seen_at IS NULL OR first_seen_at = '' OR first_seen_at = '1970-01-01 00:00:00'"
                )
            )

    # 3. ingestion_trust_audit (UNIQUE on entry_id so refetches upsert)
    if "ingestion_trust_audit" not in tables:
        op.create_table(
            "ingestion_trust_audit",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "entry_id",
                sa.String(length=36),
                sa.ForeignKey("entries.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "source_id",
                sa.String(length=36),
                sa.ForeignKey("sources.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("url_hash", sa.String(length=64), nullable=False),
            sa.Column(
                "shadow_spam_score",
                sa.Float(),
                nullable=False,
                server_default=sa.text("0.0"),
            ),
            sa.Column("feature_vector_json", sa.JSON(), nullable=False),
            sa.Column(
                "corroboration_status",
                sa.String(length=40),
                nullable=False,
                server_default=sa.text("'single_source_unverified'"),
            ),
            sa.Column(
                "independent_publisher_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("1"),
            ),
            sa.Column(
                "shadow_action",
                sa.String(length=30),
                nullable=False,
                server_default=sa.text("'pass'"),
            ),
            sa.Column("operator_label", sa.String(length=30), nullable=True),
            sa.Column("evaluated_at", sa.DateTime(), nullable=False),
            sa.Column("reevaluated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("entry_id", name="uq_ingestion_trust_audit_entry_id"),
        )
        op.create_index(
            "ix_ingestion_trust_audit_source_id",
            "ingestion_trust_audit",
            ["source_id"],
            unique=False,
        )
        op.create_index(
            "ix_ingestion_trust_audit_url_hash",
            "ingestion_trust_audit",
            ["url_hash"],
            unique=False,
        )
        op.create_index(
            "ix_ingestion_trust_audit_shadow_action",
            "ingestion_trust_audit",
            ["shadow_action"],
            unique=False,
        )
        op.create_index(
            "ix_ingestion_trust_audit_corroboration_status",
            "ingestion_trust_audit",
            ["corroboration_status"],
            unique=False,
        )
        op.create_index(
            "ix_ingestion_trust_audit_operator_label",
            "ingestion_trust_audit",
            ["operator_label"],
            unique=False,
        )


def downgrade() -> None:
    """Downgrade Phase 3 shadow-mode trust schema."""
    conn = op.get_bind()
    insp = sa.inspect(conn)
    tables = set(insp.get_table_names())

    if "ingestion_trust_audit" in tables:
        op.drop_table("ingestion_trust_audit")

    if "entries" in tables:
        entry_cols = {c["name"] for c in insp.get_columns("entries")}
        if "first_seen_at" in entry_cols:
            with op.batch_alter_table("entries", schema=None) as batch_op:
                try:
                    batch_op.drop_index("ix_entries_first_seen_at")
                except Exception:
                    pass
                batch_op.drop_column("first_seen_at")

    if "sources" in tables:
        src_cols = {c["name"] for c in insp.get_columns("sources")}
        with op.batch_alter_table("sources", schema=None) as batch_op:
            if "trust_override" in src_cols:
                batch_op.drop_column("trust_override")
            if "trust_tier" in src_cols:
                batch_op.drop_column("trust_tier")
