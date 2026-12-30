import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

import secure_store
from app import app
import routes.auth as _auth_mod

_REAL_REVOKE_OAUTH = _auth_mod._revoke_oauth

FAKE = "aigator-fake-api-key"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def csrf_headers():
    from security import get_csrf_token

    return {"X-CSRF-Token": get_csrf_token("testserver")}


def _seed():
    secure_store.set_json("graph/token", {"access_token": FAKE})
    secure_store.set_json("slack/token", {"access_token": FAKE})
    secure_store.set_json("oauth/p1", {"id": "p1", "token": {"access_token": FAKE}})
    secure_store.set("config/jira_pat", FAKE)


@pytest.fixture(autouse=True)
def _restore_pat_state(monkeypatch):
    # /api/auth/clear pops the PAT env vars and in-memory config keys for the
    # whole process, so put them back or later tests lose them.
    import os

    import shared
    from config import _PAT_KEYS
    from routes.auth import _PAT_ENV

    for var in _PAT_ENV:
        if var in os.environ:
            monkeypatch.setenv(var, os.environ[var])
    saved = {k: shared.cfg[k] for k in _PAT_KEYS if k in shared.cfg}
    yield
    for k in _PAT_KEYS:
        shared.cfg.pop(k, None)
    shared.cfg.update(saved)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import routes.auth as auth

    monkeypatch.setattr(auth, "_revoke_slack", lambda tok: None)
    monkeypatch.setattr(auth, "_revoke_oauth", lambda rec: None)


def test_clear_requires_csrf(client):
    _seed()
    assert client.post("/api/auth/clear", json={"scope": "all"}).status_code == 403
    assert secure_store.get_json("graph/token")


def test_clear_all(client, csrf_headers):
    _seed()
    r = client.post("/api/auth/clear", json={"scope": "all"}, headers=csrf_headers)
    assert r.status_code == 200
    assert secure_store.list_names() == []


def _google_token(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path / "google"))
    (tmp_path / "google").mkdir()
    token = tmp_path / "google" / "a@example.test.json"
    token.write_text("{}")
    return token


def test_clear_all_signs_out_of_google(client, csrf_headers, tmp_path, monkeypatch):
    token = _google_token(tmp_path, monkeypatch)
    client.post("/api/auth/clear", json={"scope": "all"}, headers=csrf_headers)
    assert not token.exists()


def test_clear_other_scope_keeps_google_sign_in(client, csrf_headers, tmp_path, monkeypatch):
    token = _google_token(tmp_path, monkeypatch)
    client.post("/api/auth/clear", json={"scope": "slack"}, headers=csrf_headers)
    assert token.exists()


def test_google_sign_in_requires_csrf(client):
    assert client.post("/api/config/google/signin", json={"email": "a@example.test"}).status_code == 403


def test_google_sign_in_returns_the_helper_url(client, csrf_headers, monkeypatch):
    import routes.config_routes as routes

    asked = []
    monkeypatch.setattr(routes, "google_sign_in_url", lambda email: asked.append(email) or "https://accounts.google.com/o/oauth2/auth?a=1")
    r = client.post("/api/config/google/signin", json={"email": " A@Example.test "}, headers=csrf_headers)
    assert r.json() == {"url": "https://accounts.google.com/o/oauth2/auth?a=1"}
    assert asked == ["a@example.test"]
    assert client.post("/api/config/google/signin", json={"email": "nope"}, headers=csrf_headers).status_code == 400


def test_google_sign_in_without_a_connection_says_so(client, csrf_headers, monkeypatch):
    from mcp import manager

    monkeypatch.setattr(manager, "_load_connections", lambda: [])
    r = client.post("/api/config/google/signin", json={"email": "a@example.test"}, headers=csrf_headers)
    assert r.status_code == 502
    assert "not connected" in r.json()["detail"]


def test_clear_single_scope_leaves_others(client, csrf_headers):
    _seed()
    client.post("/api/auth/clear", json={"scope": "slack"}, headers=csrf_headers)
    assert secure_store.get_json("slack/token") is None
    assert secure_store.get_json("graph/token")


def test_clear_revokes_slack_best_effort_and_survives_failure(client, csrf_headers, monkeypatch):
    import routes.auth as auth

    calls = []
    monkeypatch.setattr(
        auth,
        "_revoke_slack",
        lambda tok: calls.append(tok) or (_ for _ in ()).throw(RuntimeError("net")),
    )
    _seed()
    r = client.post("/api/auth/clear", json={"scope": "slack"}, headers=csrf_headers)
    assert r.status_code == 200
    assert calls == [{"access_token": FAKE}]
    assert secure_store.get_json("slack/token") is None  # cleared locally even though revoke failed


def test_clear_invalid_scope_is_400(client, csrf_headers):
    assert client.post("/api/auth/clear", json={"scope": "nope"}, headers=csrf_headers).status_code == 400


def test_clear_pats_pops_environment(client, csrf_headers, monkeypatch):
    _seed()
    monkeypatch.setenv("JIRA_PAT_TOKEN", FAKE)
    monkeypatch.setenv("GITHUB_TOKEN", FAKE)
    r = client.post("/api/auth/clear", json={"scope": "pats"}, headers=csrf_headers)
    assert r.status_code == 200
    import os

    assert "JIRA_PAT_TOKEN" not in os.environ
    assert os.environ["GITHUB_TOKEN"] == FAKE  # the user's own variable, not ours to remove
    assert secure_store.get("config/jira_pat") is None
    assert secure_store.get_json("graph/token")


def test_clear_pats_also_drops_in_memory_config_copy(client, csrf_headers):
    import config
    import shared

    _seed()
    shared.cfg["jira_pat"] = FAKE
    client.post("/api/auth/clear", json={"scope": "pats"}, headers=csrf_headers)
    assert "jira_pat" not in shared.cfg
    config.save_config(shared.cfg)
    assert secure_store.get("config/jira_pat") is None


def test_revoke_oauth_refuses_non_https_endpoint(monkeypatch):
    import routes.auth as auth

    seen = []
    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda *a, **k: seen.append(a))
    with pytest.raises(ValueError):
        _REAL_REVOKE_OAUTH(
            {
                "provider": {"revocation_endpoint": "http://a.invalid/revoke"},
                "token": {"access_token": FAKE},
            }
        )
    assert seen == []


def test_revoke_oauth_posts_to_revocation_endpoint(monkeypatch):
    import routes.auth as auth

    real = _REAL_REVOKE_OAUTH  # the autouse fixture stubs the module attribute
    seen = []

    class _Resp:
        def read(self):
            return b""

    monkeypatch.setattr(
        auth.urllib.request,
        "urlopen",
        lambda req, timeout=0: seen.append((req.full_url, req.data)) or _Resp(),
    )
    real(
        {
            "provider": {"revocation_endpoint": "https://a.invalid/revoke", "client_id": "c"},
            "token": {"access_token": FAKE, "refresh_token": FAKE},
        }
    )
    assert [u for u, _ in seen] == ["https://a.invalid/revoke"] * 2
    assert b"refresh_token" in seen[0][1]


def test_provider_round_trips_revocation_endpoint():
    from oauth.provider import OAuthProvider

    p = OAuthProvider(
        id="p1",
        mode="static",
        authorize_url="https://a.invalid/auth",
        token_url="https://a.invalid/token",
        client_id="c",
        revocation_endpoint="https://a.invalid/revoke",
    )
    assert OAuthProvider.from_dict(p.to_dict()).revocation_endpoint == "https://a.invalid/revoke"


def test_clear_all_succeeds_when_the_vault_is_unavailable(client, csrf_headers, monkeypatch):
    _seed()

    def locked(blob):
        raise secure_store.SecureStoreError("vault unavailable")

    monkeypatch.setattr(secure_store, "_unprotect", locked)
    key_file = secure_store._key_file()
    key_file.write_text("x", encoding="ascii")
    monkeypatch.setattr(secure_store, "_MASTER", b"\x01" * 32)
    r = client.post("/api/auth/clear", json={"scope": "all"}, headers=csrf_headers)
    assert r.status_code == 200
    assert secure_store.list_names() == []
    assert not key_file.exists()
    assert secure_store._MASTER is None


def test_clear_scoped_keeps_key_file(client, csrf_headers):
    _seed()
    key_file = secure_store._key_file()
    key_file.write_text("x", encoding="ascii")
    client.post("/api/auth/clear", json={"scope": "slack"}, headers=csrf_headers)
    assert key_file.exists()


def test_failed_google_sign_in_start_is_logged(client, csrf_headers, monkeypatch, caplog):
    from mcp import manager

    monkeypatch.setattr(manager, "_load_connections", lambda: [])
    client.post("/api/config/google/signin", json={"email": "a@example.test"}, headers=csrf_headers)
    assert "Google sign-in did not start" in caplog.text


def test_google_sign_in_without_a_link_from_the_server_says_so(client, csrf_headers, monkeypatch):
    from mcp import manager

    class _Client:
        def call(self, tool, args):
            return "see https://example.test/nothing"

    monkeypatch.setattr(manager, "_load_connections", lambda: [{"name": "Google Workspace"}])
    monkeypatch.setattr(manager, "_client_for", lambda conn: _Client())
    r = client.post("/api/config/google/signin", json={"email": "a@example.test"}, headers=csrf_headers)
    assert r.status_code == 502
    assert "did not return a sign-in link" in r.json()["detail"]
