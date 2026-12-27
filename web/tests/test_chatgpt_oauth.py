"""ChatGPT plan sign-in: PKCE, authorize URL, callback checks, ID token and code exchange."""
import base64
import hashlib
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from llm.subscriptions.chatgpt import oauth

CLIENT_ID = "oaiapp_test_client"
REDIRECT = "http://127.0.0.1:1455/auth/callback"
PLAN_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_bytes(value: int) -> bytes:
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def _signed_jwt(key, claims, kid="k1"):
    header = {"alg": "RS256", "kid": kid, "typ": "JWT"}
    signing_input = _b64url(json.dumps(header).encode()) + "." + _b64url(json.dumps(claims).encode())
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return signing_input + "." + _b64url(signature)


def _jwks(key, kid="k1"):
    numbers = key.public_key().public_numbers()
    return {"keys": [{
        "kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
        "n": _b64url(_int_bytes(numbers.n)), "e": _b64url(_int_bytes(numbers.e)),
    }]}


def _claims(now, **overrides):
    claims = {
        "iss": "https://auth.openai.com",
        "aud": CLIENT_ID,
        "sub": "user-123",
        "iat": now,
        "exp": now + 600,
        "nonce": "nonce-1",
        "email": "person@example.com",
    }
    claims.update(overrides)
    return claims


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_pkce_challenge_is_s256_of_the_verifier():
    verifier, challenge = oauth.new_pkce()

    assert 43 <= len(verifier) <= 128
    expected = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    assert challenge == expected


def test_authorize_url_carries_the_registration_parameters():
    url = oauth.build_authorize_url(
        client_id="dynamic_agent_client",
        redirect_uri=REDIRECT,
        host_id="urn:uuid:11111111-2222-4333-8444-555555555555",
        state="state-1",
        nonce="nonce-1",
        code_challenge="challenge-1",
        agent_name_hint="AI Gator",
    )

    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://auth.openai.com/api/accounts/authorize"
    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    assert query["client_id"] == "dynamic_agent_client"
    assert query["agent_name_hint"] == "AI Gator"
    assert query["ext_agent_host_id"] == "urn:uuid:11111111-2222-4333-8444-555555555555"
    assert query["response_type"] == "code"
    assert query["redirect_uri"] == REDIRECT
    assert query["scope"] == PLAN_SCOPE
    assert query["resource"] == "https://api.openai.com/v1"
    assert query["state"] == "state-1"
    assert query["nonce"] == "nonce-1"
    assert query["code_challenge"] == "challenge-1"
    assert query["code_challenge_method"] == "S256"


def test_reauthorize_uses_saved_client_and_omits_registration_hint():
    url = oauth.build_authorize_url(
        client_id=CLIENT_ID,
        redirect_uri=REDIRECT,
        host_id="urn:uuid:h",
        state="s",
        nonce="n",
        code_challenge="c",
        login_hint="person@example.com",
        id_token_hint="aigator-fake-api-key",
    )

    query = {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}
    assert query["client_id"] == CLIENT_ID
    assert "agent_name_hint" not in query
    assert query["login_hint"] == "person@example.com"
    assert query["id_token_hint"] == "aigator-fake-api-key"


def test_callback_with_a_different_state_is_refused():
    with pytest.raises(oauth.OAuthError):
        oauth.code_from_callback({"code": "abc", "state": "other", "scope": PLAN_SCOPE}, expected_state="mine")


def test_callback_access_denied_returns_no_code():
    with pytest.raises(oauth.OAuthError) as caught:
        oauth.code_from_callback({"error": "access_denied", "state": "mine"}, expected_state="mine")

    assert caught.value.code == "access_denied"


def test_callback_with_matching_state_returns_the_code():
    assert oauth.code_from_callback({"code": "abc", "state": "mine", "scope": PLAN_SCOPE}, "mine") == "abc"


def test_plan_scope_is_required_for_plan_usage():
    assert oauth.has_plan_scope("openid chatgpt.tokens.use.direct")
    assert not oauth.has_plan_scope("openid profile email")


def test_valid_id_token_returns_its_claims(signing_key):
    now = int(time.time())
    token = _signed_jwt(signing_key, _claims(now))

    claims = oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="nonce-1", now=now)

    assert claims["sub"] == "user-123"


@pytest.mark.parametrize("overrides", [
    {"aud": "someone_else"},
    {"nonce": "other-nonce"},
    {"iss": "https://evil.example.com"},
    {"exp": 1},
])
def test_id_token_with_wrong_claims_is_refused(signing_key, overrides):
    now = int(time.time())
    token = _signed_jwt(signing_key, _claims(now, **overrides))

    with pytest.raises(oauth.OAuthError):
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="nonce-1", now=now)


def test_id_token_with_a_tampered_payload_is_refused(signing_key):
    now = int(time.time())
    token = _signed_jwt(signing_key, _claims(now))
    header, _payload, signature = token.split(".")
    forged = _b64url(json.dumps(_claims(now, sub="someone-else")).encode())

    with pytest.raises(oauth.OAuthError):
        oauth.verify_id_token(f"{header}.{forged}.{signature}", _jwks(signing_key),
                              client_id=CLIENT_ID, nonce="nonce-1", now=now)


def test_id_token_signed_by_another_key_is_refused(signing_key):
    now = int(time.time())
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _signed_jwt(other, _claims(now))

    with pytest.raises(oauth.OAuthError):
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="nonce-1", now=now)


def test_id_token_with_a_non_rs256_algorithm_is_refused(signing_key):
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "kid": "k1", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps(_claims(now)).encode())
    token = f"{header}.{payload}.{_b64url(b'not-a-signature')}"

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="nonce-1", now=now)

    assert caught.value.code == "unsupported_id_token_alg"


def test_id_token_whose_key_id_is_not_published_is_refused(signing_key):
    now = int(time.time())
    token = _signed_jwt(signing_key, _claims(now), kid="rotated-away")

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="nonce-1", now=now)

    assert caught.value.code == "unknown_id_token_key"


def test_a_callback_without_a_code_is_refused():
    with pytest.raises(oauth.OAuthError) as caught:
        oauth.code_from_callback({"state": "mine"}, expected_state="mine")

    assert caught.value.code == "missing_code"


def test_code_exchange_returns_tokens_and_sends_the_pkce_verifier():
    sent = {}

    def post(url, data):
        sent["url"] = url
        sent["data"] = data
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "id_token": "aigator-fake-api-key",
                     "token_type": "Bearer", "expires_in": 3600, "scope": PLAN_SCOPE}

    tokens = oauth.exchange_code(post, "https://auth.openai.com/api/accounts/oauth/token",
                                 client_id=CLIENT_ID, code="code-1", code_verifier="verifier-1",
                                 redirect_uri=REDIRECT)

    assert set(tokens) >= {"access_token", "refresh_token", "id_token"}
    assert sent["url"] == "https://auth.openai.com/api/accounts/oauth/token"
    assert sent["data"] == {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": "code-1",
        "code_verifier": "verifier-1",
        "redirect_uri": REDIRECT,
        "resource": "https://api.openai.com/v1",
    }


def test_code_exchange_error_keeps_the_oauth_error_code():
    def post(url, data):
        return 400, {"error": "invalid_grant"}

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.exchange_code(post, "https://auth.openai.com/api/accounts/oauth/token",
                            client_id=CLIENT_ID, code="old", code_verifier="v", redirect_uri=REDIRECT)

    assert caught.value.code == "invalid_grant"


def test_a_signing_key_without_its_exponent_is_refused_as_an_unknown_key():
    header = _b64url(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
    payload = _b64url(json.dumps({"iss": oauth.ISSUER, "aud": CLIENT_ID, "nonce": "n", "exp": 9e12}).encode())
    token = f"{header}.{payload}.{_b64url(b'sig')}"
    jwks = {"keys": [{"kid": "k1", "kty": "RSA", "n": "AQAB"}]}

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.verify_id_token(token, jwks, client_id=CLIENT_ID, nonce="n", now=1.0)

    assert caught.value.code == "unknown_id_token_key"


def test_an_id_token_whose_header_is_not_an_object_is_malformed(signing_key):
    token = f"{_b64url(b'[]')}.{_b64url(b'{}')}.{_b64url(b'sig')}"

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="n", now=1.0)

    assert caught.value.code == "malformed_id_token"


def test_an_id_token_whose_claims_are_not_an_object_is_malformed(signing_key):
    token = _signed_jwt(signing_key, [])

    with pytest.raises(oauth.OAuthError) as caught:
        oauth.verify_id_token(token, _jwks(signing_key), client_id=CLIENT_ID, nonce="n", now=1.0)

    assert caught.value.code == "malformed_id_token"
