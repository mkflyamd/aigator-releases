"""ChatGPT plan sign-in run: loopback callback, host ID, issued client, storage guard and sign-out."""
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from llm.subscriptions.chatgpt import oauth, signin, tokens

ISSUED_CLIENT = "oaiapp_issued_123"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"
REVOKE_URL = "https://auth.openai.com/oauth/revoke"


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


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unsigned_jwt(claims: dict) -> str:
    header = _b64url(json.dumps({"alg": "none"}).encode())
    return f"{header}.{_b64url(json.dumps(claims).encode())}.sig"


def _id_token(key, nonce: str, aud: str) -> str:
    now = int(time.time())
    claims = {"iss": "https://auth.openai.com", "aud": aud, "sub": "user-123", "iat": now,
              "exp": now + 600, "nonce": nonce, "email": "person@example.com"}
    header = _b64url(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT"}).encode())
    signing_input = f"{header}.{_b64url(json.dumps(claims).encode())}"
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def _jwks(key) -> dict:
    numbers = key.public_key().public_numbers()
    to_bytes = lambda v: v.to_bytes((v.bit_length() + 7) // 8, "big")
    return {"keys": [{"kty": "RSA", "kid": "k1", "alg": "RS256", "use": "sig",
                      "n": _b64url(to_bytes(numbers.n)), "e": _b64url(to_bytes(numbers.e))}]}


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _approve(query, **extra):
    params = {"code": "code-1", "state": query["state"], "client_id": ISSUED_CLIENT, **extra}
    urllib.request.urlopen(f"{query['redirect_uri']}?{urlencode(params)}").read()


def _get(jwks):
    documents = {
        oauth.DISCOVERY_URL: {"revocation_endpoint": REVOKE_URL, "jwks_uri": JWKS_URL},
        JWKS_URL: jwks,
    }
    return lambda url: documents[url]


def test_host_id_is_created_once_and_kept():
    vault = FakeVault()

    first = signin.host_id(vault)

    assert re.fullmatch(r"urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", first)
    assert signin.host_id(vault) == first


def test_callback_listener_is_loopback_and_delivers_the_query():
    listener = signin.CallbackListener("s1")
    try:
        host = urlparse(listener.redirect_uri).hostname
        assert host == "127.0.0.1"
        with urllib.request.urlopen(listener.redirect_uri + "?code=abc&state=s1") as response:
            assert response.status == 200
        assert listener.wait(timeout=5) == {"code": "abc", "state": "s1"}
    finally:
        listener.close()


def test_callback_listener_ignores_other_paths():
    listener = signin.CallbackListener("s1")
    try:
        base = listener.redirect_uri.rsplit("/auth/callback", 1)[0]
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(base + "/other?code=abc&state=s1")
        assert caught.value.code == 404
        with pytest.raises(oauth.OAuthError) as timed_out:
            listener.wait(timeout=0.2)
        assert timed_out.value.code == "sign_in_timed_out"
    finally:
        listener.close()


def test_sign_in_stores_the_issued_client_and_returns_the_account(signing_key):
    vault = FakeVault()
    store = tokens.TokenStore(vault=vault)
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["challenge"] = query["code_challenge"]
        seen["nonce"] = query["nonce"]
        seen["client_id"] = query["client_id"]
        seen["host_id"] = query["ext_agent_host_id"]
        _approve(query)

    def post(url, data):
        seen["verifier"] = data["code_verifier"]
        seen["exchange_client"] = data["client_id"]
        if data["client_id"] != ISSUED_CLIENT:
            return 401, {"error": "invalid_client"}
        access = _unsigned_jwt({"client_id": ISSUED_CLIENT, "aud": "https://api.openai.com/v1"})
        return 200, {"access_token": access, "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, seen["nonce"], ISSUED_CLIENT),
                     "scope": oauth.PLAN_SCOPE, "expires_in": 3600}

    account = signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                             host_id_value="urn:uuid:11111111-2222-4333-8444-555555555555", timeout=5)

    assert account == tokens.account_key("user-123")
    record = store.load(account)
    assert record["client_id"] == ISSUED_CLIENT
    assert record["refresh_token"] == "aigator-fake-api-key"
    assert record["email"] == "person@example.com"
    assert "user-123" not in account
    assert hashlib.sha256(seen["verifier"].encode("ascii")).digest() == \
        base64.urlsafe_b64decode(seen["challenge"] + "=" * (-len(seen["challenge"]) % 4))
    assert seen["client_id"] == oauth.REGISTRATION_CLIENT_ID
    assert seen["exchange_client"] == ISSUED_CLIENT


def test_a_first_sign_in_whose_callback_has_no_issued_client_is_incomplete(signing_key):
    store = tokens.TokenStore(vault=FakeVault())

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        urllib.request.urlopen(f"{query['redirect_uri']}?code=code-1&state={query['state']}").read()

    def post(url, data):
        raise AssertionError("the code must not be exchanged without an issued client")

    with pytest.raises(oauth.OAuthError) as caught:
        signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                       host_id_value="urn:uuid:h", timeout=5)

    assert caught.value.code == "registration_incomplete"


def test_the_callback_page_says_the_sign_in_did_not_finish_when_the_callback_carries_an_error():
    listener = signin.CallbackListener("s1")
    try:
        with urllib.request.urlopen(listener.redirect_uri + "?error=access_denied&state=s1") as response:
            page = response.read().decode("utf-8")
        assert listener.wait(timeout=5) == {"error": "access_denied", "state": "s1"}
    finally:
        listener.close()

    assert "didn't finish" in page
    assert "close this tab" not in page


def test_a_callback_with_a_wrong_state_never_completes_the_sign_in(signing_key):
    store = tokens.TokenStore(vault=FakeVault())

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"{query['redirect_uri']}?code=code-1&state=forged")
        assert refused.value.code == 400

    with pytest.raises(oauth.OAuthError) as caught:
        signin.sign_in(open_browser=open_browser, store=store, post=lambda u, d: (200, {}),
                       get=_get(_jwks(signing_key)), host_id_value="urn:uuid:h", timeout=1)

    assert caught.value.code == "sign_in_timed_out"
    assert store.load(tokens.account_key("user-123")) is None


def test_a_callback_for_another_attempt_is_refused_and_the_right_one_still_signs_in(signing_key):
    store = tokens.TokenStore(vault=FakeVault())
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["nonce"] = query["nonce"]
        seen["client_id"] = query["client_id"]
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"{query['redirect_uri']}?code=stray&state=forged")
        assert refused.value.code == 400
        _approve(query)

    def post(url, data):
        access = _unsigned_jwt({"client_id": ISSUED_CLIENT, "aud": "https://api.openai.com/v1"})
        return 200, {"access_token": access, "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, seen["nonce"], ISSUED_CLIENT),
                     "scope": oauth.PLAN_SCOPE, "expires_in": 3600}

    account = signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                             host_id_value="urn:uuid:11111111-2222-4333-8444-555555555555", timeout=5)

    assert account == tokens.account_key("user-123")
    assert store.load(account) is not None


def test_sign_in_without_the_plan_scope_is_refused(signing_key):
    store = tokens.TokenStore(vault=FakeVault())
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["nonce"] = query["nonce"]
        _approve(query)

    def post(url, data):
        return 200, {"access_token": _unsigned_jwt({"client_id": ISSUED_CLIENT}), "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, seen["nonce"], ISSUED_CLIENT),
                     "scope": "openid profile"}

    with pytest.raises(oauth.OAuthError) as caught:
        signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                       host_id_value="urn:uuid:h", timeout=5)

    assert caught.value.code == "plan_scope_missing"


def test_sign_in_refuses_to_store_without_an_os_vault(signing_key):
    vault = FakeVault(level="key-file")
    store = tokens.TokenStore(vault=vault)
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["nonce"] = query["nonce"]
        _approve(query)

    def post(url, data):
        return 200, {"access_token": _unsigned_jwt({"client_id": ISSUED_CLIENT}), "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, seen["nonce"], ISSUED_CLIENT),
                     "scope": oauth.PLAN_SCOPE}

    with pytest.raises(tokens.SubscriptionStorageError):
        signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                       host_id_value="urn:uuid:h", timeout=5)

    assert vault.items == {}


def test_sign_out_revokes_the_refresh_token_at_the_discovered_endpoint():
    store = tokens.TokenStore(vault=FakeVault())
    account = "subscription/chatgpt/abc"
    store.save(account, {"client_id": ISSUED_CLIENT, "refresh_token": "aigator-fake-api-key",
                         "access_token": "aigator-fake-api-key", "access_expires_at": time.time() + 3600})
    sent = {}

    def post(url, data):
        sent.update(url=url, data=data)
        return 200, {}

    confirmed = signin.revoke_account(store, account, post, _get(None))

    assert confirmed is True
    assert sent["url"] == REVOKE_URL
    assert sent["data"] == {"token": "aigator-fake-api-key", "token_type_hint": "refresh_token", "client_id": ISSUED_CLIENT}


def test_sign_out_reports_unconfirmed_when_the_network_fails():
    store = tokens.TokenStore(vault=FakeVault())
    account = "subscription/chatgpt/abc"
    store.save(account, {"client_id": ISSUED_CLIENT, "refresh_token": "aigator-fake-api-key",
                         "access_token": "aigator-fake-api-key", "access_expires_at": time.time() + 3600})

    def post(url, data):
        raise ConnectionError("offline")

    assert signin.revoke_account(store, account, post, _get(None)) is False
    assert store.load(account) is not None


def test_access_token_claims_are_read_without_trusting_them_for_auth():
    token = _unsigned_jwt({"client_id": ISSUED_CLIENT})

    assert oauth.access_token_claims(token)["client_id"] == ISSUED_CLIENT


class _LockCheckingVault(FakeVault):
    def __init__(self):
        super().__init__()
        self.locked_during_save = None

    def set_json(self, name, data):
        self.locked_during_save = tokens.lock_for(name).locked()
        super().set_json(name, data)


def test_sign_in_saves_the_account_while_holding_its_refresh_lock(signing_key):
    vault = _LockCheckingVault()
    store = tokens.TokenStore(vault=vault)
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["nonce"] = query["nonce"]
        seen["client_id"] = query["client_id"]
        _approve(query)

    def post(url, data):
        access = _unsigned_jwt({"client_id": ISSUED_CLIENT, "aud": "https://api.openai.com/v1"})
        return 200, {"access_token": access, "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, seen["nonce"], ISSUED_CLIENT),
                     "scope": oauth.PLAN_SCOPE, "expires_in": 3600}

    signin.sign_in(open_browser=open_browser, store=store, post=post, get=_get(_jwks(signing_key)),
                   host_id_value="urn:uuid:11111111-2222-4333-8444-555555555555", timeout=5)

    assert vault.locked_during_save is True


def _refused_exchange_run(signing_key, refusals):
    store = tokens.TokenStore(vault=FakeVault())
    authorizations, exchanges, nonce = [], [], {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        authorizations.append(query)
        nonce["value"] = query["nonce"]
        _approve(query)

    def post(url, data):
        exchanges.append(data)
        if len(exchanges) <= refusals:
            return 400, {"error": "invalid_grant", "error_description": "code not valid"}
        access = _unsigned_jwt({"client_id": ISSUED_CLIENT})
        return 200, {"access_token": access, "refresh_token": "aigator-fake-api-key",
                     "id_token": _id_token(signing_key, nonce["value"], ISSUED_CLIENT),
                     "scope": oauth.PLAN_SCOPE, "expires_in": 3600}

    def run():
        return signin.sign_in(open_browser=open_browser, store=store, post=post,
                              get=_get(_jwks(signing_key)), host_id_value="urn:uuid:h", timeout=5)

    return run, authorizations, exchanges


def test_a_refused_code_starts_one_new_authorization_with_the_issued_client(signing_key):
    run, authorizations, exchanges = _refused_exchange_run(signing_key, refusals=1)

    assert run()

    first, second = authorizations
    assert first["client_id"] == oauth.REGISTRATION_CLIENT_ID
    assert second["client_id"] == ISSUED_CLIENT
    assert "agent_name_hint" not in second
    assert second["state"] != first["state"]
    assert second["code_challenge"] != first["code_challenge"]
    assert exchanges[1]["client_id"] == ISSUED_CLIENT


def test_a_second_refused_code_ends_the_sign_in_with_openais_reason(signing_key):
    run, authorizations, _ = _refused_exchange_run(signing_key, refusals=2)

    with pytest.raises(oauth.OAuthError) as caught:
        run()

    assert caught.value.code == "invalid_grant"
    assert caught.value.description == "code not valid"
    assert len(authorizations) == 2
