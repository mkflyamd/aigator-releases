import pytest
from app import app
from fastapi.testclient import TestClient
from partner_sdk.store import MAX_ITEMS, Grant, _hash, store
from routes.partner_sdk import sse_frames
from security import get_csrf_token

ORIGIN = "https://synapse.example"
FAKE = "aigator-fake-api-key"


@pytest.fixture(autouse=True)
def _reset_store():
    store.reset()
    yield
    store.reset()


@pytest.fixture
def client():
    return TestClient(app)


def paired_headers(client, origin=ORIGIN):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": origin, "X-Gator-SDK": "1"},
    )
    assert r.status_code == 202
    pairing_id = r.json()["id"]
    assert store.resolve(pairing_id, True)
    status = client.get(f"/api/sdk/pair/status/{pairing_id}", headers={"Origin": origin}).json()
    return {"Authorization": f"Bearer {status['token']}", "Origin": origin}


def test_ping(client):
    assert client.get("/api/sdk/pair/ping").json() == {"gator": True}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Gator-SDK": "1"},
        {"Origin": ORIGIN},
        {"Origin": "null", "X-Gator-SDK": "1"},
        {"Origin": ORIGIN, "X-Gator-SDK": "0"},
    ],
)
def test_pair_request_needs_a_browser_origin_and_sdk_header(client, headers):
    r = client.post("/api/sdk/pair/request", json={"host_name": "Synapse"}, headers=headers)
    assert r.status_code == 403
    assert store.pending_approvals() == []


def test_pair_request_creates_a_pending_approval(client):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": " Synapse "},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    assert r.status_code == 202
    assert store.pending_approvals() == [
        {"id": r.json()["id"], "host_name": "Synapse", "origin": ORIGIN}
    ]


@pytest.mark.parametrize("host_name", ["   ", "", "x" * 81])
def test_bad_host_name_is_rejected(client, host_name):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": host_name},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    assert r.status_code == 422
    assert store.pending_approvals() == []


def test_status_is_unknown_for_another_origin(client):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    status = client.get(
        f"/api/sdk/pair/status/{r.json()['id']}", headers={"Origin": "https://evil.example"}
    )
    assert status.json() == {"state": "unknown"}


def test_context_requires_a_paired_token(client):
    assert client.get("/api/sdk/context").status_code == 401
    assert client.get("/api/sdk/context", headers={"Authorization": "Bearer aigator-fake-api-key"}).status_code == 401


def test_token_only_works_from_its_origin(client):
    headers = paired_headers(client)
    assert client.get("/api/sdk/context", headers=headers).status_code == 200
    headers["Origin"] = "https://evil.example"
    assert client.get("/api/sdk/context", headers=headers).status_code == 401


@pytest.mark.parametrize("origin", ["null", "", "http://synapse.example", "https://synapse.example:8443"])
def test_browser_request_with_a_non_matching_origin_is_rejected(client, origin):
    headers = paired_headers(client)
    headers["Origin"] = origin
    assert client.get("/api/sdk/context", headers=headers).status_code == 401


def test_request_without_an_origin_header_is_accepted_for_non_browser_callers(client):
    headers = paired_headers(client)
    del headers["Origin"]
    assert client.get("/api/sdk/context", headers=headers).status_code == 200


def test_scopes_are_enforced(client):
    store._grants[_hash(FAKE)] = Grant(ORIGIN, "Synapse", ("context:read",))
    headers = {"Authorization": f"Bearer {FAKE}", "Origin": ORIGIN}
    assert client.get("/api/sdk/context", headers=headers).status_code == 200
    r = client.post("/api/sdk/context/pin", json={"label": "x"}, headers=headers)
    assert r.status_code == 403
    assert "context:write" in r.json()["detail"]


def test_host_pin_round_trip(client):
    headers = paired_headers(client)
    r = client.post(
        "/api/sdk/context/pin",
        json={"label": "Job 4821", "url": "https://synapse.example/jobs/4821"},
        headers=headers,
    )
    assert r.status_code == 201
    item = r.json()
    assert item["source"] == "host" and item["label"] == "Job 4821"
    assert client.get("/api/sdk/context", headers=headers).json() == {"items": [item]}
    assert client.delete(f"/api/sdk/context/pin/{item['id']}", headers=headers).json() == {"ok": True}
    assert client.get("/api/sdk/context", headers=headers).json() == {"items": []}
    assert client.delete(f"/api/sdk/context/pin/{item['id']}", headers=headers).status_code == 404


def test_rail_page_pins_with_a_csrf_token(client):
    headers = {"X-CSRF-Token": get_csrf_token("testserver")}
    r = client.post("/api/sdk/context/pin", json={"label": "from rail"}, headers=headers)
    assert r.status_code == 201 and r.json()["source"] == "user"
    assert client.get("/api/sdk/context", headers=headers).json()["items"][0]["label"] == "from rail"


def test_wrong_csrf_token_is_rejected(client):
    r = client.post("/api/sdk/context/pin", json={"label": "x"}, headers={"X-CSRF-Token": "aigator-fake-api-key"})
    assert r.status_code == 403


def test_csrf_path_refuses_a_dns_rebound_host(client):
    host = "evil.example:8000"
    headers = {
        "Host": host,
        "Origin": "http://evil.example:8000",
        "X-CSRF-Token": get_csrf_token(host),
    }
    r = client.post("/api/sdk/context/pin", json={"label": "x"}, headers=headers)
    assert r.status_code == 403
    assert store.items() == []
    assert client.delete("/api/sdk/context/pin/abc", headers=headers).status_code == 403


def test_csrf_path_accepts_a_loopback_origin(client):
    host = "127.0.0.1:8000"
    headers = {
        "Host": host,
        "Origin": "http://127.0.0.1:8000",
        "X-CSRF-Token": get_csrf_token(host),
    }
    assert client.post("/api/sdk/context/pin", json={"label": "x"}, headers=headers).status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {"label": ""},
        {"label": "   "},
        {"label": "x" * 201},
        {"label": "x", "url": "javascript:alert(1)"},
        {"label": "x", "url": "https://a.example/" + "a" * 2000},
    ],
)
def test_pin_validation(client, body):
    headers = {"X-CSRF-Token": get_csrf_token("testserver")}
    assert client.post("/api/sdk/context/pin", json=body, headers=headers).status_code == 422


def test_full_shelf_is_a_409(client):
    for i in range(MAX_ITEMS):
        store.add_item(f"item {i}", "", "user")
    headers = {"X-CSRF-Token": get_csrf_token("testserver")}
    assert client.post("/api/sdk/context/pin", json={"label": "x"}, headers=headers).status_code == 409


def test_events_require_auth(client):
    assert client.get("/api/sdk/events").status_code == 401


async def test_events_stream_opens_with_a_token_and_unsubscribes_on_close():
    from routes.partner_sdk import events

    grant = Grant(ORIGIN, "Synapse", ("context:read",))
    response = await events(grant)
    assert response.status_code == 200
    assert response.media_type == "text/event-stream"
    stream = response.body_iterator
    assert await stream.__anext__() == ": connected\n\n"
    assert len(store._subscribers) == 1
    await stream.aclose()
    assert store._subscribers == set()


async def test_events_return_200_with_a_valid_token_and_clean_up_on_disconnect():
    # TestClient would wait forever for the endless stream, so drive the ASGI app directly.
    import asyncio

    token = "aigator-fake-api-key"
    store._grants[_hash(token)] = Grant(ORIGIN, "Synapse", ("context:read",))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/sdk/events",
        "raw_path": b"/api/sdk/events",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:8000"),
            (b"origin", ORIGIN.encode()),
            (b"authorization", f"Bearer {token}".encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    sent = []
    connected = asyncio.Event()

    async def receive():
        await connected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            connected.set()

    await asyncio.wait_for(app(scope, receive, send), 5)
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert (b"content-type", b"text/event-stream; charset=utf-8") in sent[0]["headers"]
    assert store._subscribers == set()


async def test_sse_frames_emit_events_and_heartbeats():
    q = store.subscribe()
    item = store.add_item("Job 4821", "", "host")
    frames = sse_frames(q, heartbeat_s=0.01)
    first = await frames.__anext__()
    assert first.startswith("data: ") and first.endswith("\n\n") and item["id"] in first
    assert await frames.__anext__() == ": ping\n\n"
    await frames.aclose()
    store.unsubscribe(q)
