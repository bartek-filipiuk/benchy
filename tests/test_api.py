import pytest
from fastapi.testclient import TestClient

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
