"""Local Anthropic-format endpoint so Claude Code can run on any LLM profile.

Claude Code speaks only Anthropic wire format (POST /v1/messages). The active
Gator profile may be an OpenAI-compatible API, a subscription sign-in
(ChatGPT/Copilot), or anything else the provider layer serves — none of which
accept Anthropic requests. This module mounts a small ASGI app at /agent-llm
that accepts Anthropic requests, drives the provider layer
(llm.registry.get_provider().stream_turn), and translates the StreamEvents
back into Anthropic SSE.

Auth is a per-process token (bridge_token()) handed to the agent through its
launch env as ANTHROPIC_API_KEY; the real profile credentials never leave the
backend. The mount is loopback-only in practice (the backend binds 127.0.0.1)
and sits outside the CSRF-protected router, like /agent-mcp, because its
client is a CLI process, not the browser.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

MOUNT_PATH = "/agent-llm"

_TOKEN: str | None = None


def bridge_token() -> str:
    global _TOKEN
    if _TOKEN is None:
        _TOKEN = secrets.token_urlsafe(32)
    return _TOKEN


def bridge_base_url() -> str:
    import agent_mcp

    return f"http://127.0.0.1:{agent_mcp.backend_port()}{MOUNT_PATH}"


def system_text(system: Any) -> str:
    """Anthropic `system` (string or content blocks) → plain string."""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    return " ".join(b.get("text", "") for b in system if isinstance(b, dict) and b.get("type") == "text")


def error_payload(err_type: str, message: str) -> dict:
    return {"type": "error", "error": {"type": err_type, "message": message}}


def error_response(status: int, err_type: str, message: str) -> JSONResponse:
    return JSONResponse(error_payload(err_type, message), status_code=status)


def _sse(event_type: str, data: dict) -> bytes:
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def check_auth(request: Request) -> bool:
    key = request.headers.get("x-api-key", "")
    if not key:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
    return bool(key) and secrets.compare_digest(key, bridge_token())


class SseTranslator:
    """Provider StreamEvents → Anthropic message SSE bytes."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        self.index = -1
        self.open_kind: str | None = None
        self.finished = False

    def message_start(self) -> bytes:
        return _sse("message_start", {
            "type": "message_start",
            "message": {
                "id": self.msg_id, "type": "message", "role": "assistant",
                "model": self.model, "content": [],
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })

    def _block_start(self, block: dict) -> bytes:
        self.index += 1
        return _sse("content_block_start", {
            "type": "content_block_start", "index": self.index, "content_block": block,
        })

    def _delta(self, delta: dict) -> bytes:
        return _sse("content_block_delta", {
            "type": "content_block_delta", "index": self.index, "delta": delta,
        })

    def _block_stop(self) -> bytes:
        return _sse("content_block_stop", {"type": "content_block_stop", "index": self.index})

    def _close_open(self) -> list[bytes]:
        if self.open_kind is None:
            return []
        self.open_kind = None
        return [self._block_stop()]

    def feed(self, event: dict) -> list[bytes]:
        kind = event.get("type")
        if kind == "text_delta":
            out = []
            if self.open_kind != "text":
                out += self._close_open()
                out.append(self._block_start({"type": "text", "text": ""}))
                self.open_kind = "text"
            out.append(self._delta({"type": "text_delta", "text": event.get("text", "")}))
            return out
        if kind == "thinking_delta":
            out = []
            if self.open_kind != "thinking":
                out += self._close_open()
                out.append(self._block_start({"type": "thinking", "thinking": ""}))
                self.open_kind = "thinking"
            out.append(self._delta({"type": "thinking_delta", "thinking": event.get("text", "")}))
            return out
        if kind == "tool_call":
            out = self._close_open()
            out.append(self._block_start({
                "type": "tool_use", "id": event.get("id", ""),
                "name": event.get("name", ""), "input": {},
            }))
            self.open_kind = "tool_use"
            out.append(self._delta({
                "type": "input_json_delta",
                "partial_json": json.dumps(event.get("inputs", {}), ensure_ascii=False),
            }))
            out.append(self._block_stop())
            self.open_kind = None
            return out
        if kind == "done":
            return self.finish(event)
        return []

    def finish(self, done: dict) -> list[bytes]:
        self.finished = True
        out = self._close_open()
        out.append(_sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": done.get("stop_reason") or "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": (done.get("usage") or {}).get("output_tokens", 0)},
        }))
        out.append(_sse("message_stop", {"type": "message_stop"}))
        return out


def final_message(done: dict, model: str) -> dict:
    """The done StreamEvent → one complete Anthropic message (stream=false)."""
    content: list[dict] = []
    thinking = done.get("thinking") or ""
    if thinking:
        content.append({"type": "thinking", "thinking": thinking})
    text = done.get("text") or ""
    if text:
        content.append({"type": "text", "text": text})
    for tc in done.get("tool_calls") or []:
        content.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.inputs})
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": done.get("stop_reason") or "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": (done.get("usage") or {}).get("input_tokens", 0),
            "output_tokens": (done.get("usage") or {}).get("output_tokens", 0),
        },
    }


app = FastAPI(docs_url=None, openapi_url=None)


async def _drive(provider, model: str, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int) -> AsyncIterator[bytes]:
    translator = SseTranslator(model)
    yield translator.message_start()
    try:
        async for event in provider.stream_turn(model, system, messages, tools, max_tokens=max_tokens):
            for chunk in translator.feed(event):
                yield chunk
    except Exception as exc:
        yield _sse("error", error_payload("api_error", f"{type(exc).__name__}: {exc}"))
        return
    if not translator.finished:
        # stream_turn must end with a done event; close the stream anyway so
        # the client never hangs on a truncated provider stream.
        for chunk in translator.finish({"stop_reason": "end_turn", "usage": {}}):
            yield chunk


@app.post("/v1/messages")
async def messages(request: Request):
    if not check_auth(request):
        return error_response(401, "authentication_error", "invalid x-api-key")
    try:
        body = await request.json()
    except Exception:
        return error_response(400, "invalid_request_error", "body must be JSON")

    from llm.registry import available_models, get_provider

    model = body.get("model") or ""
    if model not in available_models():
        return error_response(404, "not_found_error", f"model {model!r} is not in the active LLM profile")

    provider = get_provider(model)
    system = system_text(body.get("system"))
    msgs = body.get("messages") or []
    tools = [provider.normalize_tool_schema(t) for t in (body.get("tools") or [])]
    max_tokens = int(body.get("max_tokens") or 8192)

    if body.get("stream"):
        return StreamingResponse(
            _drive(provider, model, system, msgs, tools, max_tokens),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    done: dict | None = None
    try:
        async for event in provider.stream_turn(model, system, msgs, tools, max_tokens=max_tokens):
            if event.get("type") == "done":
                done = event
    except Exception as exc:
        return error_response(500, "api_error", f"{type(exc).__name__}: {exc}")
    if done is None:
        return error_response(500, "api_error", "provider stream ended without a done event")
    return JSONResponse(final_message(done, model))


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    if not check_auth(request):
        return error_response(401, "authentication_error", "invalid x-api-key")
    try:
        body = await request.json()
    except Exception:
        return error_response(400, "invalid_request_error", "body must be JSON")
    chars = len(system_text(body.get("system")))
    for m in body.get("messages") or []:
        chars += len(json.dumps(m.get("content"), default=str))
    return {"input_tokens": max(1, chars // 4)}
