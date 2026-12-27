"""ChatGPT plan sign-in: PKCE, authorize URL, callback checks, ID token and code exchange."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Callable
from urllib.parse import urlencode

AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
DISCOVERY_URL = "https://auth.openai.com/.well-known/openid-configuration"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
PLAN_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE_NAME = "chatgpt.tokens.use.direct"
REGISTRATION_CLIENT_ID = "dynamic_agent_client"

Post = Callable[[str, dict], tuple[int, dict]]


class OAuthError(Exception):
    def __init__(self, code: str, status: int | None = None, description: str = ""):
        super().__init__(code)
        self.code = code
        self.status = status
        self.description = description


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_pkce() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def new_state() -> str:
    return _b64url(secrets.token_bytes(24))


def build_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    host_id: str,
    state: str,
    nonce: str,
    code_challenge: str,
    agent_name_hint: str | None = None,
    id_token_hint: str | None = None,
    login_hint: str | None = None,
) -> str:
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": PLAN_SCOPE,
        "resource": RESOURCE,
        "ext_agent_host_id": host_id,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if agent_name_hint and client_id == REGISTRATION_CLIENT_ID:
        params["agent_name_hint"] = agent_name_hint
    if id_token_hint:
        params["id_token_hint"] = id_token_hint
    if login_hint:
        params["login_hint"] = login_hint
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def code_from_callback(query: dict, expected_state: str) -> str:
    if query.get("state") != expected_state:
        raise OAuthError("state_mismatch")
    if query.get("error"):
        raise OAuthError(str(query["error"]))
    code = query.get("code")
    if not code:
        raise OAuthError("missing_code")
    return code


def has_plan_scope(scope: str) -> bool:
    return PLAN_SCOPE_NAME in scope.split()


def exchange_code(post: Post, token_url: str, *, client_id: str, code: str,
                  code_verifier: str, redirect_uri: str) -> dict:
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "resource": RESOURCE,
    }
    return _token_response(post, token_url, data)


def _token_response(post: Post, token_url: str, data: dict,
                    required: tuple[str, ...] = ("access_token", "refresh_token", "id_token")) -> dict:
    status, body = post(token_url, data)
    if status != 200 or "error" in body:
        raise OAuthError(str(body.get("error", f"http_{status}")), status,
                         str(body.get("error_description", ""))[:200])
    for field in required:
        if not body.get(field):
            raise OAuthError("incomplete_token_response", status)
    return body


def _pinned(url: str) -> str:
    if not url.startswith("https://auth.openai.com/"):
        raise OAuthError("untrusted_endpoint")
    return url


def load_discovery(get: Callable[[str], dict]) -> dict:
    document = get(DISCOVERY_URL)
    return {
        "revocation_endpoint": _pinned(str(document.get("revocation_endpoint", ""))),
        "jwks_uri": _pinned(str(document.get("jwks_uri", ""))),
    }


def revoke(post: Post, discovery: dict, *, refresh_token: str, client_id: str) -> bool:
    status, body = post(_pinned(discovery["revocation_endpoint"]), {
        "token": refresh_token,
        "token_type_hint": "refresh_token",
        "client_id": client_id,
    })
    return status == 200 and not body


def verify_id_token(token: str, jwks: dict, *, client_id: str, nonce: str,
                    now: float | None = None) -> dict:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(signature_b64)
    except (ValueError, json.JSONDecodeError) as exc:
        raise OAuthError("malformed_id_token") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OAuthError("malformed_id_token")

    if header.get("alg") != "RS256":
        raise OAuthError("unsupported_id_token_alg")
    key = next((k for k in jwks.get("keys", [])
                if isinstance(k, dict) and k.get("kid") == header.get("kid")), None)
    if key is None or key.get("kty") != "RSA":
        raise OAuthError("unknown_id_token_key")
    try:
        public_key = rsa.RSAPublicNumbers(
            int.from_bytes(_b64url_decode(key["e"]), "big"),
            int.from_bytes(_b64url_decode(key["n"]), "big"),
        ).public_key()
    except (KeyError, TypeError, ValueError) as exc:
        raise OAuthError("unknown_id_token_key") from exc
    try:
        public_key.verify(signature, f"{header_b64}.{payload_b64}".encode("ascii"),
                          padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise OAuthError("bad_id_token_signature") from exc

    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if claims.get("iss") != ISSUER:
        raise OAuthError("bad_id_token_issuer")
    if client_id not in audiences:
        raise OAuthError("bad_id_token_audience")
    if claims.get("nonce") != nonce:
        raise OAuthError("bad_id_token_nonce")
    current = time.time() if now is None else now
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= current:
        raise OAuthError("id_token_expired")
    return claims


def access_token_claims(token: str) -> dict:
    # Read over TLS from the token endpoint; the signature is not checked here.
    try:
        return json.loads(_b64url_decode(token.split(".")[1]))
    except (IndexError, ValueError) as exc:
        raise OAuthError("malformed_access_token") from exc
