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
    assert client.get(url, headers=bin["auth"]).json() == {"items": [got], "next_cursor": None}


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
    assert client.delete(f"/v1/bins/{bin['id']}/requests", headers=wrong).status_code == 404
    assert client.delete(f"/v1/bins/{bin['id']}/requests").status_code == 401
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

    url = f"/v1/bins/{bin['id']}/requests"
    pages = []
    cursor = None
    while True:
        params = {"limit": 100} if cursor is None else {"limit": 100, "cursor": cursor}
        page = client.get(url, params=params, headers=bin["auth"])
        assert page.status_code == 200
        body = page.json()
        pages.append(body["items"])
        assert len(pages) <= 4
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert [len(page) for page in pages] == [100, 100, 50]
    walked_ids = [item["id"] for page in pages for item in page]
    assert len(set(walked_ids)) == 250
    assert walked_ids == [f"legacy-{i:03d}" for i in range(249, -1, -1)]

    single = client.get(f"{url}/legacy-000", headers=bin["auth"])
    assert single.status_code == 200
    assert single.json()["id"] == "legacy-000"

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


def test_paging_defaults_limits_and_exact_multiple_boundary(client, bin):
    url = f"/v1/bins/{bin['id']}/requests"

    # Empty bin returns empty list and null next_cursor.
    assert client.get(url, headers=bin["auth"]).json() == {"items": [], "next_cursor": None}

    # Exact 50 items with default limit 50 -> next_cursor must be None (no empty trailing page).
    ids_50 = [client.post(bin["url"], content=f"e-{i}").json()["id"] for i in range(50)]
    exact = client.get(url, headers=bin["auth"]).json()
    assert len(exact["items"]) == 50
    assert exact["next_cursor"] is None
    assert [item["id"] for item in exact["items"]] == ids_50[::-1]

    # Add 5 more -> 55 total; default limit returns 50 + opaque cursor, then 5 + null.
    extra_5 = [client.post(bin["url"], content=f"x-{i}").json()["id"] for i in range(5)]
    all_ids = ids_50 + extra_5
    page1 = client.get(url, headers=bin["auth"]).json()
    assert len(page1["items"]) == 50
    assert isinstance(page1["next_cursor"], str) and page1["next_cursor"]
    page2 = client.get(url, params={"cursor": page1["next_cursor"]}, headers=bin["auth"]).json()
    assert len(page2["items"]) == 5
    assert page2["next_cursor"] is None
    assert [item["id"] for item in page1["items"] + page2["items"]] == all_ids[::-1]

    # limit=100 returns all 55 in a single page with next_cursor None.
    page_100 = client.get(url, params={"limit": 100}, headers=bin["auth"]).json()
    assert len(page_100["items"]) == 55
    assert page_100["next_cursor"] is None

    # limit=1 and changing limit mid-walk (1 -> 20 -> 100) still yields all 55 exactly once.
    walked = []
    first = client.get(url, params={"limit": 1}, headers=bin["auth"]).json()
    assert len(first["items"]) == 1
    assert isinstance(first["next_cursor"], str)
    walked.extend(first["items"])

    second = client.get(
        url, params={"limit": 20, "cursor": first["next_cursor"]}, headers=bin["auth"]
    ).json()
    assert len(second["items"]) == 20
    assert isinstance(second["next_cursor"], str)
    walked.extend(second["items"])

    third = client.get(
        url, params={"limit": 100, "cursor": second["next_cursor"]}, headers=bin["auth"]
    ).json()
    assert len(third["items"]) == 34
    assert third["next_cursor"] is None
    walked.extend(third["items"])
    assert [item["id"] for item in walked] == all_ids[::-1]


def test_paging_stable_under_same_second_arrivals_and_post_clear_rowid_reuse(
    client, bin, monkeypatch
):
    fixed_ts = "2026-06-01T12:00:00+00:00"
    monkeypatch.setattr("benchy.main.now", lambda: fixed_ts)

    url = f"/v1/bins/{bin['id']}/requests"
    initial_ids = [client.post(bin["url"], content=f"init-{i}").json()["id"] for i in range(6)]

    # Fetch first page (limit=2), then ingest 3 more captures in the exact same second.
    p1 = client.get(url, params={"limit": 2}, headers=bin["auth"]).json()
    assert len(p1["items"]) == 2
    assert isinstance(p1["next_cursor"], str)
    stale_cursor = p1["next_cursor"]

    for i in range(3):
        assert client.post(bin["url"], content=f"mid-{i}").status_code == 200

    walked = list(p1["items"])
    cursor = p1["next_cursor"]
    while cursor is not None:
        page = client.get(url, params={"limit": 2, "cursor": cursor}, headers=bin["auth"]).json()
        walked.extend(page["items"])
        cursor = page["next_cursor"]

    assert [item["id"] for item in walked] == initial_ids[::-1]

    # Clear the bin and immediately recapture in the same second (SQLite may reuse rowids).
    assert client.delete(url, headers=bin["auth"]).status_code == 204
    for i in range(3):
        assert client.post(bin["url"], content=f"post-clear-{i}").status_code == 200

    # Stale cursor from pre-clear epoch returns terminal empty page without leaking new rows.
    after_clear = client.get(
        url, params={"limit": 2, "cursor": stale_cursor}, headers=bin["auth"]
    )
    assert after_clear.status_code == 200
    assert after_clear.json() == {"items": [], "next_cursor": None}


def test_paging_cross_second_seek_merges_same_sec_and_older_rows(client, bin, monkeypatch):
    current_ts = "2026-06-01T12:00:01+00:00"
    monkeypatch.setattr("benchy.main.now", lambda: current_ts)

    url = f"/v1/bins/{bin['id']}/requests"
    initial_ids: list[str] = []
    for ts, count in (
        ("2026-06-01T12:00:01+00:00", 3),
        ("2026-06-01T12:00:02+00:00", 3),
        ("2026-06-01T12:00:03+00:00", 2),
    ):
        current_ts = ts
        for i in range(count):
            resp = client.post(bin["url"], content=f"{ts}-{i}")
            assert resp.status_code == 200
            initial_ids.append(resp.json()["id"])

    # Page 1 ends mid-second at T2, forcing Page 2 to merge same_sec (T2) + older (T1) rows.
    p1 = client.get(url, params={"limit": 3}, headers=bin["auth"]).json()
    assert len(p1["items"]) == 3
    assert isinstance(p1["next_cursor"], str)

    # New captures arrive at T4 mid-walk and must not appear in the ongoing walk.
    current_ts = "2026-06-01T12:00:04+00:00"
    for i in range(2):
        assert client.post(bin["url"], content=f"t4-{i}").status_code == 200

    pages = [p1["items"]]
    cursor = p1["next_cursor"]
    while cursor is not None:
        page = client.get(url, params={"limit": 3, "cursor": cursor}, headers=bin["auth"]).json()
        pages.append(page["items"])
        cursor = page["next_cursor"]

    assert [len(page) for page in pages] == [3, 3, 2]
    walked_ids = [item["id"] for page in pages for item in page]
    assert walked_ids == initial_ids[::-1]
    assert len(set(walked_ids)) == len(initial_ids)


def test_paging_rejects_invalid_limit_and_cursor_with_auth_precedence(client, bin):
    other = client.post("/v1/bins", json={"name": "other"}).json()
    other_auth = {"Authorization": f"Bearer {other['token']}"}

    for i in range(3):
        assert client.post(bin["url"], content=f"a-{i}").status_code == 200
        assert client.post(other["url"], content=f"b-{i}").status_code == 200

    url = f"/v1/bins/{bin['id']}/requests"
    a_cursor = client.get(url, params={"limit": 1}, headers=bin["auth"]).json()["next_cursor"]
    other_cursor = client.get(
        f"/v1/bins/{other['id']}/requests", params={"limit": 1}, headers=other_auth
    ).json()["next_cursor"]
    assert isinstance(a_cursor, str) and isinstance(other_cursor, str)

    tampered = f"{a_cursor[:-1]}{'B' if a_cursor[-1] == 'A' else 'A'}"
    padded = a_cursor + "=" * (-len(a_cursor) % 4 or 4)
    oversized = "A" * 513

    invalid_params_list = [
        {"limit": "0"},
        {"limit": "-1"},
        {"limit": "101"},
        {"limit": "abc"},
        {"limit": "1.5"},
        {"limit": ""},
        {"cursor": ""},
        {"cursor": "not-a-valid-cursor"},
        {"cursor": padded},
        {"cursor": f" {a_cursor}"},
        {"cursor": tampered},
        {"cursor": oversized},
        {"cursor": other_cursor},
    ]
    for params in invalid_params_list:
        res = client.get(url, params=params, headers=bin["auth"])
        assert res.status_code == 422, f"Expected 422 for {params}, got {res.status_code}"
        assert "detail" in res.json()

    # Auth precedence: unauthenticated -> 401, wrong token -> 404 even when limit/cursor invalid.
    for params in ({"limit": "0", "cursor": "bad"}, {"limit": "abc"}, {"cursor": ""}):
        assert client.get(url, params=params).status_code == 401
        assert client.get(url, params=params, headers=other_auth).status_code == 404


def test_cursor_survives_server_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHY_DB", str(tmp_path / "restart.db"))

    with TestClient(app) as client1:
        created = client1.post("/v1/bins", json={"name": "restart"}).json()
        auth = {"Authorization": f"Bearer {created['token']}"}
        url = f"/v1/bins/{created['id']}/requests"
        ids = [client1.post(created["url"], content=f"r-{i}").json()["id"] for i in range(5)]

        page1 = client1.get(url, params={"limit": 2}, headers=auth)
        assert page1.status_code == 200
        body1 = page1.json()
        assert len(body1["items"]) == 2
        assert isinstance(body1["next_cursor"], str) and body1["next_cursor"]
        pages = [body1["items"]]
        cursor = body1["next_cursor"]

    with TestClient(app) as client2:
        while cursor is not None:
            page = client2.get(url, params={"limit": 2, "cursor": cursor}, headers=auth)
            assert page.status_code == 200
            body = page.json()
            pages.append(body["items"])
            assert len(pages) <= 5
            cursor = body["next_cursor"]

    assert cursor is None
    assert [len(page) for page in pages] == [2, 2, 1]
    assert [item["id"] for page in pages for item in page] == ids[::-1]


def test_concurrent_bin_delete_during_capture_never_500s(client, bin):
    capture_workers = 12
    barrier = threading.Barrier(capture_workers + 1)

    def send_capture(idx: int) -> int:
        barrier.wait(timeout=10)
        return client.post(f"/in/{bin['id']}", content=f"c-{idx}").status_code

    def run_delete() -> int:
        barrier.wait(timeout=10)
        return client.delete(f"/v1/bins/{bin['id']}", headers=bin["auth"]).status_code

    with ThreadPoolExecutor(max_workers=capture_workers + 1) as pool:
        delete_future = pool.submit(run_delete)
        capture_futures = [pool.submit(send_capture, i) for i in range(capture_workers)]
        delete_status = delete_future.result()
        capture_statuses = [f.result() for f in capture_futures]

    assert delete_status == 204
    assert len(capture_statuses) == capture_workers
    assert set(capture_statuses) <= {200, 404}
    assert client.post(f"/in/{bin['id']}", content="after-delete").status_code == 404
