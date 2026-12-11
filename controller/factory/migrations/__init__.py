"""Forward-only SQL migrations, applied at controller start.

Files are named NNN_<name>.sql and use the literal placeholder {schema}.
Applied migrations are recorded in <schema>.schema_migration; an applied
file is never re-run, so never edit one — add a new file instead.
"""

from __future__ import annotations

import logging
from pathlib import Path

import psycopg

_log = logging.getLogger(__name__)
_DIR = Path(__file__).parent
_LOCK_KEY = 74_746_566  # pg_advisory_xact_lock key, serialises concurrent replicas


def migration_files() -> list[Path]:
    return sorted(p for p in _DIR.glob("[0-9][0-9][0-9]_*.sql"))


def apply(conn: psycopg.Connection, schema: str) -> list[str]:
    """Apply pending migrations in one transaction. Returns the names applied."""
    applied_now: list[str] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {schema}.schema_migration ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["name"] if isinstance(r, dict) else r[0]
                for r in conn.execute(f"SELECT name FROM {schema}.schema_migration").fetchall()}
        for path in migration_files():
            if path.name in done:
                continue
            _log.info("applying migration %s", path.name)
            conn.execute(path.read_text().replace("{schema}", schema))
            conn.execute(f"INSERT INTO {schema}.schema_migration (name) VALUES (%s)", (path.name,))
            applied_now.append(path.name)
    return applied_now
