"""SQLite storage: one connection per HTTP request."""

import os
import secrets
import sqlite3
import time
from collections.abc import Iterator

WAL_RETRY_DEADLINE = 10.0
WAL_RETRY_DELAY = 0.05

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS bins (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        token_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        clear_epoch INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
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
    )
    """,
    "CREATE INDEX IF NOT EXISTS requests_by_bin ON requests (bin_id, received_at)",
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)


def connect() -> sqlite3.Connection:
    # FastAPI may open and use the connection in different worker threads, never in two at once.
    conn = sqlite3.connect(
        os.environ.get("BENCHY_DB", "benchy.db"), timeout=10, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    # Concurrent workers switching an existing DELETE-mode DB to WAL can hit transient busy/locked errors.
    deadline = time.monotonic() + WAL_RETRY_DEADLINE
    while True:
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode not in ("wal", "memory"):
                conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or time.monotonic() >= deadline:
                raise
            time.sleep(WAL_RETRY_DELAY)


def init() -> None:
    conn = connect()
    try:
        _enable_wal(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(bins)").fetchall()}
            if "clear_epoch" not in columns:
                conn.execute("ALTER TABLE bins ADD COLUMN clear_epoch INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('cursor_secret', ?)",
                (secrets.token_hex(32),),
            )
    finally:
        conn.close()


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
