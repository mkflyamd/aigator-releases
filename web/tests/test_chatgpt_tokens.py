"""ChatGPT plan tokens: vault guard, serialized rotating refresh, discovery pinning and revocation."""
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from llm.subscriptions.chatgpt import oauth, tokens

CLIENT_ID = "oaiapp_test_client"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"


class FakeVault:
    def __init__(self, level="os-vault"):
        self.level = level
        self.items = {}

    def protection_level(self):
        return self.level

    def set_json(self, name, data):
        self.items[name] = dict(data)

    def get_json(self, name):
        item = self.items.get(name)
        return dict(item) if item is not None else None

    def delete(self, name):
        self.items.pop(name, None)


def _record(access_expires_at, refresh_token="aigator-fake-api-key"):
    return {
        "email": "person@example.com",
        "issuer": "https://auth.openai.com",
        "subject": "user-123",
        "client_id": CLIENT_ID,
        "host_id": "urn:uuid:h",
        "id_token": "aigator-fake-api-key",
        "access_token": "aigator-fake-api-key",
        "refresh_token": refresh_token,
        "scopes": oauth.PLAN_SCOPE.split(),
        "access_expires_at": access_expires_at,
    }


def test_tokens_are_refused_when_the_vault_is_not_an_os_vault():
    store = tokens.TokenStore(vault=FakeVault(level="key-file"))

    with pytest.raises(tokens.SubscriptionStorageError) as caught:
        store.save("subscription/chatgpt/abc", _record(time.time() + 3600))

    assert str(caught.value) == "can't store your sign-in securely on this computer"


def test_tokens_are_saved_and_loaded_from_the_vault():
    vault = FakeVault()
    store = tokens.TokenStore(vault=vault)

    store.save("subscription/chatgpt/abc", _record(time.time() + 3600))

    assert store.load("subscription/chatgpt/abc")["refresh_token"] == "aigator-fake-api-key"


def test_account_name_never_contains_the_subject():
    name = tokens.account_key("user-123@example.com")

    assert name.startswith("subscription/chatgpt/")
    assert "example" not in name and "user-123" not in name


def test_fresh_access_token_is_used_without_a_network_call():
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() + 3600))
    calls = []

    def post(url, data):
        calls.append(url)
        return 200, {}

    record = tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert record["access_token"] == "aigator-fake-api-key"
    assert calls == []


@pytest.mark.parametrize("seconds_left, refreshes", [(301, False), (299, True)])
def test_access_token_refreshes_once_it_is_within_five_minutes_of_expiry(seconds_left, refreshes):
    store = tokens.TokenStore(vault=FakeVault())
    current = time.time()
    store.save("acct", _record(current + seconds_left))
    calls = []

    def post(url, data):
        calls.append(url)
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "expires_in": 3600}

    tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=current)

    assert (calls == [TOKEN_URL]) is refreshes


def test_expired_access_token_refreshes_and_persists_the_rotated_refresh_token():
    vault = FakeVault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct", _record(time.time() - 1))
    writes = []
    save = vault.set_json

    def record_write(name, data):
        writes.append(dict(data))
        save(name, data)

    vault.set_json = record_write
    sent = {}

    def post(url, data):
        sent.update(url=url, data=data)
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "expires_in": 3600,
                     "token_type": "Bearer"}

    current = time.time()
    tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=current)

    assert len(writes) == 1 and writes[0]["access_expires_at"] == current + 3600
    assert store.load("acct")["access_expires_at"] == current + 3600
    assert sent["data"] == {
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": "aigator-fake-api-key",
        "resource": "https://api.openai.com/v1",
    }


def test_concurrent_refreshes_make_one_network_call():
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() - 1))
    calls = []
    results = []

    def post(url, data):
        calls.append(data["refresh_token"])
        time.sleep(0.05)
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "expires_in": 3600}

    def worker():
        results.append(tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())["access_token"])

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls == ["aigator-fake-api-key"]
    assert results == ["aigator-fake-api-key", "aigator-fake-api-key"]


@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_reused", "refresh_token_expired"])
def test_terminal_refresh_error_clears_the_account(code):
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() - 1))

    def post(url, data):
        return 400, {"error": code}

    with pytest.raises(tokens.SignInRequired):
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert store.load("acct") is None


def test_only_a_reused_refresh_token_is_flagged_as_a_possible_dropped_refresh():
    def sign_in_required(code):
        store = tokens.TokenStore(vault=FakeVault())
        store.save("acct", _record(time.time() - 1))
        with pytest.raises(tokens.SignInRequired) as caught:
            tokens.ensure_fresh_access(store, "acct", lambda url, data: (400, {"error": code}), TOKEN_URL, now=time.time())
        return caught.value

    assert sign_in_required("refresh_token_reused").reused is True
    assert sign_in_required("invalid_grant").reused is False


def test_network_failure_keeps_the_account():
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() - 1))

    def post(url, data):
        raise ConnectionError("offline")

    with pytest.raises(ConnectionError):
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert store.load("acct")["refresh_token"] == "aigator-fake-api-key"


def test_a_temporary_refresh_error_keeps_the_account_for_the_next_try():
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() - 1))

    def post(url, data):
        return 503, {"error": "temporarily_unavailable"}

    with pytest.raises(oauth.OAuthError) as caught:
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert caught.value.code == "temporarily_unavailable"
    assert store.load("acct")["refresh_token"] == "aigator-fake-api-key"


def test_discovery_endpoints_must_stay_on_openai_auth_host():
    def get(url):
        return {"revocation_endpoint": "https://evil.example.com/revoke",
                "jwks_uri": "https://auth.openai.com/.well-known/jwks.json"}

    with pytest.raises(oauth.OAuthError):
        oauth.load_discovery(get)


def test_revocation_posts_the_refresh_token_to_the_discovered_endpoint():
    sent = {}

    def get(url):
        return {"revocation_endpoint": "https://auth.openai.com/oauth/revoke",
                "jwks_uri": "https://auth.openai.com/.well-known/jwks.json"}

    def post(url, data):
        sent.update(url=url, data=data)
        return 200, {}

    discovery = oauth.load_discovery(get)
    assert oauth.revoke(post, discovery, refresh_token="aigator-fake-api-key", client_id=CLIENT_ID) is True
    assert sent["url"] == "https://auth.openai.com/oauth/revoke"
    assert sent["data"] == {"token": "aigator-fake-api-key", "token_type_hint": "refresh_token", "client_id": CLIENT_ID}


def test_revocation_reports_failure_when_not_confirmed():
    discovery = {"revocation_endpoint": "https://auth.openai.com/oauth/revoke",
                 "jwks_uri": "https://auth.openai.com/.well-known/jwks.json"}

    assert oauth.revoke(lambda url, data: (500, {}), discovery, refresh_token="aigator-fake-api-key", client_id=CLIENT_ID) is False


def test_a_rotated_refresh_token_that_cannot_be_saved_asks_for_sign_in_again():
    vault = FakeVault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct", _record(time.time() - 1))

    def refuse(name, data):
        raise OSError("vault is locked")

    vault.set_json = refuse

    def post(url, data):
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key",
                     "expires_in": 3600, "token_type": "Bearer"}

    with pytest.raises(tokens.SignInRequired):
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert store.load("acct") is None


def test_removing_an_account_is_logged_without_its_tokens(caplog):
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() + 3600))

    with caplog.at_level(logging.INFO, logger="llm.subscriptions.chatgpt.tokens"):
        store.delete("acct")

    assert "acct" in caplog.text
    assert "aigator-fake-api-key" not in caplog.text


def test_a_refresh_whose_account_was_removed_mid_flight_does_not_save_it_back():
    vault = FakeVault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct", _record(time.time() - 1))

    def post(url, data):
        vault.delete("acct")
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "expires_in": 3600}

    with pytest.raises(tokens.SignInRequired):
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert store.load("acct") is None


def test_a_terminal_refresh_error_keeps_a_sign_in_that_replaced_the_refreshed_one():
    store = tokens.TokenStore(vault=FakeVault())
    store.save("acct", _record(time.time() - 1))

    def post(url, data):
        replaced = _record(time.time() + 3600)
        replaced["refresh_token"] = None
        store.save("acct", replaced)
        return 400, {"error": "invalid_grant"}

    with pytest.raises(tokens.SignInRequired):
        tokens.ensure_fresh_access(store, "acct", post, TOKEN_URL, now=time.time())

    assert store.load("acct")["refresh_token"] is None
