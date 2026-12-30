"""SQLite storage: one connection per HTTP request."""

import os
import sqlite3
from collections.abc import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS bins (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    bin_id TEXT NOT NULL REFERENCES bins (id) ON DELETE CASCADE,
    received_at TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    query TEXT NOT NULL,
    headers TEXT NOT NULL,
    body TEXT NOT NULL,
    size INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS requests_by_bin ON requests (bin_id, received_at);
-- MAX(rowid) needs the implicit rowid directly after bin_id, before any timestamps.
CREATE INDEX IF NOT EXISTS requests_by_bin_seq ON requests (bin_id);
"""


def connect() -> sqlite3.Connection:
    # FastAPI may open and use the connection in different worker threads, never in two at once.
    conn = sqlite3.connect(
        os.environ.get("BENCHY_DB", "benchy.db"), timeout=10, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
