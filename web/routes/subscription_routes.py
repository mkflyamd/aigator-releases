"""Bring-your-own-subscription routes: plan state, adding a plan, ChatGPT sign-in, and removing an account."""

import sys
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from config import llm_profiles_with_plans, load_config, update_config
from llm.registry import get_active_profile, load_profile
from llm.subscriptions import manager, outcomes
from llm.subscriptions.chatgpt import models, tokens
from llm.subscriptions.copilot import installer, signin as copilot_signin
from security import verify_csrf

router = APIRouter()

_PLATFORM = sys.platform


def _store() -> tokens.TokenStore:
    return tokens.TokenStore()


def _discard_if_ownerless(account: str) -> None:
    with tokens.lock_for(account):
        if _matching_profile(load_config(), "chatgpt", account) is None:
            _store().delete(account)


_attempts = manager.SignInAttempts(lambda cancel: manager.sign_in_with_chatgpt(_store(), cancel),
                                   discard=_discard_if_ownerless)
_installs = installer.InstallAttempts()


def _after_copilot_sign_in() -> None:
    outcomes.clear("copilot")
    listed = manager.copilot_models()
    if not listed:
        return
    changed = []

    def refresh(current):
        for profile in manager.subscription_profiles(current):
            if profile.get("provider") == "copilot":
                manager.set_models(profile, listed)
                changed.append(profile)
        return current

    update_config(refresh)
    for profile in changed:
        if get_active_profile().get("id") == profile.get("id"):
            load_profile(profile)


_copilot_attempts = copilot_signin.SignInAttempts(on_success=_after_copilot_sign_in)


def _probe_chatgpt(account: str) -> None:
    manager.chatgpt_models(_store(), account, fresh=True)


_reach = manager.Reachability(_probe_chatgpt)


class AddSubscription(BaseModel):
    provider: Literal["chatgpt", "copilot"]
    attempt_id: str | None = None


class BackgroundConsent(BaseModel):
    allowed: bool


def _describe(profile: dict, store: tokens.TokenStore, copilot_state: str) -> dict:
    if profile.get("provider") == "copilot":
        return {"id": profile["id"], "provider": "copilot", "name": profile["name"], "state": copilot_state,
                "email": copilot_signin.login_name(), "background_consent": bool(profile.get("background_consent"))}
    record = store.load(profile["account"]) if profile.get("account") else None
    if record is None:
        return {"id": profile["id"], "provider": "chatgpt", "name": profile["name"],
                "state": manager.SIGN_IN_REQUIRED, "email": "", "checking": False,
                "background_consent": bool(profile.get("background_consent"))}
    status = _reach.status(profile["account"])
    refused = outcomes.current(profile["account"])
    if refused is not None:
        state = refused
    elif status["reachable"] is False:
        state = manager.CANNOT_REACH
    else:
        state = manager.SIGNED_IN
    return {
        "id": profile["id"],
        "provider": "chatgpt",
        "name": profile["name"],
        "state": state,
        "email": record.get("email", ""),
        "checking": status["checking"],
        "background_consent": bool(profile.get("background_consent")),
    }


@router.get("/api/config/subscriptions")
def list_subscriptions():
    store = _store()
    copilot = manager.copilot_state(_PLATFORM)
    profiles = [_describe(p, store, copilot["state"]) for p in manager.subscription_profiles(load_config())]
    return {
        "profiles": profiles,
        "copilot": copilot,
        "chatgpt": {"can_store": store.can_store(), "refused": None if store.can_store() else tokens.REFUSED_MESSAGE},
    }


@router.post("/api/config/subscriptions", dependencies=[Depends(verify_csrf)])
def add_subscription(req: AddSubscription):
    cfg = load_config()
    if req.provider == "copilot":
        state = manager.copilot_state()["state"]
        if state == manager.NOT_INSTALLED:
            raise HTTPException(status_code=409, detail="The GitHub Copilot CLI is not installed yet.")
        if state not in (manager.READY, manager.BLOCKED):
            raise HTTPException(status_code=409, detail="Sign in to GitHub Copilot first.")
        account = None
    else:
        account = _attempts.claim(req.attempt_id or "")
        if account is None:
            raise HTTPException(status_code=409, detail="Finish signing in to ChatGPT first.")
    existing = _matching_profile(cfg, req.provider, account)
    if existing is not None:
        return existing
    listed = _chatgpt_models(account) if req.provider == "chatgpt" else manager.copilot_models()
    profile = manager.new_profile(req.provider, account, listed)
    added = {}

    def append(current):
        found = _matching_profile(current, req.provider, account)
        if found is None:
            current.setdefault("subscription_profiles", []).append(profile)
            found = profile
            # The first provider ever added is the one to use, the same as for an API key.
            if len(llm_profiles_with_plans(current)) == 1:
                current["llm_active_profile"] = profile["id"]
                added["activated"] = True
        added["profile"] = found
        return current

    update_config(append)
    if added.get("activated"):
        load_profile(added["profile"])
    return added["profile"]


def _matching_profile(cfg: dict, provider: str, account: str | None) -> dict | None:
    return next((p for p in manager.subscription_profiles(cfg)
                 if p.get("provider") == provider and p.get("account") == account), None)


def _chatgpt_models(account: str) -> list[dict]:
    try:
        listed = manager.chatgpt_models(_store(), account)
    except tokens.SignInRequired:
        raise HTTPException(status_code=409, detail="Sign in to ChatGPT again.")
    except models.ModelListUnavailable:
        _reach.record(account, False)
        raise HTTPException(status_code=502, detail="Couldn't reach ChatGPT; your sign-in is still saved.")
    _reach.record(account, True)
    if not listed:
        raise HTTPException(status_code=409, detail="ChatGPT lists no models for this account.")
    return listed


@router.post("/api/config/subscriptions/copilot/install", dependencies=[Depends(verify_csrf)])
def start_copilot_install():
    if not installer.supported(_PLATFORM):
        raise HTTPException(status_code=409, detail="Gator can't install the Copilot CLI here. Use the steps instead.")
    if manager.copilot_state(_PLATFORM)["state"] != manager.NOT_INSTALLED:
        raise HTTPException(status_code=409, detail="The GitHub Copilot CLI is already installed.")
    try:
        return {"attempt_id": _installs.start(_PLATFORM)}
    except installer.AlreadyInstalling:
        raise HTTPException(status_code=409, detail="The Copilot CLI install is already running.")


@router.get("/api/config/subscriptions/copilot/install/{attempt_id}")
def poll_copilot_install(attempt_id: str):
    attempt = _installs.poll(attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="Install not found")
    return attempt


@router.post("/api/config/subscriptions/copilot/sign-in", dependencies=[Depends(verify_csrf)])
def start_copilot_sign_in():
    if manager.copilot_state(_PLATFORM)["state"] == manager.NOT_INSTALLED:
        raise HTTPException(status_code=409, detail="The GitHub Copilot CLI is not installed yet.")
    return {"attempt_id": _copilot_attempts.start()}


@router.post("/api/config/subscriptions/copilot/check", dependencies=[Depends(verify_csrf)])
def check_copilot_access():
    _after_copilot_sign_in()
    return {"state": manager.copilot_state(_PLATFORM)["state"]}


@router.get("/api/config/subscriptions/copilot/sign-in/{attempt_id}")
def poll_copilot_sign_in(attempt_id: str):
    attempt = _copilot_attempts.poll(attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="Sign-in not found")
    return attempt


@router.post("/api/config/subscriptions/copilot/sign-in/{attempt_id}/cancel", dependencies=[Depends(verify_csrf)])
def cancel_copilot_sign_in(attempt_id: str):
    if not _copilot_attempts.cancel(attempt_id):
        raise HTTPException(status_code=404, detail="Sign-in not found")
    return {"ok": True}


@router.post("/api/config/subscriptions/chatgpt/sign-in", dependencies=[Depends(verify_csrf)])
def start_chatgpt_sign_in():
    if not _store().can_store():
        raise HTTPException(status_code=409, detail=tokens.REFUSED_MESSAGE)
    return {"attempt_id": _attempts.start()}


@router.get("/api/config/subscriptions/chatgpt/sign-in/{attempt_id}")
def poll_chatgpt_sign_in(attempt_id: str):
    attempt = _attempts.poll(attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="Sign-in not found")
    return attempt


@router.post("/api/config/subscriptions/chatgpt/sign-in/{attempt_id}/cancel", dependencies=[Depends(verify_csrf)])
def cancel_chatgpt_sign_in(attempt_id: str):
    if not _attempts.cancel(attempt_id):
        raise HTTPException(status_code=404, detail="Sign-in not found")
    return {"ok": True}


@router.post("/api/config/subscriptions/{profile_id}/background-consent", dependencies=[Depends(verify_csrf)])
def set_background_consent(profile_id: str, req: BackgroundConsent):
    found = {}

    def mark(current):
        profile = next((p for p in manager.subscription_profiles(current) if p.get("id") == profile_id), None)
        if profile is not None:
            profile["background_consent"] = req.allowed
            found["profile"] = profile
        return current

    update_config(mark)
    if "profile" not in found:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if get_active_profile().get("id") == profile_id:
        load_profile(found["profile"])
    return {"ok": True, "background_consent": req.allowed}


@router.delete("/api/config/subscriptions/{profile_id}", dependencies=[Depends(verify_csrf)])
def remove_subscription(profile_id: str, sign_out: bool = False):
    profile = next((p for p in manager.subscription_profiles(load_config()) if p.get("id") == profile_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    signed_out = None
    if profile.get("account"):
        signed_out = manager.forget_chatgpt_account(_store(), profile["account"], sign_out=sign_out)
        _reach.forget(profile["account"])
    if profile.get("provider") == "copilot":
        copilot_signin.forget()
        outcomes.clear("copilot")
    fallback = {}

    def drop(current):
        current["subscription_profiles"] = [p for p in current.get("subscription_profiles", []) if p.get("id") != profile_id]
        if current.get("llm_active_profile") == profile_id:
            found = _first_ready_api_key(current.get("llm_profiles", []))
            current["llm_active_profile"] = found["id"] if found else None
            fallback["profile"] = found or {}
        return current

    update_config(drop)
    if "profile" in fallback:
        load_profile(fallback["profile"])
    return {"ok": True, "signed_out": signed_out}


def _first_ready_api_key(profiles: list) -> dict | None:
    return next((p for p in profiles if p.get("type") != "subscription" and p.get("api_key")), None)
