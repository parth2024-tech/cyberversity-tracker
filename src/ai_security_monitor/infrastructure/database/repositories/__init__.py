"""
SQLAlchemy repository implementations package.

Re-exports all domain repository implementations and shared helpers to preserve
100% backward compatibility for existing callers.
"""

from ai_security_monitor.infrastructure.database.repositories._shared import (
    VAULT_METADATA_KEYS,
    _normalize_utc_dt,
    _str_to_uuid,
    _uuid_to_str,
    json_any_bool_true_clause,
    json_bool_true_clause,
    json_not_vaulted_clause,
)
from ai_security_monitor.infrastructure.database.repositories.analysis_repository import (
    SQLAlchemyAnalysisRepository,
    SQLAlchemyCouncilReviewRepository,
    SQLAlchemyEntityRepository,
)
from ai_security_monitor.infrastructure.database.repositories.entry_repository import (
    SQLAlchemyEntryRepository,
)
from ai_security_monitor.infrastructure.database.repositories.source_repository import (
    SQLAlchemySourceRepository,
)
from ai_security_monitor.infrastructure.database.repositories.trust_repository import (
    SQLAlchemyDigestRepository,
    SQLAlchemyFetchLogRepository,
    SQLAlchemyReceiptRepository,
    SQLAlchemyWatchlistRepository,
)

__all__ = [
    "SQLAlchemyEntryRepository",
    "SQLAlchemySourceRepository",
    "SQLAlchemyAnalysisRepository",
    "SQLAlchemyEntityRepository",
    "SQLAlchemyCouncilReviewRepository",
    "SQLAlchemyFetchLogRepository",
    "SQLAlchemyDigestRepository",
    "SQLAlchemyWatchlistRepository",
    "SQLAlchemyReceiptRepository",
    "VAULT_METADATA_KEYS",
    "_uuid_to_str",
    "_str_to_uuid",
    "_normalize_utc_dt",
    "json_bool_true_clause",
    "json_any_bool_true_clause",
    "json_not_vaulted_clause",
]
