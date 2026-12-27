"""ChatGPT plan models: the account's own model list, listed models only, in server order, cached per account."""
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx
import pytest

from llm.subscriptions.chatgpt import models, tokens

MODELS_URL = "https://api.openai.com/v1/models"


class FakeVault:
    def __init__(self):
        self.items = {}

    def protection_level(self):
        return "os-vault"

    def set_json(self, name, data):
        self.items[name] = dict(data)

    def get_json(self, name):
        item = self.items.get(name)
        return dict(item) if item is not None else None

    def delete(self, name):
        self.items.pop(name, None)


def _store_with_fresh_token(account):
    store = tokens.TokenStore(FakeVault())
    store.save(account, {
        "client_id": "c", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() + 3600,
    })
    return store


def _no_refresh(url, data):
    raise AssertionError("a fresh token must not be refreshed")


def _listing(entries):
    return {"models": entries}


def test_only_models_with_list_visibility_are_kept_in_server_order():
    body = _listing([
        {"slug": "model-b", "visibility": "list", "display_name": "Model B"},
        {"slug": "model-hidden", "visibility": "hide", "display_name": "Hidden"},
        {"slug": "model-a", "visibility": "list", "display_name": "Model A"},
    ])

    assert models.parse_models(body) == [
        {"id": "model-b", "label": "Model B"},
        {"id": "model-a", "label": "Model A"},
    ]


def test_a_model_without_a_display_name_is_labelled_with_its_slug():
    body = _listing([{"slug": "model-c", "visibility": "list"}])

    assert models.parse_models(body) == [{"id": "model-c", "label": "model-c"}]


def test_the_list_is_read_with_the_plan_token_and_keeps_only_listed_models():
    account = f"acct-{uuid.uuid4().hex}"
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=_listing([
            {"slug": "model-a", "visibility": "list", "display_name": "Model A"},
            {"slug": "model-x", "visibility": "hide", "display_name": "X"},
        ]))

    listed = models.fetch_models(_store_with_fresh_token(account), account, _no_refresh,
                                 transport=httpx.MockTransport(handler))

    assert seen == {"url": MODELS_URL, "auth": "Bearer aigator-fake-api-key"}
    assert listed == [{"id": "model-a", "label": "Model A"}]


def test_a_server_error_is_reported_as_unreachable():
    account = f"acct-{uuid.uuid4().hex}"

    with pytest.raises(models.ModelListUnavailable):
        models.fetch_models(_store_with_fresh_token(account), account, _no_refresh,
                            transport=httpx.MockTransport(lambda r: httpx.Response(500)))


def test_a_network_failure_is_reported_as_unreachable():
    account = f"acct-{uuid.uuid4().hex}"

    def offline(request):
        raise httpx.ConnectError("offline", request=request)

    with pytest.raises(models.ModelListUnavailable):
        models.fetch_models(_store_with_fresh_token(account), account, _no_refresh,
                            transport=httpx.MockTransport(offline))


def test_a_model_list_is_fetched_once_per_account_and_not_cached_on_failure():
    account = f"acct-{uuid.uuid4().hex}"
    store = _store_with_fresh_token(account)
    calls = []

    def handler(request):
        calls.append(request.headers.get("authorization"))
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=_listing([{"slug": "model-a", "visibility": "list", "display_name": "A"}]))

    transport = httpx.MockTransport(handler)
    with pytest.raises(models.ModelListUnavailable):
        models.models_for_account(store, account, _no_refresh, transport=transport)

    first = models.models_for_account(store, account, _no_refresh, transport=transport)
    second = models.models_for_account(store, account, _no_refresh, transport=transport)

    assert first == second == [{"id": "model-a", "label": "A"}]
    assert len(calls) == 2


def test_a_fresh_read_goes_to_the_account_even_when_a_list_is_cached():
    account = f"acct-{uuid.uuid4().hex}"
    store = _store_with_fresh_token(account)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=_listing([{"slug": f"model-{len(calls)}", "visibility": "list"}]))

    transport = httpx.MockTransport(handler)
    models.models_for_account(store, account, _no_refresh, transport=transport)
    fresh = models.models_for_account(store, account, _no_refresh, transport=transport, fresh=True)

    assert fresh == [{"id": "model-2", "label": "model-2"}]
    assert len(calls) == 2


def test_another_account_gets_its_own_list():
    first_account = f"acct-{uuid.uuid4().hex}"
    second_account = f"acct-{uuid.uuid4().hex}"
    seen_accounts = []

    def handler(request):
        seen_accounts.append(request.headers.get("authorization"))
        return httpx.Response(200, json=_listing([{"slug": "model-a", "visibility": "list", "display_name": "A"}]))

    transport = httpx.MockTransport(handler)
    models.models_for_account(_store_with_fresh_token(first_account), first_account, _no_refresh, transport=transport)
    models.models_for_account(_store_with_fresh_token(second_account), second_account, _no_refresh, transport=transport)

    assert len(seen_accounts) == 2


def test_a_plan_with_no_sign_in_is_asked_to_sign_in_again():
    account = f"acct-{uuid.uuid4().hex}"
    store = tokens.TokenStore(FakeVault())

    with pytest.raises(tokens.SignInRequired):
        models.models_for_account(store, account, _no_refresh, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
