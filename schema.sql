-- schema.sql
--
-- Canonical PostgreSQL schema for the processed_events table.
--
-- This table is the source of truth for idempotency: the UNIQUE constraint
-- on idempotency_key is what actually prevents concurrent duplicate webhook
-- deliveries from being processed twice. An in-memory "seen" set would not
-- survive a restart, would not work across multiple app instances behind a
-- load balancer, and would not be safe against two requests racing each
-- other -- the database's unique index resolves that race atomically.
--
-- For local development without a Postgres install, db.py creates an
-- equivalent table using SQLite-compatible types (see db.py:SQLITE_SCHEMA).
-- Keep the two in sync if you change this file.

CREATE TABLE IF NOT EXISTS processed_events (
    id              SERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'processing'
                        CHECK (status IN ('processing', 'completed', 'failed')),
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ
);

-- Speeds up "find everything still stuck in processing" / "find failures"
-- style operational queries, and log-correlation queries by recency.
CREATE INDEX IF NOT EXISTS idx_processed_events_status ON processed_events (status);
CREATE INDEX IF NOT EXISTS idx_processed_events_created_at ON processed_events (created_at);
