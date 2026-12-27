"""ChatGPT plan Responses adapter: request shape, stream events, error mapping, model list, streaming turn."""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx
import pytest

from llm.subscriptions.chatgpt import responses, tokens
from llm.subscriptions.chatgpt import provider as provider_module
from llm.subscriptions import outcomes
from llm.subscriptions.chatgpt.provider import ChatGPTProvider

FORBIDDEN = {
    "background", "conversation", "max_output_tokens", "max_tool_calls", "metadata",
    "moderation", "multi_agent", "prompt", "prompt_cache_retention", "safety_identifier",
    "temperature", "top_logprobs", "top_p", "truncation", "user", "previous_response_id",
}
TOOL = {
    "name": "read_note",
    "description": "Read a note",
    "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}},
}


def _sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _feed(text):
    reader = responses.SSEReader()
    out = []
    for line in text.split("\n"):
        payload = reader.feed(line)
        if payload is not None:
            out.append(payload)
    return out


def _run_stream(text):
    acc = responses.TurnAccumulator()
    events = []
    for payload in _feed(text):
        events.extend(acc.feed(payload))
    events.append(acc.finish())
    return events


def test_request_has_required_fields_and_no_forbidden_parameters():
    body = responses.build_request("gpt-6.1-sol", "You are Gator.", [{"role": "user", "content": "hi"}], [TOOL])

    assert body["model"] == "gpt-6.1-sol"
    assert body["instructions"] == "You are Gator."
    assert body["store"] is False
    assert body["stream"] is True
    assert FORBIDDEN.isdisjoint(body)
    assert body["input"] == [{"role": "user", "content": "hi"}]


def test_no_system_role_items_are_sent():
    body = responses.build_request("m", "sys", [{"role": "user", "content": "hi"}], [])

    assert all(item.get("role") != "system" for item in body["input"])


def test_tools_are_grouped_in_a_namespace_not_sent_top_level():
    body = responses.build_request("m", "s", [{"role": "user", "content": "hi"}], [TOOL])

    assert len(body["tools"]) == 1
    namespace = body["tools"][0]
    assert namespace["type"] == "namespace"
    assert namespace["name"] == responses.TOOL_NAMESPACE
    assert namespace["tools"] == [{
        "type": "function",
        "name": "read_note",
        "description": "Read a note",
        "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
    }]


def test_no_tools_key_when_there_are_no_tools():
    body = responses.build_request("m", "s", [{"role": "user", "content": "hi"}], [])

    assert "tools" not in body


def test_tool_history_becomes_function_call_items_and_outputs():
    history = [
        {"role": "user", "content": "read it"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Reading."},
            {"type": "tool_use", "id": "call_1", "name": "read_note", "input": {"title": "a"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call_1", "content": "note body"},
        ]},
    ]

    items = responses.build_request("m", "s", history, [TOOL])["input"]

    assert items == [
        {"role": "user", "content": "read it"},
        {"role": "assistant", "content": "Reading."},
        {"type": "function_call", "call_id": "call_1", "name": "read_note",
         "arguments": json.dumps({"title": "a"})},
        {"type": "function_call_output", "call_id": "call_1", "output": "note body"},
    ]


def test_user_images_are_sent_as_data_urls():
    history = [{"role": "user", "content": [
        {"type": "text", "text": "what is this"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
    ]}]

    items = responses.build_request("m", "s", history, [])["input"]

    assert items == [{"role": "user", "content": [
        {"type": "input_text", "text": "what is this"},
        {"type": "input_image", "image_url": "data:image/png;base64,QUJD"},
    ]}]


def test_text_stream_completes_with_usage():
    text = _sse(
        {"type": "response.output_text.delta", "delta": "Hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 7, "output_tokens": 2}}},
    )

    events = _run_stream(text)

    assert events[:2] == [{"type": "text_delta", "text": "Hel"}, {"type": "text_delta", "text": "lo"}]
    done = events[-1]
    assert done["type"] == "done"
    assert done["stop_reason"] == "end_turn"
    assert done["text"] == "Hello"
    assert done["usage"] == {"input_tokens": 7, "output_tokens": 2}


def test_function_call_stream_yields_a_tool_call_and_tool_use_stop():
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "read_note",
            "arguments": json.dumps({"title": "a"})}
    text = _sse(
        {"type": "response.output_item.added", "item": {**item, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": "{\"title\""},
        {"type": "response.output_item.done", "item": item},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}},
    )

    events = _run_stream(text)

    calls = [e for e in events if e["type"] == "tool_call"]
    assert calls == [{"type": "tool_call", "id": "call_9", "name": "read_note", "inputs": {"title": "a"}}]
    done = events[-1]
    assert done["stop_reason"] == "tool_use"
    assert done["raw_content"] == [{"type": "tool_use", "id": "call_9", "name": "read_note",
                                    "input": {"title": "a"}}]


def test_stream_without_response_completed_is_not_success():
    text = _sse({"type": "response.output_text.delta", "delta": "partial"})

    with pytest.raises(responses.ChatGPTError) as caught:
        _run_stream(text)

    assert caught.value.kind == "failed"


def test_failed_event_with_usage_limit_is_mapped():
    text = _sse({"type": "response.failed", "response": {"error": {
        "code": "subscription_sharing_usage_limit_exceeded", "message": "x"}}})

    with pytest.raises(responses.ChatGPTError) as caught:
        _run_stream(text)

    assert caught.value.kind == "usage_limit"


@pytest.mark.parametrize("status, code, param, kind", [
    (429, "subscription_sharing_usage_limit_exceeded", None, "usage_limit"),
    (403, "subscription_sharing_user_not_eligible", None, "not_eligible"),
    (403, "subscription_sharing_route_not_supported", None, "route_not_supported"),
    (403, "chatpass_v2_scope_not_authorized", None, "config"),
    (403, "chatpass_v2_invalid_authorization_context", None, "config"),
    (401, "subscription_sharing_invalid_user", None, "sign_in_required"),
    (400, "subscription_sharing_unsupported_capability", "tools[0]", "unsupported_capability"),
    (503, "subscription_sharing_usage_unavailable", None, "unavailable"),
    (503, "subscription_sharing_user_unavailable", None, "unavailable"),
    (500, "server_error", None, "failed"),
])
def test_error_codes_map_to_user_outcomes(status, code, param, kind):
    error = responses.error_from_response(status, json.dumps({"error": {"code": code, "param": param}}))

    assert error.kind == kind
    assert error.param == param


def test_error_body_that_is_not_json_still_maps_by_status():
    error = responses.error_from_response(503, "<html>down</html>")

    assert error.kind == "failed"
    assert error.status == 503


def test_error_messages_do_not_echo_tokens_or_codes():
    error = responses.error_from_response(429, json.dumps({"error": {
        "code": "subscription_sharing_usage_limit_exceeded", "message": "Bearer aigator-fake-api-key"}}))

    assert "aigator-fake-api-key" not in str(error)
    assert "subscription_sharing" not in str(error)


def test_only_visible_models_are_listed():
    payload = {"models": [
        {"slug": "gpt-a", "display_name": "GPT A", "visibility": "list"},
        {"slug": "gpt-hidden", "display_name": "Hidden", "visibility": "hide"},
        {"slug": "gpt-b", "visibility": "list"},
    ]}

    assert responses.visible_models(payload) == [
        {"slug": "gpt-a", "display_name": "GPT A"},
        {"slug": "gpt-b", "display_name": "gpt-b"},
    ]


class _Vault:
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


def test_streaming_turn_sends_bearer_token_and_yields_done():
    vault = _Vault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() + 3600,
    })
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        body = _sse({"type": "response.output_text.delta", "delta": "Hi"},
                    {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 1}}})
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=store, transport=httpx.MockTransport(handler))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "sys", [{"role": "user", "content": "hi"}], [TOOL])]

    events = asyncio.run(run())

    assert seen["auth"] == "Bearer aigator-fake-api-key"
    assert seen["body"]["store"] is False and seen["body"]["stream"] is True
    assert events[0] == {"type": "text_delta", "text": "Hi"}
    assert events[-1]["type"] == "done"
    assert events[-1]["text"] == "Hi"


def _signed_in_store(access="aigator-fake-api-key"):
    store = tokens.TokenStore(vault=_Vault())
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": access,
        "access_expires_at": time.time() + 3600,
    })
    return store


def _completed_stream(text):
    return httpx.Response(200, text=_sse(
        {"type": "response.output_text.delta", "delta": text},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}},
    ), headers={"content-type": "text/event-stream"})


def test_simple_complete_returns_the_stripped_text():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return _completed_stream("  Short title  ")

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct", "active_model": "gpt-x"},
                               store=_signed_in_store(), transport=httpx.MockTransport(handler))

    assert provider.simple_complete("Title this chat") == "Short title"
    assert seen["body"]["model"] == "gpt-x"
    assert seen["body"]["input"] == [{"role": "user", "content": "Title this chat"}]


def test_describe_image_sends_the_picture_with_the_prompt():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return _completed_stream("a cat")

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct", "active_model": "gpt-x"},
                               store=_signed_in_store(), transport=httpx.MockTransport(handler))

    assert provider.describe_image(b"\x89PNG", "What is this?", "gpt-x") == "a cat"
    parts = seen["body"]["input"][0]["content"]
    assert parts[0]["type"] == "input_image"
    assert parts[0]["image_url"].startswith("data:image/png;base64,")
    assert parts[1] == {"type": "input_text", "text": "What is this?"}


def test_chatgpt_profile_builds_the_chatgpt_provider():
    from llm.subscriptions import make_subscription_provider

    assert isinstance(make_subscription_provider({"provider": "chatgpt", "account": "acct"}), ChatGPTProvider)


def test_streaming_turn_maps_http_errors():
    vault = _Vault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() + 3600,
    })

    def handler(request):
        return httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=store, transport=httpx.MockTransport(handler))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "sys", [{"role": "user", "content": "hi"}], [])]

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(run())

    assert caught.value.kind == "usage_limit"


@pytest.mark.parametrize("status, code, kind", [
    (429, "subscription_sharing_usage_limit_exceeded", "usage_limit"),
    (403, "subscription_sharing_user_not_eligible", "not_eligible"),
])
def test_a_refused_plan_request_is_marked_for_its_account_and_sent_once(status, code, kind, monkeypatch):
    from llm.subscriptions import outcomes

    outcomes.reset()
    vault = _Vault()
    store = tokens.TokenStore(vault=vault)
    store.save("acct-marked", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() + 3600,
    })
    sent = []

    def handler(request):
        sent.append(request.url.path)
        return httpx.Response(status, json={"error": {"code": code}})

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct-marked"},
                               store=store, transport=httpx.MockTransport(handler))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "sys", [{"role": "user", "content": "hi"}], [])]

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(run())

    assert caught.value.kind == kind
    assert outcomes.current("acct-marked") == kind
    assert sent == ["/v1/responses"]
    outcomes.reset()


def test_an_ended_sign_in_tells_the_user_where_to_sign_in_again(monkeypatch):
    store = tokens.TokenStore(vault=_Vault())
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() - 10,
    })
    monkeypatch.setattr(provider_module, "_post_form", lambda url, data: (400, {"error": "invalid_grant"}))
    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=store, transport=httpx.MockTransport(lambda r: httpx.Response(500)))

    async def drain():
        async for _ in provider.stream_turn("gpt-x", "", [{"role": "user", "content": "hi"}], []):
            pass

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(drain())

    assert caught.value.kind == "sign_in_required"
    assert str(caught.value) == "Your ChatGPT sign-in ended; sign in again in Settings > AI Model."


def test_a_reused_refresh_token_says_the_connection_may_have_dropped_mid_refresh(monkeypatch):
    store = tokens.TokenStore(vault=_Vault())
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() - 10,
    })
    monkeypatch.setattr(provider_module, "_post_form", lambda url, data: (400, {"error": "refresh_token_reused"}))
    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=store, transport=httpx.MockTransport(lambda r: httpx.Response(500)))

    async def drain():
        async for _ in provider.stream_turn("gpt-x", "", [{"role": "user", "content": "hi"}], []):
            pass

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(drain())

    assert caught.value.kind == "sign_in_interrupted"
    assert "connection may have dropped while it was refreshing" in str(caught.value)


def _outcome_of(handler):
    outcomes.clear("acct")
    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=_signed_in_store(), transport=httpx.MockTransport(handler))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "", [{"role": "user", "content": "hi"}], [])]

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(run())
    return caught.value.kind, outcomes.current("acct")


def test_an_error_event_inside_a_successful_stream_records_its_outcome():
    def handler(request):
        body = _sse({"type": "response.failed", "response": {"error": {
            "code": "subscription_sharing_usage_limit_exceeded"}}})
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    kind, recorded = _outcome_of(handler)

    assert kind == "usage_limit"
    assert recorded == "usage_limit"


def test_an_unauthorized_response_asks_the_user_to_sign_in_again_and_records_it():
    def handler(request):
        return httpx.Response(401, json={"error": {"code": "something_new"}})

    kind, recorded = _outcome_of(handler)

    assert kind == "sign_in_required"
    assert recorded == "sign_in_required"


def test_a_malformed_stream_payload_is_a_failed_turn_not_a_crash():
    reader = responses.SSEReader()
    reader.feed('data: {"type": ')

    with pytest.raises(responses.ChatGPTError) as caught:
        reader.feed("")

    assert caught.value.kind == "failed"


def test_a_stream_event_without_its_item_is_a_failed_turn_not_a_crash():
    acc = responses.TurnAccumulator()

    with pytest.raises(responses.ChatGPTError) as caught:
        acc.feed({"type": "response.output_item.added"})

    assert caught.value.kind == "failed"


def test_a_tool_call_whose_arguments_are_not_json_is_a_failed_turn():
    acc = responses.TurnAccumulator()
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read_note", "arguments": "{nope"}

    with pytest.raises(responses.ChatGPTError) as caught:
        acc.feed({"type": "response.output_item.done", "item": item})

    assert caught.value.kind == "failed"


def test_an_incomplete_response_keeps_its_text_and_stops_at_the_output_limit():
    events = _run_stream(_sse(
        {"type": "response.output_text.delta", "delta": "partial"},
        {"type": "response.incomplete", "response": {
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ))

    assert events[-1]["text"] == "partial"
    assert events[-1]["stop_reason"] == "max_tokens"


def test_an_incomplete_response_for_another_reason_is_a_failed_turn():
    with pytest.raises(responses.ChatGPTError) as caught:
        _run_stream(_sse({"type": "response.incomplete",
                          "response": {"incomplete_details": {"reason": "content_filter"}}}))

    assert caught.value.kind == "failed"


def test_a_network_failure_reads_as_cannot_reach_in_plain_words():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=_signed_in_store(), transport=httpx.MockTransport(handler))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "sys", [{"role": "user", "content": "hi"}], [])]

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(run())

    assert caught.value.kind == "cannot_reach"
    assert str(caught.value) == "Couldn't reach ChatGPT. Check your connection and try again."


def _refresh_answers_503(url, data):
    return 503, {}


def _refresh_cannot_connect(url, data):
    raise httpx.ConnectError("connection refused")


@pytest.mark.parametrize("refresh, kind", [
    (_refresh_answers_503, "failed"),
    (_refresh_cannot_connect, "cannot_reach"),
])
def test_a_refresh_that_fails_reads_as_a_plain_sentence(refresh, kind, monkeypatch):
    store = tokens.TokenStore(vault=_Vault())
    store.save("acct", {
        "client_id": "oaiapp_x", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() - 10,
    })
    monkeypatch.setattr(provider_module, "_post_form", refresh)
    provider = ChatGPTProvider({"provider": "chatgpt", "account": "acct"},
                               store=store, transport=httpx.MockTransport(lambda r: httpx.Response(500)))

    async def run():
        return [e async for e in provider.stream_turn("gpt-x", "sys", [{"role": "user", "content": "hi"}], [])]

    with pytest.raises(responses.ChatGPTError) as caught:
        asyncio.run(run())

    assert caught.value.kind == kind
    assert "http_503" not in str(caught.value)
