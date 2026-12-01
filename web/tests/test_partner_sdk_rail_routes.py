import pytest
import security
from app import app
from fastapi.testclient import TestClient
from partner_sdk import windows
from partner_sdk.store import store
from security import get_csrf_token

ORIGIN = "https://synapse.example"
FAKE = "aigator-fake-api-key"
RECT = {"left": 100, "top": 50, "right": 900, "bottom": 650}


@pytest.fixture(autouse=True)
def _reset_store():
    store.reset()
    yield
    store.reset()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def csrf():
    return {"X-CSRF-Token": get_csrf_token("testserver")}


@pytest.fixture
def fake_windows(monkeypatch):
    state = {"fg": 4242, "host": {"alive": True, "minimized": False, "rect": RECT}}
    monkeypatch.setattr(windows, "capture_foreground", lambda exclude, api=None: state["fg"])
    monkeypatch.setattr(windows, "host_state", lambda hwnd, api=None: state["host"])
    return state


def paired_headers(client):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    assert store.resolve(r.json()["id"], True)
    token = client.get(
        f"/api/sdk/pair/status/{r.json()['id']}", headers={"Origin": ORIGIN}
    ).json()["token"]
    return {"Authorization": f"Bearer {token}", "Origin": ORIGIN}


def test_rail_open_needs_a_paired_token(client, fake_windows):
    assert client.post("/api/sdk/rail/open").status_code == 401


def test_rail_open_remembers_the_host_and_queues_a_command(client, csrf, fake_windows):
    assert client.post("/api/sdk/rail/open", headers=paired_headers(client)).json() == {"ok": True}
    polled = client.post("/api/sdk/shell/poll", headers=csrf).json()
    assert polled["commands"] == [{"type": "rail.open"}]
    assert polled["host"] == {"alive": True, "minimized": False, "rect": RECT}
    assert client.post("/api/sdk/shell/poll", headers=csrf).json()["commands"] == []


def test_rail_open_without_a_foreground_window_is_a_409(client, csrf, fake_windows):
    fake_windows["fg"] = None
    assert client.post("/api/sdk/rail/open", headers=paired_headers(client)).status_code == 409
    assert client.post("/api/sdk/shell/poll", headers=csrf).json()["commands"] == []


def test_rail_close_queues_a_command_and_forgets_the_host(client, csrf, fake_windows):
    headers = paired_headers(client)
    client.post("/api/sdk/rail/open", headers=headers)
    client.post("/api/sdk/shell/poll", headers=csrf)
    assert client.post("/api/sdk/rail/close", headers=headers).json() == {"ok": True}
    polled = client.post("/api/sdk/shell/poll", headers=csrf).json()
    assert polled["commands"] == [{"type": "rail.close"}]
    assert polled["host"] is None


def test_poll_reports_a_closed_host_once_then_forgets_it(client, csrf, fake_windows):
    client.post("/api/sdk/rail/open", headers=paired_headers(client))
    fake_windows["host"] = {"alive": False, "minimized": False, "rect": None}
    assert client.post("/api/sdk/shell/poll", headers=csrf).json()["host"]["alive"] is False
    assert client.post("/api/sdk/shell/poll", headers=csrf).json()["host"] is None


def test_poll_lists_pending_approvals_and_approve_issues_the_token(client, csrf):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    pairing_id = r.json()["id"]
    approvals = client.post("/api/sdk/shell/poll", headers=csrf).json()["approvals"]
    assert approvals == [{"id": pairing_id, "host_name": "Synapse", "origin": ORIGIN}]
    ok = client.post("/api/sdk/shell/approve", json={"id": pairing_id, "allow": True}, headers=csrf)
    assert ok.json() == {"ok": True}
    status = client.get(f"/api/sdk/pair/status/{pairing_id}", headers={"Origin": ORIGIN}).json()
    assert status["state"] == "approved" and status["token"]


def test_denying_leaves_no_token(client, csrf):
    r = client.post(
        "/api/sdk/pair/request",
        json={"host_name": "Synapse"},
        headers={"Origin": ORIGIN, "X-Gator-SDK": "1"},
    )
    pairing_id = r.json()["id"]
    client.post("/api/sdk/shell/approve", json={"id": pairing_id, "allow": False}, headers=csrf)
    status = client.get(f"/api/sdk/pair/status/{pairing_id}", headers={"Origin": ORIGIN}).json()
    assert status == {"state": "denied"}


def test_approving_an_unknown_request_is_a_404(client, csrf):
    r = client.post("/api/sdk/shell/approve", json={"id": "nope", "allow": True}, headers=csrf)
    assert r.status_code == 404


@pytest.mark.parametrize("path", ["/api/sdk/shell/poll", "/api/sdk/shell/approve"])
def test_shell_routes_need_the_csrf_token(client, path):
    assert client.post(path, json={"id": "x", "allow": True}).status_code == 403


def test_shell_routes_are_not_open_to_other_origins(client, csrf):
    headers = {**csrf, "Origin": "https://evil.example"}
    assert client.post("/api/sdk/shell/poll", headers=headers).status_code == 403


def test_shell_routes_honour_the_shell_key(client, csrf, monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", FAKE)
    assert client.post("/api/sdk/shell/poll", headers=csrf).status_code == 403
    headers = {**csrf, "X-AIGator-Shell-Key": FAKE}
    assert client.post("/api/sdk/shell/poll", headers=headers).status_code == 200


def test_apps_lists_only_context_and_outlook(client):
    r = client.get("/api/sdk/apps", headers=paired_headers(client))
    assert r.json() == [{"id": "context", "label": "Context"}, {"id": "outlook", "label": "Outlook"}]


def test_apps_need_a_paired_token(client):
    assert client.get("/api/sdk/apps").status_code == 401
    assert client.post("/api/sdk/apps/open", json={"app_id": "outlook"}).status_code == 401


def test_open_app_queues_a_pane_command(client, csrf):
    headers = paired_headers(client)
    assert client.post("/api/sdk/apps/open", json={"app_id": "outlook"}, headers=headers).json() == {"ok": True}
    polled = client.post("/api/sdk/shell/poll", headers=csrf).json()
    assert polled["commands"] == [{"type": "pane.open", "app_id": "outlook"}]


def test_open_app_rejects_unknown_ids(client, csrf):
    r = client.post("/api/sdk/apps/open", json={"app_id": "teams"}, headers=paired_headers(client))
    assert r.status_code == 404
    assert client.post("/api/sdk/shell/poll", headers=csrf).json()["commands"] == []


def test_shell_layout_publishes_the_inset_to_subscribers(client, csrf):
    queue = store.subscribe()
    assert client.post("/api/sdk/shell/layout", json={"inset": 476}, headers=csrf).json() == {
        "ok": True
    }
    assert queue.get_nowait() == {"type": "layout", "inset": 476}


def test_shell_layout_rejects_a_negative_inset(client, csrf):
    assert client.post("/api/sdk/shell/layout", json={"inset": -1}, headers=csrf).status_code == 422


def test_shell_layout_honours_the_shell_key(client, csrf, monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", FAKE)
    assert client.post("/api/sdk/shell/layout", json={"inset": 1}, headers=csrf).status_code == 403


def test_shell_handoff_shelves_the_pin_and_tells_the_composer(client, csrf):
    queue = store.subscribe()
    body = {"label": "Quarterly numbers", "url": "https://outlook.office.com/mail/inbox/id/x"}
    r = client.post("/api/sdk/shell/handoff", json=body, headers=csrf)
    assert r.status_code == 201
    item = r.json()
    assert store.items() == [item] and item["label"] == "Quarterly numbers"
    assert queue.get_nowait()["type"] == "context"
    assert queue.get_nowait() == {"type": "composer", "item": item}


def test_shell_handoff_rejects_a_non_http_url(client, csrf):
    body = {"label": "x", "url": "javascript:alert(1)"}
    assert client.post("/api/sdk/shell/handoff", json=body, headers=csrf).status_code == 422


def test_shell_handoff_honours_the_shell_key(client, csrf, monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", FAKE)
    assert client.post("/api/sdk/shell/handoff", json={"label": "x"}, headers=csrf).status_code == 403
