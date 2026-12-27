"""Subscription plans: state of each plan, ChatGPT sign-in attempts, and removal of an account."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import uuid
import webbrowser
from collections.abc import Callable

import httpx

from llm.subscriptions import outcomes
from llm.subscriptions.chatgpt import models, oauth, signin, tokens
from llm.subscriptions.copilot import install, installer, launch, provider as copilot_provider
from llm.subscriptions.copilot import signin as copilot_signin

logger = logging.getLogger(__name__)

NAMES = {"chatgpt": "ChatGPT plan", "copilot": "GitHub Copilot"}
COPILOT_MODEL = launch.DEFAULT_MODEL
READY = "ready"
NOT_INSTALLED = "not_installed"
SIGNED_IN = "signed_in"
SIGN_IN_REQUIRED = "sign_in_required"
SIGNED_OUT = "signed_out"
BLOCKED = "blocked"
CANNOT_REACH = "cannot_reach"
USAGE_LIMIT = "usage_limit"
NOT_ELIGIBLE = "not_eligible"
RECHECK_SECONDS = 300
RETRY_FIRST_SECONDS = 30
RETRY_MAX_SECONDS = 900
KEEP_FINISHED_SECONDS = 900


def retry_wait_seconds(failures: int) -> float:
    return min(RETRY_FIRST_SECONDS * 2 ** (failures - 1), RETRY_MAX_SECONDS)
_TIMEOUT_SECONDS = 20


def copilot_state(platform: str = sys.platform) -> dict:
    if install.find_binary():
        mark = outcomes.current("copilot")
        if mark == outcomes.SIGNED_OUT:
            return {"state": SIGNED_OUT}
        if not copilot_signin.signed_in():
            return {"state": SIGN_IN_REQUIRED}
        return {"state": BLOCKED if mark == outcomes.BLOCKED else READY}
    steps = [{"text": step.text, "command": step.command} for step in install.install_steps(platform)]
    return {"state": NOT_INSTALLED, "install_steps": steps, "can_install": installer.supported(platform)}


def subscription_profiles(cfg: dict) -> list[dict]:
    return cfg.get("subscription_profiles", [])


def new_profile(provider: str, account: str | None = None, listed: list[dict] | None = None) -> dict:
    profile = {"id": str(uuid.uuid4()), "name": NAMES[provider], "type": "subscription", "provider": provider,
               "background_consent": False}
    if account is not None:
        profile["account"] = account
    if listed:
        set_models(profile, listed)
    elif provider == "copilot":
        profile["models"] = [COPILOT_MODEL]
        profile["active_model"] = COPILOT_MODEL
    return profile


def set_models(profile: dict, listed: list[dict]) -> None:
    profile["models"] = [model["id"] for model in listed]
    profile["model_labels"] = {model["id"]: model["label"] for model in listed}
    if profile.get("active_model") not in profile["models"]:
        profile["active_model"] = profile["models"][0]


def copilot_models() -> list[dict]:
    try:
        listed = asyncio.run(copilot_provider.list_models())
    except Exception as error:
        if copilot_provider.is_blocked(error):
            outcomes.record("copilot", outcomes.BLOCKED)
        logger.warning("Could not list GitHub Copilot models", exc_info=True)
        return []
    if listed:
        outcomes.clear("copilot")
    return listed


def chatgpt_models(store: tokens.TokenStore, account: str, fresh: bool = False) -> list[dict]:
    return models.models_for_account(store, account, _oauth_post, fresh=fresh)


def forget_chatgpt_account(store: tokens.TokenStore, account: str, *, sign_out: bool) -> bool | None:
    with tokens.lock_for(account):
        signed_out = None
        if sign_out:
            signed_out = signin.revoke_account(store, account, _oauth_post, _oauth_get)
        store.delete(account)
        outcomes.clear(account)
        models.forget(account)
    return signed_out


def sign_in_with_chatgpt(store: tokens.TokenStore, cancel: threading.Event) -> str:
    account = signin.sign_in(open_browser=webbrowser.open, store=store, post=_oauth_post, get=_oauth_get,
                             host_id_value=signin.host_id(), cancel=cancel)
    outcomes.clear(account)
    return account


class Reachability:
    """Last known reachability of each ChatGPT account; checks run in the background, one at a time per account."""

    def __init__(self, check: Callable[[str], object], clock: Callable[[], float] = time.monotonic) -> None:
        self._check = check
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[str, tuple[bool, float]] = {}
        self._failures: dict[str, int] = {}
        self._checking: set[str] = set()

    def record(self, account: str, reachable: bool) -> None:
        with self._lock:
            self._store_result(account, reachable)

    def forget(self, account: str) -> None:
        with self._lock:
            self._known.pop(account, None)
            self._failures.pop(account, None)

    def status(self, account: str) -> dict:
        with self._lock:
            known = self._known.get(account)
            if known is None:
                stale = True
            elif known[0]:
                stale = self._clock() - known[1] > RECHECK_SECONDS
            else:
                stale = self._clock() - known[1] >= retry_wait_seconds(self._failures.get(account, 1))
            if stale and account not in self._checking:
                self._checking.add(account)
                threading.Thread(target=self._run, args=(account,), daemon=True).start()
            return {"reachable": known[0] if known else None, "checking": account in self._checking}

    def _run(self, account: str) -> None:
        reachable = None
        try:
            self._check(account)
            reachable = True
        except models.ModelListUnavailable:
            reachable = False
        except tokens.SignInRequired:
            pass
        except Exception:
            logger.exception("ChatGPT reachability check failed")
            reachable = False
        with self._lock:
            if reachable is not None:
                self._store_result(account, reachable)
            self._checking.discard(account)

    def _store_result(self, account: str, reachable: bool) -> None:
        self._known[account] = (reachable, self._clock())
        self._failures[account] = 0 if reachable else self._failures.get(account, 0) + 1


class SignInAttempts:
    """Runs one sign-in at a time per attempt in a background thread; the route polls it.

    An account that no attempt hands to a plan is passed to `discard` once its attempt is stale.
    """

    def __init__(self, run: Callable[[threading.Event], str], discard: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._run = run
        self._discard = discard
        self._clock = clock
        self._lock = threading.Lock()
        self._attempts: dict[str, dict] = {}

    def start(self) -> str:
        attempt_id = uuid.uuid4().hex
        record = {"state": "waiting", "error": None, "account": None, "finished": None,
                  "cancel": threading.Event()}
        with self._lock:
            stale = self._prune()
            self._attempts[attempt_id] = record
        if self._discard is not None:
            for account in stale:
                self._discard(account)
        threading.Thread(target=self._finish, args=(record,), daemon=True).start()
        return attempt_id

    def _prune(self) -> list[str]:
        cutoff = self._clock() - KEEP_FINISHED_SECONDS
        stale = []
        for attempt_id, record in list(self._attempts.items()):
            if record["finished"] is None or record["finished"] > cutoff:
                continue
            del self._attempts[attempt_id]
            if record["state"] == "signed_in":
                stale.append(record["account"])
        return stale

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
                record["finished"] = self._clock()
            return True

    def _finish(self, record: dict) -> None:
        state, error, account = "signed_in", None, None
        try:
            account = self._run(record["cancel"])
        except oauth.OAuthError as exc:
            state, error = _OUTCOMES.get(exc.code, ("failed", exc.code))
            if exc.code not in _OUTCOMES:
                logger.warning("ChatGPT sign-in failed: %s %s", exc.code, exc.description)
        except tokens.SubscriptionStorageError:
            state = "refused"
        except Exception:
            logger.exception("ChatGPT sign-in failed")
            state, error = "failed", "unexpected"
        with self._lock:
            if record["state"] == "waiting":
                record.update(state=state, error=error, account=account, finished=self._clock())
                return
        if account is not None and self._discard is not None:
            self._discard(account)


_OUTCOMES = {
    "sign_in_cancelled": ("cancelled", None),
    "sign_in_timed_out": ("timed_out", None),
}


def _oauth_post(url: str, data: dict) -> tuple[int, dict]:
    try:
        response = httpx.post(url, data=data, timeout=_TIMEOUT_SECONDS)
    except httpx.TransportError as exc:
        raise ConnectionError("network") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


def _oauth_get(url: str) -> dict:
    try:
        response = httpx.get(url, timeout=_TIMEOUT_SECONDS)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ConnectionError("network") from exc
    if not isinstance(body, dict):
        raise ConnectionError("network")
    return body
