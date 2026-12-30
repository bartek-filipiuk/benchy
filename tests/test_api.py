from collections import Counter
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


def request_count(client, bin):
    return client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()["request_count"]


def seed(bin, count):
    conn = db.connect()
    with conn:
        conn.executemany(
            "INSERT INTO requests VALUES (?, ?, '2026-01-01T00:00:00+00:00', 'POST', '/', '', '[]', '', 0)",
            [(f"old-{i}", bin["id"]) for i in range(count)],
        )
    conn.close()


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
    assert client.delete(f"/v1/bins/{bin['id']}/requests", headers=wrong).status_code == 404
    assert client.delete(f"/v1/bins/{bin['id']}/requests").status_code == 401
    assert request_count(client, bin) == 1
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


def test_a_full_bin_refuses_captures(client, bin):
    assert {client.post(bin["url"]).status_code for _ in range(200)} == {200}
    for refused in (client.post(bin["url"]), client.put(f"{bin['url']}/any/path")):
        assert refused.status_code == 429
        assert refused.json()["detail"]
    assert client.post(bin["url"], content=b"x" * (MAX_BODY_BYTES + 1)).status_code == 413
    assert request_count(client, bin) == 200


def test_the_limit_holds_for_parallel_captures(client, bin):
    seed(bin, 195)
    with ThreadPoolExecutor(8) as pool:
        statuses = Counter(pool.map(lambda _: client.post(bin["url"]).status_code, range(40)))
    assert statuses == {200: 5, 429: 35}
    assert request_count(client, bin) == 200


def test_a_bin_over_the_limit_keeps_its_requests(client, bin):
    seed(bin, 250)
    assert client.post(bin["url"]).status_code == 429
    assert request_count(client, bin) == 250

    client.delete(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"])
    assert client.post(bin["url"]).status_code == 200


def test_emptying_a_bin_keeps_the_bin(client, bin):
    other = client.post("/v1/bins", json={}).json()
    other["auth"] = {"Authorization": f"Bearer {other['token']}"}
    client.post(other["url"])
    before = client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json()
    old_id = client.post(bin["url"]).json()["id"]

    url = f"/v1/bins/{bin['id']}/requests"
    emptied = client.delete(url, headers=bin["auth"])
    assert (emptied.status_code, emptied.content) == (204, b"")
    assert client.get(f"/v1/bins/{bin['id']}", headers=bin["auth"]).json() == before
    assert client.get(url, headers=bin["auth"]).json()["items"] == []
    assert client.get(f"{url}/{old_id}", headers=bin["auth"]).status_code == 404
    assert request_count(client, other) == 1

    assert client.post(bin["url"]).status_code == 200
    assert request_count(client, bin) == 1
