import itertools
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
            "INSERT INTO requests"
            " VALUES (?, ?, '2026-01-01T00:00:00+00:00', 'POST', '/', '', '[]', '', 0)",
            [(f"old-{i}", bin["id"]) for i in range(count)],
        )
    conn.close()


def page(client, bin, **params):
    return client.get(f"/v1/bins/{bin['id']}/requests", params=params, headers=bin["auth"])


def walk(client, bin, limit, between=lambda: None):
    """The ids on each page, from the first page to the last."""
    got = page(client, bin, limit=limit).json()
    pages = [[item["id"] for item in got["items"]]]
    while got["next_cursor"] is not None:
        between()
        got = page(client, bin, limit=limit, cursor=got["next_cursor"]).json()
        pages.append([item["id"] for item in got["items"]])
    return pages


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
    assert [*itertools.chain(*walk(client, bin, 100))] == [f"old-{i}" for i in reversed(range(250))]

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


def test_lists_in_pages(client, bin):
    assert page(client, bin).json() == {"items": [], "next_cursor": None}

    ids = [client.post(bin["url"]).json()["id"] for _ in range(120)][::-1]
    first = page(client, bin).json()
    assert [item["id"] for item in first["items"]] == ids[:50]
    second = page(client, bin, limit=20, cursor=first["next_cursor"]).json()
    assert [item["id"] for item in second["items"]] == ids[50:70]
    assert walk(client, bin, 60) == [ids[:60], ids[60:]]


@pytest.mark.parametrize("step", [0, 1], ids=["same second", "moving clock"])
def test_a_walk_sees_each_request_once_while_new_ones_arrive(client, bin, monkeypatch, step):
    seconds = itertools.count(0, step)
    monkeypatch.setattr("benchy.main.now", lambda: f"2026-01-01T00:00:{next(seconds):02}+00:00")
    ids = [client.post(bin["url"]).json()["id"] for _ in range(30)][::-1]
    pages = walk(client, bin, 7, between=lambda: client.post(bin["url"]))
    assert [*itertools.chain(*pages)] == ids
    assert request_count(client, bin) == 34


TS = ":2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize("limit", ["0", "101", "abc"])
def test_refuses_a_bad_limit(client, bin, limit):
    refused = page(client, bin, limit=limit)
    assert refused.status_code == 422
    assert refused.json()["detail"]


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "garbage",
        "ż",
        "ff",
        f"1{TS}".encode().hex()[:-1],
        f"1{TS}".encode().hex().upper(),
        f" 1{TS}".encode().hex(),
        f"0{TS}".encode().hex(),
        f"-1{TS}".encode().hex(),
        f"9223372036854775808{TS}".encode().hex(),
        ("9" * 5000 + TS).encode().hex(),
        f"1{TS}".encode().hex()[:-2],
        f"1{TS}".encode().hex()[:-12],
        b"1:".hex(),
        b"1:hello".hex(),
        b"1:0001-01-01T00:00:00+14:00".hex(),
    ],
    ids=["empty", "garbage", "non-ascii", "not-utf8", "cut", "upper-case", "space"]
    + ["zero", "negative", "over-64-bit", "5000-digits", "cut-2", "cut-offset"]
    + ["no-timestamp", "text-timestamp", "other-offset"],
)
def test_refuses_a_bad_cursor(client, bin, cursor):
    # The untouched form is accepted, so each case is refused for its own defect.
    assert page(client, bin, cursor=f"1{TS}".encode().hex()).status_code == 200
    refused = page(client, bin, cursor=cursor)
    assert refused.status_code == 422
    assert refused.json()["detail"]


def test_a_cursor_from_before_an_emptying_gives_an_empty_last_page(client, bin):
    seed(bin, 3)
    cursor = page(client, bin, limit=1).json()["next_cursor"]
    client.delete(f"/v1/bins/{bin['id']}/requests", headers=bin["auth"])
    assert page(client, bin, cursor=cursor).json() == {"items": [], "next_cursor": None}
