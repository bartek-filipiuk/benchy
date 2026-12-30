import multiprocessing
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from benchy import db
from benchy.main import MAX_BODY_BYTES, app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHY_DB", str(tmp_path / "test.db"))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def bin(client):
    created = client.post("/v1/bins", json={"name": "orders"}).json()
    created["auth"] = {"Authorization": f"Bearer {created['token']}"}
    return created


def test_captures_a_request(client, bin):
    sent = client.post(f"/in/{bin['id']}/stripe?live=1", content='{"a": 1}', headers={"X-Sig": "s"})
    assert sent.status_code == 200

    url = f"/v1/bins/{bin['id']}/requests"
    got = client.get(f"{url}/{sent.json()['id']}", headers=bin["auth"]).json()
    assert (got["method"], got["path"], got["query"]) == ("POST", "/stripe", "live=1")
    assert (got["body"], got["size"]) == ('{"a": 1}', 8)
    assert ["x-sig", "s"] in got["headers"]
    assert client.get(url, headers=bin["auth"]).json() == {"items": [got]}


def test_lists_newest_first(client, bin):
    ids = [client.post(bin["url"], content=str(i)).json()["id"] for i in range(3)]
    items = client.get(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"]).json()["items"]
    assert [item["id"] for item in items] == ids[::-1]


def test_bin_is_private_to_its_token(client, bin):
    other = client.post("/v1/bins", json={}).json()
    wrong = {"Authorization": f"Bearer {other['token']}"}
    request_id = client.post(bin["url"]).json()["id"]
    for path in ("", "/requests", f"/requests/{request_id}"):
        assert client.get(f"/v1/bins/{bin['id']}{path}", headers=wrong).status_code == 404
        assert client.get(f"/v1/bins/{bin['id']}{path}").status_code == 401
    assert client.delete(f"/v1/bins/{bin['id']}", headers=wrong).status_code == 404
    # A request of someone else's bin is not reachable through one's own bin.
    own = f"/v1/bins/{other['id']}/requests/{request_id}"
    assert client.get(own, headers=wrong).status_code == 404


def test_delete_removes_the_bin_and_its_requests(client, bin):
    client.post(bin["url"])
    assert client.delete(f"/v1/bins/{bin['id']}", headers=bin["auth"]).status_code == 204
    assert client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).status_code == 404
    assert client.post(bin["url"]).status_code == 404


def test_refuses_a_too_large_body(client, bin):
    assert client.post(bin["url"], content=b"x" * MAX_BODY_BYTES).status_code == 200
    assert client.post(bin["url"], content=b"x" * (MAX_BODY_BYTES + 1)).status_code == 413
    got = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert got["request_count"] == 1


def _db_init_worker(db_path: str, barrier) -> None:
    os.environ["BENCHY_DB"] = db_path
    barrier.wait(timeout=10)
    db.init()


def test_db_init_migrates_legacy_db_concurrently_and_seeds_secret(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    legacy_conn = sqlite3.connect(db_path)
    try:
        legacy_conn.execute("PRAGMA journal_mode = DELETE")
        legacy_conn.executescript(
            """
            CREATE TABLE bins (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE requests (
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
            CREATE INDEX requests_by_bin ON requests (bin_id, received_at);
            """
        )
        with legacy_conn:
            legacy_conn.execute(
                "INSERT INTO bins (id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
                ("bin1", "legacy", "hash1", "2026-01-01T00:00:00+00:00"),
            )
            legacy_conn.executemany(
                "INSERT INTO requests"
                " (id, bin_id, received_at, method, path, query, headers, body, size)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"req-{i:03d}",
                        "bin1",
                        "2026-01-01T00:00:00+00:00",
                        "POST",
                        "/",
                        "",
                        "[]",
                        f"body-{i}",
                        len(f"body-{i}"),
                    )
                    for i in range(250)
                ],
            )
        assert legacy_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    finally:
        legacy_conn.close()

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    procs = [ctx.Process(target=_db_init_worker, args=(str(db_path), barrier)) for _ in range(4)]
    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=20)
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)
    assert [proc.exitcode for proc in procs] == [0] * 4

    monkeypatch.setenv("BENCHY_DB", str(db_path))
    conn = db.connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        bin_row = conn.execute("SELECT id, clear_epoch FROM bins WHERE id = 'bin1'").fetchone()
        assert bin_row is not None
        assert bin_row["clear_epoch"] == 0

        req_rows = conn.execute(
            "SELECT id, body FROM requests WHERE bin_id = 'bin1' ORDER BY id"
        ).fetchall()
        assert len(req_rows) == 250
        assert req_rows[0]["id"] == "req-000" and req_rows[0]["body"] == "body-0"
        assert req_rows[-1]["id"] == "req-249" and req_rows[-1]["body"] == "body-249"

        secret_rows = conn.execute(
            "SELECT key, value FROM meta WHERE key = 'cursor_secret'"
        ).fetchall()
        assert len(secret_rows) == 1
        secret = secret_rows[0]["value"]
        assert len(secret) == 64
        int(secret, 16)
    finally:
        conn.close()

    db.init()
    conn = db.connect()
    try:
        secret_after = conn.execute(
            "SELECT value FROM meta WHERE key = 'cursor_secret'"
        ).fetchone()["value"]
        assert secret_after == secret
    finally:
        conn.close()
