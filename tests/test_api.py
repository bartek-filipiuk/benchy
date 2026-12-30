import multiprocessing
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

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


def test_bin_caps_at_200_requests_and_rejects_concurrent_overflow(client, bin):
    for i in range(195):
        resp = client.post(bin["url"], content=f"msg-{i}")
        assert resp.status_code == 200

    # 15 concurrent threads race for the last 5 slots.
    workers = 15
    barrier = threading.Barrier(workers)

    def send(idx: int):
        barrier.wait(timeout=10)
        return client.post(bin["url"], content=f"race-{idx}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        responses = list(pool.map(send, range(workers)))

    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 5
    assert statuses.count(429) == workers - 5
    for r in responses:
        if r.status_code == 429:
            assert isinstance(r.json()["detail"], str)

    extra = client.post(bin["url"], content="201st")
    assert extra.status_code == 429
    assert isinstance(extra.json()["detail"], str)

    # Oversized bodies still return 413 even when the bin is full.
    oversized = client.post(bin["url"], content=b"x" * (MAX_BODY_BYTES + 1))
    assert oversized.status_code == 413

    info = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert info["request_count"] == 200


def test_legacy_bin_over_200_keeps_existing_and_blocks_until_cleared(client, bin):
    conn = db.connect()
    try:
        with conn:
            conn.executemany(
                "INSERT INTO requests"
                " (id, bin_id, received_at, method, path, query, headers, body, size)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"legacy-{i:03d}",
                        bin["id"],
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
    finally:
        conn.close()

    info = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert info["request_count"] == 250

    blocked = client.post(bin["url"], content="new")
    assert blocked.status_code == 429
    assert isinstance(blocked.json()["detail"], str)

    info_after_429 = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert info_after_429["request_count"] == 250

    cleared = client.delete(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"])
    assert cleared.status_code == 204
    assert cleared.content == b""

    recaptured = client.post(bin["url"], content="after-clear")
    assert recaptured.status_code == 200
    info_after_recapture = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert info_after_recapture["request_count"] == 1


def test_delete_bin_requests_empties_bin_and_enforces_auth(client, bin):
    other = client.post("/v1/bins", json={"name": "other"}).json()
    other_auth = {"Authorization": f"Bearer {other['token']}"}

    assert client.post(bin["url"], content="a1").status_code == 200
    assert client.post(bin["url"], content="a2").status_code == 200
    assert client.post(other["url"], content="b1").status_code == 200

    # Auth enforcement: 401 without token, 404 on wrong token or unknown bin.
    assert client.delete(f"/v1/bins/{bin['id']}/requests").status_code == 401
    assert client.delete(f"/v1/bins/{bin['id']}/requests", headers=other_auth).status_code == 404
    assert client.delete("/v1/bins/does-not-exist/requests", headers=bin["auth"]).status_code == 404

    conn = db.connect()
    try:
        epoch_before = conn.execute(
            "SELECT clear_epoch FROM bins WHERE id = ?", (bin["id"],)
        ).fetchone()["clear_epoch"]
    finally:
        conn.close()
    assert epoch_before == 0

    del1 = client.delete(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"])
    assert del1.status_code == 204
    assert del1.content == b""

    # Idempotent on an already empty bin.
    del2 = client.delete(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"])
    assert del2.status_code == 204
    assert del2.content == b""

    conn = db.connect()
    try:
        epoch_after = conn.execute(
            "SELECT clear_epoch FROM bins WHERE id = ?", (bin["id"],)
        ).fetchone()["clear_epoch"]
    finally:
        conn.close()
    assert epoch_after == epoch_before + 2

    # Other bin's requests are untouched.
    other_info = client.get(f"/v1/bins/{other['id']}", headers=other_auth).json()
    assert other_info["request_count"] == 1

    # Cleared bin stays alive, is empty, and captures again.
    bin_info = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"])
    assert bin_info.status_code == 200
    assert bin_info.json()["request_count"] == 0
    assert client.get(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"]).json()["items"] == []

    assert client.post(bin["url"], content="a3").status_code == 200
    assert client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()["request_count"] == 1
