import pytest
from app import app
from fastapi.testclient import TestClient
from partner_sdk.store import store

ORIGIN = "https://synapse.example"


@pytest.fixture(autouse=True)
def _reset_store():
    store.reset()
    yield
    store.reset()


@pytest.fixture
def client():
    return TestClient(app)


def preflight(client, path, origin, method="POST", private=True):
    headers = {
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": "authorization, content-type, x-gator-sdk",
    }
    if private:
        headers["Access-Control-Request-Private-Network"] = "true"
    return client.options(path, headers=headers)


def pair(client):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    store.resolve(r.json()["id"], True)
    token = client.get(
        f"/api/sdk/pair/status/{r.json()['id']}", headers={"Origin": ORIGIN}
    ).json()["token"]
    return {"Authorization": f"Bearer {token}", "Origin": ORIGIN}


def test_pair_preflight_allows_any_origin_and_private_network(client):
    r = preflight(client, "/api/sdk/pair/request", ORIGIN)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == ORIGIN
    assert r.headers["access-control-allow-private-network"] == "true"
    allowed = r.headers["access-control-allow-headers"].lower()
    assert "x-gator-sdk" in allowed and "authorization" in allowed
    assert "x-csrf-token" not in allowed
    assert "POST" in r.headers["access-control-allow-methods"]
    assert r.headers["access-control-max-age"] == "600"
    assert "origin" in r.headers["vary"].lower()


def test_private_network_header_only_when_asked(client):
    r = preflight(client, "/api/sdk/pair/request", ORIGIN, private=False)
    assert "access-control-allow-private-network" not in r.headers


def test_pair_response_carries_allow_origin(client):
    r = client.get("/api/sdk/pair/ping", headers={"Origin": ORIGIN})
    assert r.headers["access-control-allow-origin"] == ORIGIN


def test_unpaired_origin_gets_no_cors_on_other_routes(client):
    r = preflight(client, "/api/sdk/context", ORIGIN, method="GET")
    assert r.status_code == 204
    assert "access-control-allow-origin" not in r.headers
    assert "access-control-allow-private-network" not in r.headers


def test_paired_origin_is_allowed(client):
    headers = pair(client)
    assert preflight(client, "/api/sdk/context", ORIGIN).headers["access-control-allow-origin"] == ORIGIN
    r = client.get("/api/sdk/context", headers=headers)
    assert r.headers["access-control-allow-origin"] == ORIGIN
    other = preflight(client, "/api/sdk/context", "https://evil.example")
    assert "access-control-allow-origin" not in other.headers


def test_shell_routes_never_get_cors(client):
    pair(client)
    r = preflight(client, "/api/sdk/shell/poll", ORIGIN)
    assert "access-control-allow-origin" not in r.headers


def test_other_routes_are_untouched(client):
    r = client.get("/api/csrf", headers={"Origin": ORIGIN})
    assert "access-control-allow-origin" not in r.headers
