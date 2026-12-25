"""Subscription plans: state of each plan, ChatGPT sign-in attempts, and removal of an account."""

from __future__ import annotations

import logging
import sys
import threading
import uuid
import webbrowser
from collections.abc import Callable

import httpx

from llm.subscriptions.chatgpt import models, oauth, signin, tokens
from llm.subscriptions.copilot import install, installer

logger = logging.getLogger(__name__)

NAMES = {"chatgpt": "ChatGPT plan", "copilot": "GitHub Copilot"}
COPILOT_MODEL = "GitHub Copilot (default)"
READY = "ready"
NOT_INSTALLED = "not_installed"
SIGNED_IN = "signed_in"
SIGN_IN_REQUIRED = "sign_in_required"
_TIMEOUT_SECONDS = 20


def copilot_state(platform: str = sys.platform) -> dict:
    if install.find_binary():
        return {"state": READY}
    steps = [{"text": step.text, "command": step.command} for step in install.install_steps(platform)]
    return {"state": NOT_INSTALLED, "install_steps": steps, "can_install": installer.supported(platform)}


def subscription_profiles(cfg: dict) -> list[dict]:
    return [profile for profile in cfg.get("llm_profiles", []) if profile.get("type") == "subscription"]


def new_profile(provider: str, account: str | None = None, listed: list[dict] | None = None) -> dict:
    profile = {"id": str(uuid.uuid4()), "name": NAMES[provider], "type": "subscription", "provider": provider}
    if account is not None:
        profile["account"] = account
    if provider == "copilot":
        profile["models"] = [COPILOT_MODEL]
        profile["active_model"] = COPILOT_MODEL
    elif listed:
        profile["models"] = [model["id"] for model in listed]
        profile["model_labels"] = {model["id"]: model["label"] for model in listed}
        profile["active_model"] = profile["models"][0]
    return profile


def chatgpt_models(store: tokens.TokenStore, account: str) -> list[dict]:
    return models.models_for_account(store, account, _post)


def forget_chatgpt_account(store: tokens.TokenStore, account: str, *, sign_out: bool) -> bool | None:
    signed_out = None
    if sign_out:
        signed_out = signin.revoke_account(store, account, _post, _get)
    store.delete(account)
    return signed_out


def sign_in_with_chatgpt(store: tokens.TokenStore, cancel: threading.Event) -> str:
    return signin.sign_in(open_browser=webbrowser.open, store=store, post=_post, get=_get,
                          host_id_value=signin.host_id(), cancel=cancel)


class SignInAttempts:
    """Runs one sign-in at a time per attempt in a background thread; the route polls it."""

    def __init__(self, run: Callable[[threading.Event], str]) -> None:
        self._run = run
        self._lock = threading.Lock()
        self._attempts: dict[str, dict] = {}

    def start(self) -> str:
        attempt_id = uuid.uuid4().hex
        record = {"state": "waiting", "error": None, "account": None, "cancel": threading.Event()}
        with self._lock:
            self._attempts[attempt_id] = record
        threading.Thread(target=self._finish, args=(record,), daemon=True).start()
        return attempt_id

    def poll(self, attempt_id: str) -> dict | None:
        with self._lock:
            record = self._attempts.get(attempt_id)
            return None if record is None else {"state": record["state"], "error": record["error"]}

    def claim(self, attempt_id: str) -> str | None:
        with self._lock:
            record = self._attempts.get(attempt_id)
            if record is None or record["state"] != "signed_in":
                return None
            return record["account"]

    def cancel(self, attempt_id: str) -> bool:
        with self._lock:
            record = self._attempts.get(attempt_id)
            if record is None:
                return False
            if record["state"] == "waiting":
                record["cancel"].set()
                record["state"] = "cancelled"
            return True

    def _finish(self, record: dict) -> None:
        state, error, account = "signed_in", None, None
        try:
            account = self._run(record["cancel"])
        except oauth.OAuthError as exc:
            state, error = _OUTCOMES.get(exc.code, ("failed", exc.code))
        except tokens.SubscriptionStorageError:
            state = "refused"
        except Exception:
            logger.exception("ChatGPT sign-in failed")
            state, error = "failed", "unexpected"
        with self._lock:
            if record["state"] == "waiting":
                record.update(state=state, error=error, account=account)


_OUTCOMES = {
    "sign_in_cancelled": ("cancelled", None),
    "sign_in_timed_out": ("timed_out", None),
}


def _post(url: str, data: dict) -> tuple[int, dict]:
    try:
        response = httpx.post(url, data=data, timeout=_TIMEOUT_SECONDS)
    except httpx.TransportError as exc:
        raise ConnectionError("network") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


def _get(url: str) -> dict:
    try:
        response = httpx.get(url, timeout=_TIMEOUT_SECONDS)
    except httpx.TransportError as exc:
        raise ConnectionError("network") from exc
    response.raise_for_status()
    return response.json()
