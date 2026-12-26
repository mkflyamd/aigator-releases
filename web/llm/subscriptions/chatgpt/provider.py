"""ChatGPT plan provider: refreshes the sign-in and streams Responses API turns."""

from __future__ import annotations

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator

import httpx

from llm.base import LLMProvider, StreamEvent, ToolCall
from llm.subscriptions import outcomes
from llm.subscriptions.chatgpt import oauth, responses, tokens

_CONNECT_TIMEOUT = 15.0
_IDLE_TIMEOUT = 120.0


def _post_form(url: str, data: dict) -> tuple[int, dict]:
    response = httpx.post(url, data=data, timeout=_CONNECT_TIMEOUT + _IDLE_TIMEOUT)
    try:
        body = response.json() if response.content else {}
    except ValueError:
        body = {}
    return response.status_code, body


class ChatGPTProvider(LLMProvider):
    is_subscription = True
    supports_thinking = False
    supports_vision = True
    receives_tool_images = False

    def __init__(self, profile: dict, *, store: tokens.TokenStore | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._profile = profile
        self._account = profile.get("account", "")
        self._store = store or tokens.TokenStore()
        self._transport = transport

    def simple_complete(self, prompt: str, model: str | None = None, max_tokens: int = 200) -> str:
        messages = [{"role": "user", "content": prompt}]
        return self._run_sync(self._collect_text(model, messages)).strip()

    def describe_image(self, image: bytes, prompt: str, model: str | None = None, max_tokens: int = 700) -> str:
        data = base64.b64encode(image).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "text", "text": prompt},
        ]}]
        return self._run_sync(self._collect_text(model, messages)).strip()

    def _run_sync(self, coroutine) -> str:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coroutine).result()

    async def _collect_text(self, model: str | None, messages: list[dict]) -> str:
        mdl = model or self._profile.get("active_model", "")
        async for event in self.stream_turn(mdl, "", messages, []):
            if event["type"] == "done":
                return event["text"]
        return ""

    async def stream_turn(self, model, system, messages, tools, max_tokens=8192) -> AsyncIterator[StreamEvent]:
        try:
            record = await asyncio.to_thread(
                tokens.ensure_fresh_access, self._store, self._account, _post_form, oauth.TOKEN_URL
            )
        except tokens.SignInRequired as exc:
            raise responses.ChatGPTError("sign_in_interrupted" if exc.reused else "sign_in_required") from exc
        except oauth.OAuthError as exc:
            raise responses.ChatGPTError("failed") from exc
        except httpx.TransportError as exc:
            raise responses.ChatGPTError("cannot_reach") from exc
        body = responses.build_request(model, system, messages, tools)
        headers = {"Authorization": f"Bearer {record['access_token']}", "Accept": "text/event-stream"}
        timeout = httpx.Timeout(_IDLE_TIMEOUT, connect=_CONNECT_TIMEOUT)
        reader = responses.SSEReader()
        accumulator = responses.TurnAccumulator()
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout) as client:
                async with client.stream("POST", responses.RESPONSES_URL, json=body, headers=headers) as response:
                    if response.status_code != 200:
                        error_text = (await response.aread()).decode("utf-8", "replace")
                        raise responses.error_from_response(response.status_code, error_text)
                    async for line in response.aiter_lines():
                        payload = reader.feed(line)
                        if payload is not None:
                            for event in accumulator.feed(payload):
                                yield event
                    payload = reader.feed("")
                    if payload is not None:
                        for event in accumulator.feed(payload):
                            yield event
        except responses.ChatGPTError as error:
            outcomes.record(self._account, error.kind)
            raise
        except httpx.TransportError as exc:
            raise responses.ChatGPTError("cannot_reach") from exc
        done = accumulator.finish()
        outcomes.clear(self._account)
        yield done

    def build_tool_result_message(self, tool_calls: list[ToolCall], results: list[dict]) -> dict:
        if not tool_calls:
            raise ValueError("build_tool_result_message called with empty tool_calls list")
        content: list[dict] = []
        for tc, result in zip(tool_calls, results):
            if isinstance(result, dict) and "_images" in result:
                result = {k: v for k, v in result.items() if k != "_images"}
            text = result if isinstance(result, str) else json.dumps(result, default=str)
            content.append({"type": "tool_result", "tool_use_id": tc.id, "content": text})
        return {"role": "user", "content": content}

    def normalize_tool_schema(self, tool: dict) -> dict:
        return {
            "name": tool["name"],
            "description": tool.get("description", ""),
            "input_schema": tool.get("input_schema", {"type": "object", "properties": {}}),
        }
