from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get("DATABASE_PATH", "marigold_gravity.db")


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS golden_members (
    golden_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    sex TEXT NOT NULL,
    birth_year INTEGER NOT NULL,
    preferred_language TEXT NOT NULL,
    phone TEXT,
    care_manager TEXT NOT NULL,
    care_manager_norm TEXT NOT NULL DEFAULT '',
    risk_tier INTEGER NOT NULL,
    open_gaps_json TEXT NOT NULL,
    last_contact_at_utc TEXT,
    last_contact_outcome TEXT,
    pref_phone INTEGER NOT NULL,
    pref_sms INTEGER NOT NULL,
    do_not_contact INTEGER NOT NULL,
    deceased_date TEXT,
    contactable INTEGER NOT NULL,
    winning_source_member_id TEXT NOT NULL,
    source_member_ids_json TEXT NOT NULL,
    priority_score REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    UNIQUE(tenant_id, identity_key)
);

CREATE INDEX IF NOT EXISTS idx_golden_worklist
    ON golden_members(tenant_id, contactable, care_manager, priority_score DESC);

CREATE INDEX IF NOT EXISTS idx_golden_care_manager
    ON golden_members(tenant_id, care_manager);

CREATE TABLE IF NOT EXISTS member_sources (
    tenant_id TEXT NOT NULL,
    source_member_id TEXT NOT NULL,
    golden_id TEXT NOT NULL,
    identity_key TEXT NOT NULL,
    event_time_utc TEXT,
    payload_hash TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    ingested_at_utc TEXT NOT NULL,
    PRIMARY KEY (tenant_id, source_member_id),
    FOREIGN KEY (golden_id) REFERENCES golden_members(golden_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_member_sources_golden
    ON member_sources(tenant_id, golden_id);

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    snapshot_date TEXT,
    total_rows INTEGER NOT NULL,
    inserted_count INTEGER NOT NULL,
    merged_count INTEGER NOT NULL,
    skipped_count INTEGER NOT NULL,
    rejected_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    UNIQUE(tenant_id, source_type, idempotency_key)
);

CREATE TABLE IF NOT EXISTS claims (
    tenant_id TEXT NOT NULL,
    source_member_id TEXT NOT NULL,
    code TEXT NOT NULL,
    service_date TEXT NOT NULL,
    received_date TEXT NOT NULL,
    note TEXT,
    ingested_at_utc TEXT NOT NULL,
    PRIMARY KEY (tenant_id, source_member_id, code, service_date, received_date)
);

CREATE TABLE IF NOT EXISTS rejected_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    row_index INTEGER NOT NULL,
    error_reason TEXT NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS merge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    golden_id TEXT NOT NULL,
    source_member_id TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    event_time_utc TEXT,
    created_at_utc TEXT NOT NULL
);
"""


def init_db(db_path: str | None = None) -> None:
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(golden_members)").fetchall()}
        if "care_manager_norm" not in cols:
            conn.execute("ALTER TABLE golden_members ADD COLUMN care_manager_norm TEXT NOT NULL DEFAULT ''")
