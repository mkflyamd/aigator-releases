"""The models a ChatGPT plan can use: the account's own listed models, read with the plan token and cached per account."""

from __future__ import annotations

import threading

import httpx

from llm.subscriptions.chatgpt import oauth, tokens

MODELS_URL = "https://api.openai.com/v1/models"
_TIMEOUT = httpx.Timeout(20.0, connect=15.0)
_cache: dict[str, list[dict]] = {}
_cache_lock = threading.Lock()


class ModelListUnavailable(Exception):
    pass


def parse_models(body: dict) -> list[dict]:
    listed = []
    for entry in body.get("models") or []:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        listed.append({"id": slug, "label": entry.get("display_name") or slug})
    return listed


def fetch_models(store: tokens.TokenStore, account: str, post, transport=None) -> list[dict]:
    try:
        record = tokens.ensure_fresh_access(store, account, post, oauth.TOKEN_URL)
        with httpx.Client(transport=transport, timeout=_TIMEOUT) as client:
            response = client.get(MODELS_URL, headers={"Authorization": f"Bearer {record['access_token']}"})
    except (httpx.HTTPError, ConnectionError, oauth.OAuthError) as exc:
        raise ModelListUnavailable() from exc
    if response.status_code != 200:
        raise ModelListUnavailable()
    try:
        body = response.json()
    except ValueError as exc:
        raise ModelListUnavailable() from exc
    return parse_models(body if isinstance(body, dict) else {})


def forget(account: str) -> None:
    with _cache_lock:
        _cache.pop(account, None)


def models_for_account(store: tokens.TokenStore, account: str, post, transport=None, *, fresh: bool = False) -> list[dict]:
    with _cache_lock:
        cached = _cache.get(account)
    if cached is not None and not fresh:
        return list(cached)
    listed = fetch_models(store, account, post, transport)
    with _cache_lock:
        _cache[account] = listed
    return list(listed)
