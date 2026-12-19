"""Database connection pool and schema setup."""
from __future__ import annotations

import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DEFAULT_DSN = "postgresql://postgres@localhost:5432/wallet"
SCHEMA = Path(__file__).with_name("schema.sql")


def make_pool(dsn: str | None = None, max_size: int = 20) -> ConnectionPool:
    """A pool of connections. `pool.connection()` commits on success and
    rolls back on error, so each `with` block is one transaction."""
    pool = ConnectionPool(
        dsn or os.environ.get("DATABASE_URL", DEFAULT_DSN),
        min_size=1,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=True,
    )
    pool.wait()
    return pool


def apply_schema(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute(SCHEMA.read_text())


def reset(pool: ConnectionPool) -> None:
    """Empty every table (tests and the demo only). TRUNCATE does not fire the
    row-level append-only triggers, which is exactly why production code must
    never be given the right to run it."""
    with pool.connection() as conn:
        conn.execute(
            "TRUNCATE entries, journals, topups, withdrawals, accounts RESTART IDENTITY CASCADE"
        )
