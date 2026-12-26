"""ChatGPT plan token record: saved only in an OS vault, refreshed one at a time."""

from __future__ import annotations

import hashlib
import logging
import threading
import time

import secure_store as _secure_store
from llm.subscriptions.chatgpt import oauth

logger = logging.getLogger(__name__)

REFUSED_MESSAGE = "can't store your sign-in securely on this computer"
RESOURCE = oauth.RESOURCE
_TERMINAL_REFRESH_ERRORS = frozenset({
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
})
_REFRESH_SKEW_SECONDS = 300
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class SubscriptionStorageError(Exception):
    pass


class SignInRequired(Exception):
    def __init__(self, reused: bool = False):
        super().__init__()
        self.reused = reused


def account_key(subject: str) -> str:
    return "subscription/chatgpt/" + hashlib.sha256(subject.encode("utf-8")).hexdigest()[:16]


def lock_for(name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


class TokenStore:
    def __init__(self, vault=_secure_store):
        self._vault = vault

    def can_store(self) -> bool:
        return self._vault.protection_level() == "os-vault"

    def save(self, name: str, record: dict) -> None:
        if not self.can_store():
            raise SubscriptionStorageError(REFUSED_MESSAGE)
        self._vault.set_json(name, record)

    def load(self, name: str) -> dict | None:
        return self._vault.get_json(name)

    def delete(self, name: str) -> None:
        logger.info("Removed the stored sign-in for ChatGPT account %s", name)
        self._vault.delete(name)


def ensure_fresh_access(store: TokenStore, name: str, post, token_url: str,
                        now: float | None = None) -> dict:
    current = time.time() if now is None else now
    with lock_for(name):
        record = store.load(name)
        if record is None:
            raise SignInRequired()
        if record["access_expires_at"] - current > _REFRESH_SKEW_SECONDS:
            return record
        try:
            body = oauth._token_response(post, token_url, {
                "grant_type": "refresh_token",
                "client_id": record["client_id"],
                "refresh_token": record["refresh_token"],
                "resource": RESOURCE,
            }, required=("access_token", "refresh_token"))
        except oauth.OAuthError as exc:
            if exc.code in _TERMINAL_REFRESH_ERRORS:
                logger.info("ChatGPT refresh for %s ended with %s; sign-in is needed", name, exc.code)
                stored = store.load(name)
                if stored is not None and stored.get("refresh_token") == record["refresh_token"]:
                    store.delete(name)
                raise SignInRequired(reused=exc.code == "refresh_token_reused") from exc
            raise
        if store.load(name) is None:
            raise SignInRequired()
        record["access_token"] = body["access_token"]
        record["refresh_token"] = body["refresh_token"]
        record["access_expires_at"] = current + float(body.get("expires_in", 3600))
        try:
            store.save(name, record)
        except Exception as exc:
            # The server already rotated the stored refresh token; without a saved replacement it can't be used again.
            store.delete(name)
            raise SignInRequired() from exc
        return record
