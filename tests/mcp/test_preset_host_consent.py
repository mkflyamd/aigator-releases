"""A preset's local server (Google Workspace) has no stored connection, so its host consent lives with its spawn spec.
The dialog's preview and store routes must resolve the preset id, and the next spawn must find the stored consent."""
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent.parent / "web"))

import config
import security
from app import app
from mcp import consent
from routes import mcp_routes
from security import get_csrf_token

SHELL_KEY = "aigator-fake-api-key"
HEADERS = {"X-CSRF-Token": get_csrf_token("testserver"), "X-AIGator-Shell-Key": SHELL_KEY}
COMMAND, ARGS, URL = "uvx", ["workspace-mcp", "--transport", "streamable-http"], "http://127.0.0.1:8080/mcp"
BINARY = pathlib.Path("/usr/bin/uvx")
DIGEST = "sha256:host-approval-digest"


@pytest.fixture
def cfg(monkeypatch):
    state = {"mcp_spawn_specs": {}}
    monkeypatch.setattr(config, "load_config", lambda: state)

    def update(mutate):
        mutate(state)
        return state

    monkeypatch.setattr(config, "update_config", update)
    monkeypatch.setattr(security, "_SHELL_KEY", SHELL_KEY)
    monkeypatch.setattr(consent, "_KEY", "test-consent-key")
    monkeypatch.setattr(consent, "resolve_binary", lambda command: BINARY)
    monkeypatch.setattr(consent, "host_approval", lambda conn, binary: DIGEST)
    monkeypatch.setattr(mcp_routes, "_load_connections", lambda: [])
    return state


def _preset_id():
    return mcp_routes._host_connection(COMMAND, ARGS, {}, URL)["id"]


def test_the_spec_is_saved_before_the_start_so_the_dialog_can_find_the_preset(cfg, monkeypatch):
    from marketplace import mcp_service
    monkeypatch.setattr(mcp_service, "host_start", lambda _c: (_ for _ in ()).throw(
        mcp_service.StartRefused("needs consent", needs_host_consent=True)))
    monkeypatch.setattr(mcp_routes, "_release_port", lambda _p: "")
    r = TestClient(app, headers=HEADERS).post("/api/config/mcp/presets/spawn", json={
        "name": "google", "transport": "http", "command": COMMAND, "args": ARGS, "url": URL})
    assert r.json()["connection_id"] == _preset_id()
    assert r.json()["ok"] is False
    assert mcp_routes._preset_connection(_preset_id())["args"] == ARGS


def test_the_preview_route_resolves_a_preset_id(cfg):
    mcp_routes._save_spawn_spec(COMMAND, ARGS, {}, URL)
    r = TestClient(app, headers=HEADERS).get(f"/api/config/mcp/{_preset_id()}/host-consent/preview")
    assert r.status_code == 200, r.text
    assert r.json()["connection_id"] == _preset_id() and r.json()["runs_on_host"] is True


def test_an_unknown_preset_id_is_still_not_found(cfg):
    r = TestClient(app, headers=HEADERS).get("/api/config/mcp/preset:nope/host-consent/preview")
    assert r.status_code == 404


def test_the_store_route_keeps_a_preset_consent_with_its_spec_and_does_not_try_to_connect_it(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(mcp_routes, "_connect_after_preparation", lambda cid: started.append(cid))
    mcp_routes._save_spawn_spec(COMMAND, ARGS, {}, URL)
    sig = consent._signature(_preset_id(), DIGEST)
    r = TestClient(app, headers=HEADERS).post(
        f"/api/config/mcp/{_preset_id()}/host-consent", json={"digest": DIGEST, "signature": sig})
    assert r.status_code == 200, r.text
    assert mcp_routes._host_connection(COMMAND, ARGS, {}, URL)["sandbox"]["host_consent"]["signature"] == sig
    assert started == []


def test_saving_the_spec_again_keeps_the_stored_consent(cfg):
    mcp_routes._save_spawn_spec(COMMAND, ARGS, {}, URL)
    mcp_routes._store_preset_consent(_preset_id(), {"digest": DIGEST, "signature": "s"})
    mcp_routes._save_spawn_spec(COMMAND, ARGS, {"K": "v"}, URL)
    assert mcp_routes._host_connection(COMMAND, ARGS, {"K": "v"}, URL)["sandbox"]["host_consent"]["signature"] == "s"
