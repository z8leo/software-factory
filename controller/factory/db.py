"""Lakebase (Postgres) connectivity with OAuth token refresh.

In a Databricks App the platform injects PGHOST/PGPORT/PGDATABASE/PGUSER and
LAKEBASE_ENDPOINT; the password is a 1-hour OAuth database credential that we
mint with the SDK and refresh before expiry. Locally and in tests set
FACTORY_PG_URL instead.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import Settings

_log = logging.getLogger(__name__)

_TOKEN_TTL_S = 40 * 60  # credentials live 60 min; refresh well before


class _TokenSource:
    def __init__(self, endpoint: str) -> None:
        self._endpoint = endpoint
        self._lock = threading.Lock()
        self._token: str | None = None
        self._minted_at = 0.0

    def get(self) -> str:
        with self._lock:
            if self._token is None or time.time() - self._minted_at > _TOKEN_TTL_S:
                from databricks.sdk import WorkspaceClient

                w = WorkspaceClient()
                self._token = w.postgres.generate_database_credential(endpoint=self._endpoint).token
                self._minted_at = time.time()
            return self._token


def _lakebase_conninfo() -> str:
    parts = {
        "host": os.environ["PGHOST"],
        "port": os.getenv("PGPORT", "5432"),
        "dbname": os.getenv("PGDATABASE", "databricks_postgres"),
        "user": os.environ["PGUSER"],
        "sslmode": os.getenv("PGSSLMODE", "require"),
    }
    return " ".join(f"{k}={v}" for k, v in parts.items())


class Database:
    """Thin pool wrapper. All rows are returned as dicts."""

    def __init__(self, settings: Settings) -> None:
        self.schema = settings.db_schema
        kwargs: dict = {"row_factory": dict_row, "autocommit": False}
        if settings.pg_url:
            conninfo = settings.pg_url
            connection_class = psycopg.Connection
        else:
            if not settings.lakebase_endpoint:
                raise RuntimeError("Set FACTORY_PG_URL or attach a Lakebase (postgres) resource to the app.")
            conninfo = _lakebase_conninfo()
            tokens = _TokenSource(settings.lakebase_endpoint)

            class _TokenConnection(psycopg.Connection):  # type: ignore[type-arg]
                @classmethod
                def connect(cls, conninfo: str = "", **kw):  # type: ignore[override]
                    kw["password"] = tokens.get()
                    return super().connect(conninfo, **kw)

            connection_class = _TokenConnection
        self.pool = ConnectionPool(
            conninfo,
            connection_class=connection_class,
            kwargs=kwargs,
            min_size=1,
            max_size=8,
            max_lifetime=30 * 60,
            check=ConnectionPool.check_connection,
            open=True,
        )

    @contextmanager
    def tx(self) -> Iterator[psycopg.Connection]:
        """One transaction: commit on success, roll back on error."""
        with self.pool.connection() as conn, conn.transaction():
            yield conn

    def close(self) -> None:
        self.pool.close()
