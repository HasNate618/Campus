"""SQLite access helpers (real DB)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from api.config import DB_PATH, USE_MOCK


def db_available() -> bool:
    return not USE_MOCK and DB_PATH.exists()


def ensure_wal() -> None:
    """One-time: enable WAL so API readers don't block the sync writer."""
    if not DB_PATH.exists():
        return
    c = sqlite3.connect(DB_PATH)
    try:
        c.execute("PRAGMA journal_mode=WAL")
    finally:
        c.close()


def ensure_schema() -> None:
    """Apply the sync side's idempotent migrations to the API's database.

    This module connects with plain sqlite3, so a column that only exists in
    schema.sql + sync.db._migrate() never reached the API: the sync would write
    a value the API could not read until somebody happened to run a CLI command.
    Constructing sync.db.DB runs _migrate(); it is idempotent, so do it at
    startup. A failure here must not stop the app from serving.
    """
    if not DB_PATH.exists():
        return
    try:
        from sync.db import DB
        DB(DB_PATH).close()
    except Exception as exc:                      # noqa: BLE001 — best effort
        import logging
        logging.getLogger(__name__).warning("schema check failed: %s", exc)


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]
