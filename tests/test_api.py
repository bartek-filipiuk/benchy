import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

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


def seed(bin, count, received_at="2025-01-01T00:00:00+00:00"):
    ids = [secrets.token_urlsafe(9) for _ in range(count)]
    with closing(db.connect()) as conn, conn:
        conn.executemany(
            "INSERT INTO requests VALUES (?, ?, ?, 'POST', '/', '', '[]', ?, ?)",
            [(id, bin["id"], received_at, str(i), len(str(i))) for i, id in enumerate(ids)],
        )
    return ids[::-1]


def test_last_slot_is_atomic(client, bin):
    seed(bin, 199)
    start = Barrier(8)

    def submit(i):
        start.wait(timeout=10)
        return client.post(bin["url"] + ("/hook" if i % 2 else "")).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(submit, range(8))) == [200] + [429] * 7
    got = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    assert got["request_count"] == 200
    other = client.post("/v1/bins", json={}).json()
    assert client.post(other["url"]).status_code == 200


def test_existing_overfull_bin_keeps_every_request(client, bin):
    with closing(db.connect()) as conn:
        conn.execute("DROP INDEX IF EXISTS requests_by_bin_seq")
    ids = seed(bin, 201)
    db.init()
    db.init()
    with closing(db.connect()) as conn:
        columns = conn.execute("PRAGMA index_info(requests_by_bin_seq)")
        assert [column["name"] for column in columns] == ["bin_id"]
    assert client.post(bin["url"]).status_code == 429
    url = f"/v1/bins/{bin['id']}/requests"
    params = {"limit": 100}
    for offset in (0, 100, 200):
        page = client.get(url, headers=bin["auth"], params=params).json()
        assert [item["id"] for item in page["items"]] == ids[offset : offset + 100]
        params["cursor"] = page["next_cursor"]
    assert page["next_cursor"] is None


def test_clear_requires_owner_and_preserves_bins(client, bin):
    url = f"/v1/bins/{bin['id']}/requests"
    ids = seed(bin, 2)
    other = client.post("/v1/bins", json={}).json()
    other_auth = {"Authorization": f"Bearer {other['token']}"}
    other_id = client.post(other["url"]).json()["id"]
    assert client.delete(url).status_code == 401
    assert client.delete(url, headers=other_auth).status_code == 404
    assert len(client.get(url, headers=bin["auth"]).json()["items"]) == 2
    for _ in range(2):
        response = client.delete(url, headers=bin["auth"])
        assert (response.status_code, response.content) == (204, b"")
    assert client.get(url, headers=bin["auth"]).json() == {"items": [], "next_cursor": None}
    assert client.get(f"{url}/{ids[0]}", headers=bin["auth"]).status_code == 404
    other_url = f"/v1/bins/{other['id']}/requests/{other_id}"
    assert client.get(other_url, headers=other_auth).status_code == 200
    assert client.post(bin["url"]).status_code == 200


def test_default_page_and_exact_last_page_exclude_late_arrivals(client, bin):
    url = f"/v1/bins/{bin['id']}/requests"
    ids = seed(bin, 50) + seed(bin, 1, "2024-01-01T00:00:00+00:00")
    page = client.get(url, headers=bin["auth"]).json()
    assert [item["id"] for item in page["items"]] == ids[:50]
    assert isinstance(page["next_cursor"], str)
    seed(bin, 1)
    seed(bin, 1, "2024-01-01T00:00:00+00:00")
    assert client.post(bin["url"]).status_code == 200
    params = {"cursor": page["next_cursor"], "limit": 1}
    last = client.get(url, headers=bin["auth"], params=params).json()
    assert [item["id"] for item in last["items"]] == ids[50:]
    assert last["next_cursor"] is None


def test_invalid_paging_requires_auth_and_returns_422(client, bin):
    url = f"/v1/bins/{bin['id']}/requests"
    for limit in (0, 101, "abc", 1.5):
        assert client.get(url, headers=bin["auth"], params={"limit": limit}).status_code == 422
    assert client.get(f"{url}?cursor=!").status_code == 401
    wrong = {"Authorization": "Bearer wrong"}
    assert client.get(f"{url}?cursor=!", headers=wrong).status_code == 404
    seed(bin, 2)
    cursor = client.get(f"{url}?limit=1", headers=bin["auth"]).json()["next_cursor"]
    modified = cursor[:-1] + ("a" if cursor[-1] != "a" else "b")
    for bad in ("", "!", "x" * 5000, cursor[:-1] + "ą", modified):
        response = client.get(url, headers=bin["auth"], params={"cursor": bad})
        assert response.status_code == 422 and response.json()["detail"]
    other = client.post("/v1/bins", json={}).json()
    other_url = f"/v1/bins/{other['id']}/requests"
    other_auth = {"Authorization": f"Bearer {other['token']}"}
    params = {"cursor": cursor}
    assert client.get(other_url, headers=other_auth, params=params).status_code == 422
    assert client.delete(url, headers=bin["auth"]).status_code == 204
    seed(bin, 2)
    assert client.get(url, headers=bin["auth"], params=params).status_code == 422
