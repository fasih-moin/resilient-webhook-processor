"""
Database connection and schema setup.

Supports two backends behind one small interface:
  - PostgreSQL (via psycopg2) for production-like use.
  - SQLite (Python stdlib, no install required) as a zero-setup fallback for
    local development and running the test suite without a Postgres server.

Which backend is used is controlled entirely by the DATABASE_URL environment
variable:
    postgres://user:pass@host:port/dbname   -> PostgreSQL
    sqlite:///path/to/file.db               -> SQLite (default)

Callers (dedup.py, app.py) write plain SQL using "?" placeholders and pass
plain Python values -- including dicts, which are auto-serialized as
JSON/JSONB -- and this module translates that into whatever the underlying
driver actually needs. That way the rest of the codebase never has to branch
on which database is in use.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# SQLite equivalent of schema.sql. SQLite has no SERIAL/JSONB/TIMESTAMPTZ
# types, so we use its closest equivalents (INTEGER AUTOINCREMENT, TEXT for
# JSON payload, TIMESTAMP). The idempotency guarantee -- the UNIQUE
# constraint -- is identical in both.
SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'processing',
    payload         TEXT NOT NULL,
    created_at      TIMESTAMP NOT NULL,
    completed_at    TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_processed_events_status ON processed_events (status);
CREATE INDEX IF NOT EXISTS idx_processed_events_created_at ON processed_events (created_at);
"""


class Database:
    """A thin wrapper that normalizes psycopg2 vs sqlite3 differences.

    Handles: placeholder style ("%s" vs "?"), dict -> JSON/JSONB adaptation,
    datetime adaptation, autocommit behavior, and exposing a single
    IntegrityError type callers can catch to detect unique-constraint
    violations regardless of which backend is active.
    """

    def __init__(self, database_url: Optional[str] = None):
        # Read lazily (not at import time) so tests can point at a fresh
        # temp SQLite file per test by passing database_url explicitly.
        self.database_url = database_url or os.environ.get("DATABASE_URL") or _default_url()
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))

        if self.is_postgres:
            import psycopg2

            self.conn = self._connect_postgres()
            self.IntegrityError = psycopg2.IntegrityError
        else:
            db_path = self.database_url.replace("sqlite:///", "", 1)
            self.conn = sqlite3.connect(db_path, check_same_thread=False)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.IntegrityError = sqlite3.IntegrityError

    def _connect_postgres(self):
        import psycopg2

        conn = psycopg2.connect(self.database_url)
        # Autocommit keeps this demo simple: a failed INSERT (unique
        # violation) doesn't poison a longer-lived transaction that
        # would otherwise need an explicit ROLLBACK before the
        # connection is usable again.
        conn.autocommit = True
        return conn

    def _ensure_connected(self) -> None:
        """Reopen a Postgres connection the server has closed.

        Serverless instances (Vercel) stay warm between requests, and hosted
        Postgres (Neon, Supabase) drops idle connections. psycopg2 marks the
        connection closed after the failed request; this lets the next one
        recover instead of failing until the instance is recycled.
        """
        if self.is_postgres and self.conn.closed:
            self.conn = self._connect_postgres()

    def _adapt(self, value: Any) -> Any:
        """Convert Python values that need backend-specific representation."""
        if isinstance(value, dict):
            if self.is_postgres:
                from psycopg2.extras import Json

                return Json(value)
            return json.dumps(value)
        if isinstance(value, datetime) and not self.is_postgres:
            # SQLite has no native datetime type; store a sortable ISO string.
            return value.isoformat(sep=" ")
        return value

    def execute(self, query: str, params: tuple = ()):
        """Run a query written with '?' placeholders against either backend."""
        translated = query.replace("?", "%s") if self.is_postgres else query
        adapted_params = tuple(self._adapt(p) for p in params)
        self._ensure_connected()
        cur = self.conn.cursor()
        cur.execute(translated, adapted_params)
        if not self.is_postgres:
            # psycopg2 is running in autocommit mode already; sqlite3 is not.
            self.conn.commit()
        return cur

    def init_schema(self) -> None:
        """Create the processed_events table (and indexes) if not present."""
        cur = self.conn.cursor()
        if self.is_postgres:
            cur.execute(SCHEMA_PATH.read_text())
        else:
            cur.executescript(SQLITE_SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def _default_url() -> str:
    """SQLite next to the code locally; /tmp on Vercel, the only writable path.

    On Vercel that file is per-instance and wiped on cold starts, so dedup
    only holds within one warm instance. Set DATABASE_URL to Postgres for a
    real deployment.
    """
    if os.environ.get("VERCEL"):
        return "sqlite:////tmp/webhook_processor.db"
    return "sqlite:///webhook_processor.db"


_db_instance: Optional[Database] = None


def get_db(database_url: Optional[str] = None) -> Database:
    """Return a process-wide cached Database instance.

    Creates and initializes the schema on first use so callers (app.py,
    tests) never have to sequence "connect, then remember to migrate"
    themselves.
    """
    global _db_instance
    if _db_instance is None:
        _db_instance = Database(database_url)
        _db_instance.init_schema()
    return _db_instance


def reset_db() -> None:
    """Testing helper: drop the cached instance so the next get_db() call
    picks up a fresh DATABASE_URL (e.g. a new temp SQLite file per test)."""
    global _db_instance
    if _db_instance is not None:
        _db_instance.close()
        _db_instance = None
