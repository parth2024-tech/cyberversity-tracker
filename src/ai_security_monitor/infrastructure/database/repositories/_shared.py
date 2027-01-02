"""
Shared repository helpers: UUID/UTC normalization and SQLite JSON1 filter predicates.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_, text

VAULT_METADATA_KEYS: tuple[str, ...] = ("is_important", "is_saved", "is_pinned")


def _uuid_to_str(uuid_val: UUID) -> str:
    return str(uuid_val)


def _str_to_uuid(str_val: str) -> UUID:
    return UUID(str_val)


def _normalize_utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt


def json_bool_true_clause(column: str, key: str) -> Any:
    """Return SQLite JSON1 predicate matching JSON booleans or legacy 1/0 ints."""
    return text(f"json_extract({column},'$.{key}') IN (1,'true')")


def json_any_bool_true_clause(
    column: str, keys: tuple[str, ...] = VAULT_METADATA_KEYS
) -> Any:
    """Return OR predicate matching rows where any metadata JSON flag is truthy."""
    return or_(*(json_bool_true_clause(column, key) for key in keys))


def json_not_vaulted_clause(
    metadata_col: Any, column_sql: str = "entries.metadata_json"
) -> Any:
    """Return predicate matching rows with NULL metadata or no truthy vault flags.

    COALESCE(..., 0) ensures rows lacking the keys evaluate cleanly instead of
    becoming NULL under NOT IN.
    """
    negated = " AND ".join(
        f"NOT (COALESCE(json_extract({column_sql},'$.{key}'),0) IN (1,'true'))"
        for key in VAULT_METADATA_KEYS
    )
    return or_(metadata_col.is_(None), text(negated))
