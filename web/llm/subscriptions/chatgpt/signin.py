"""ChatGPT plan sign-in run: loopback callback, per-install host ID, code exchange and sign-out."""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse

import secure_store as _secure_store
from llm.subscriptions.chatgpt import oauth, tokens

logger = logging.getLogger(__name__)

HOST_ID_NAME = "subscription/chatgpt/host"
CALLBACK_PATH = "/auth/callback"
_DONE_PAGE = b"<html><body><p>You can close this tab and return to AI Gator.</p></body></html>"
_FAILED_PAGE = (b"<html><body><p>Sign-in didn't finish. "
                b"Return to AI Gator and try again.</p></body></html>")


def host_id(vault=_secure_store) -> str:
    record = vault.get_json(HOST_ID_NAME)
    if record and record.get("host_id"):
        return record["host_id"]
    value = f"urn:uuid:{uuid.uuid4()}"
    vault.set_json(HOST_ID_NAME, {"host_id": value})
    return value


class CallbackListener:
    def __init__(self, expected_state: str) -> None:
        self._results: queue.Queue = queue.Queue(maxsize=1)
        results = self._results

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                if query.get("state") != expected_state:
                    self.send_error(400)
                    return
                try:
                    results.put_nowait(query)
                except queue.Full:
                    pass
                page = _FAILED_PAGE if "error" in query else _DONE_PAGE
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_address[1]}{CALLBACK_PATH}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def wait(self, timeout: float, cancel: threading.Event | None = None) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                raise oauth.OAuthError("sign_in_cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise oauth.OAuthError("sign_in_timed_out")
            try:
                return self._results.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def sign_in(*, open_browser: Callable[[str], None], store: tokens.TokenStore, post: oauth.Post,
            get: Callable[[str], dict], host_id_value: str,
            client_id: str = oauth.REGISTRATION_CLIENT_ID, timeout: float = 300.0,
            cancel: threading.Event | None = None) -> str:
    def authorize(client: str) -> tuple[str, str, str, dict]:
        verifier, challenge = oauth.new_pkce()
        state = oauth.new_state()
        nonce = oauth.new_state()
        listener = CallbackListener(state)
        try:
            url = oauth.build_authorize_url(
                client_id=client,
                redirect_uri=listener.redirect_uri,
                host_id=host_id_value,
                state=state,
                nonce=nonce,
                code_challenge=challenge,
                agent_name_hint="AI Gator",
            )
            open_browser(url)
            query = listener.wait(timeout, cancel)
        finally:
            listener.close()

        code = oauth.code_from_callback(query, expected_state=state)
        exchange_client = query.get("client_id") or client
        if exchange_client == oauth.REGISTRATION_CLIENT_ID:
            raise oauth.OAuthError("registration_incomplete")
        discovery = oauth.load_discovery(get)
        request = {"client_id": exchange_client, "code": code, "code_verifier": verifier,
                   "redirect_uri": listener.redirect_uri}
        return exchange_client, nonce, discovery["jwks_uri"], request

    exchange_client, nonce, jwks_uri, request = authorize(client_id)
    try:
        issued = oauth.exchange_code(post, oauth.TOKEN_URL, **request)
    except oauth.OAuthError as exc:
        if exc.code != "invalid_grant":
            raise
        # OpenAI's documented recovery: authorize once more with the client it just issued.
        logger.warning("ChatGPT code exchange refused, authorizing again: %s %s", exc.code, exc.description)
        exchange_client, nonce, jwks_uri, request = authorize(exchange_client)
        issued = oauth.exchange_code(post, oauth.TOKEN_URL, **request)
    if not oauth.has_plan_scope(issued.get("scope", "")):
        raise oauth.OAuthError("plan_scope_missing")
    claims = oauth.verify_id_token(issued["id_token"], get(jwks_uri),
                                   client_id=exchange_client, nonce=nonce)

    account = tokens.account_key(claims["sub"])
    with tokens.lock_for(account):
        store.save(account, {
            "email": claims.get("email", ""),
            "issuer": claims["iss"],
            "subject": claims["sub"],
            "client_id": exchange_client,
            "host_id": host_id_value,
            "id_token": issued["id_token"],
            "access_token": issued["access_token"],
            "refresh_token": issued["refresh_token"],
            "scopes": issued.get("scope", "").split(),
            "access_expires_at": time.time() + float(issued.get("expires_in", 3600)),
        })
    return account


def revoke_account(store: tokens.TokenStore, account: str, post: oauth.Post,
                   get: Callable[[str], dict]) -> bool:
    record = store.load(account)
    if record is None:
        return True
    try:
        return oauth.revoke(post, oauth.load_discovery(get), refresh_token=record["refresh_token"],
                            client_id=record["client_id"])
    except (ConnectionError, oauth.OAuthError, TimeoutError):
        return False
