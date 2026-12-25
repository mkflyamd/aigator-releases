"""The host-consent routes (spec section 7): the store route accepts only a signature this backend key made over the
digest it recomputes itself, and nothing a renderer can reach mints consent without that signature."""
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent.parent / "web"))

import security
from app import app
from mcp import consent
from routes import mcp_routes
from security import get_csrf_token

SHELL_KEY = "aigator-fake-api-key"
CSRF = {"X-CSRF-Token": get_csrf_token("testserver")}
KEY = {"X-AIGator-Shell-Key": SHELL_KEY}
CONSENT_KEY = "test-consent-key"
CID = "mcp-host"
DIGEST = "sha256:host-approval-digest"
BINARY = pathlib.Path("/usr/bin/npx")

CONN = {"id": CID, "transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"], "name": "Chrome"}


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", SHELL_KEY)
    monkeypatch.setattr(consent, "_KEY", CONSENT_KEY)
    monkeypatch.setattr(mcp_routes, "_stdio_connection", lambda cid: CONN)
    monkeypatch.setattr(consent, "resolve_binary", lambda command: BINARY)
    monkeypatch.setattr(consent, "host_approval", lambda conn, binary: DIGEST)


@pytest.fixture
def stored(monkeypatch):
    seen = {}

    def update(connection_id, mutate):
        target = {"id": connection_id}
        mutate(target)
        seen.update(target)
        return True

    from marketplace import mcp_service
    monkeypatch.setattr(mcp_service, "update_connection", update)
    return seen


def _post(body, headers):
    return TestClient(app, headers=headers).post(f"/api/config/mcp/{CID}/host-consent", json=body)


def test_a_valid_signature_stores_the_record_and_a_fresh_digest_is_returned(keyed, stored):
    sig = consent._signature(CID, DIGEST)
    r = _post({"digest": DIGEST, "signature": sig}, {**CSRF, **KEY})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "digest": DIGEST}
    record = stored["sandbox"]["host_consent"]
    assert record["digest"] == DIGEST and record["signature"] == sig


def test_a_forged_signature_is_refused_and_stores_nothing(keyed, stored):
    r = _post({"digest": DIGEST, "signature": "sha256:deadbeef"}, {**CSRF, **KEY})
    assert r.status_code == 403
    assert "signature" in r.json()["detail"].lower()
    assert stored == {}


def test_a_signature_over_a_stale_digest_is_refused_and_stores_nothing(keyed, stored):
    sig = consent._signature(CID, DIGEST)
    r = _post({"digest": "sha256:some-other-digest", "signature": sig}, {**CSRF, **KEY})
    assert r.status_code == 409
    assert stored == {}


def test_a_signature_made_with_another_key_is_refused(keyed, stored, monkeypatch):
    monkeypatch.setattr(consent, "_KEY", "a-different-key")
    sig = consent._signature(CID, DIGEST)
    monkeypatch.setattr(consent, "_KEY", CONSENT_KEY)
    r = _post({"digest": DIGEST, "signature": sig}, {**CSRF, **KEY})
    assert r.status_code == 403
    assert stored == {}


def test_the_store_route_needs_both_csrf_and_the_shell_key(keyed, stored):
    sig = consent._signature(CID, DIGEST)
    # No CSRF token: verify_csrf refuses before the handler runs.
    assert _post({"digest": DIGEST, "signature": sig}, KEY).status_code == 403
    # CSRF but no shell key: require_shell_key refuses.
    assert _post({"digest": DIGEST, "signature": sig}, CSRF).status_code == 403
    assert stored == {}


def test_the_preview_route_reads_the_stored_connection_and_never_trusts_the_caller(keyed):
    # The preview has no body; a renderer cannot pass a digest or text in. It only reads.
    r = TestClient(app, headers=KEY).get(f"/api/config/mcp/{CID}/host-consent/preview")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["digest"] == DIGEST
    assert body["connection_id"] == CID
    assert body["asks"] is True  # a key is present, so consent can be asked
    assert body["problem_code"] == ""  # a host server: the dialog is the right next step
    assert "launch" in body


def test_the_preview_says_a_containable_server_needs_no_host_dialog(keyed):
    # A server that can run in the sandbox has no host step. The preview says so in a machine-readable code, so the
    # renderer never has to match the English sentence to know "not a host server" from a real error.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(consent, "needs_consent", lambda conn: "")
    try:
        r = TestClient(app, headers=KEY).get(f"/api/config/mcp/{CID}/host-consent/preview")
    finally:
        monkeypatch.undo()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["runs_on_host"] is False
    assert body["problem_code"] == "containable"
    assert body["problem"]


def test_a_stored_consent_starts_the_server_and_a_refusal_starts_nothing(keyed, stored, monkeypatch):
    import time
    started = []
    monkeypatch.setattr(mcp_routes, "_connect_after_preparation", lambda cid: started.append(cid))
    sig = consent._signature(CID, DIGEST)
    assert _post({"digest": DIGEST, "signature": "forged"}, {**CSRF, **KEY}).status_code == 403
    time.sleep(0.05)
    assert started == []
    assert _post({"digest": DIGEST, "signature": sig}, {**CSRF, **KEY}).status_code == 200
    deadline = time.monotonic() + 2
    while not started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert started == [CID]  # approving the dialog is the user asking for it to run: the row must not wait for a second click


def test_a_stored_consent_clears_the_failure_left_by_the_refused_start(keyed, monkeypatch):
    # The sandbox refusing the first start leaves a connect_error on the row. Once the user allows the server it is
    # no longer failed: left in place, the row keeps reading as failed (red) until the background connect replaces it.
    row = {"id": CID, "connect_error": "linear: subprocess closed stdout\nAccess is denied.", "connect_status": "failed"}

    def update(connection_id, mutate):
        mutate(row)
        return True

    from marketplace import mcp_service
    monkeypatch.setattr(mcp_service, "update_connection", update)
    monkeypatch.setattr(mcp_routes, "_connect_after_preparation", lambda cid: None)
    sig = consent._signature(CID, DIGEST)
    assert _post({"digest": DIGEST, "signature": sig}, {**CSRF, **KEY}).status_code == 200
    assert "connect_error" not in row
    assert row["sandbox"]["host_consent"]["digest"] == DIGEST
