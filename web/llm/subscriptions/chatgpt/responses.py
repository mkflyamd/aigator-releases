"""Responses API wire format for a ChatGPT plan: request body, stream events and error mapping."""

from __future__ import annotations

import base64
import json
from typing import Any

from llm.base import ToolCall
from tool_pipeline import project_json_schema

RESOURCE = "https://api.openai.com/v1"
RESPONSES_URL = RESOURCE + "/responses"
MODELS_URL = RESOURCE + "/models"
TOOL_NAMESPACE = "gator"

_MESSAGES = {
    "usage_limit": "You've reached your ChatGPT plan limit for now. Requests still go through and may fail until it resets. Check your usage in ChatGPT settings.",
    "not_eligible": "ChatGPT plan access isn't available for this account. Requests were not sent again.",
    "route_not_supported": "This request route isn't supported for ChatGPT plan access. Check the app build.",
    "config": "ChatGPT plan access isn't set up correctly. Fix the app configuration before trying again.",
    "sign_in_required": "Your ChatGPT sign-in ended; sign in again in Settings > AI Model.",
    "sign_in_interrupted": "Your ChatGPT sign-in ended; the connection may have dropped while it was refreshing. Sign in again in Settings > AI Model.",
    "unsupported_capability": "ChatGPT plan access doesn't support something in this request.",
    "unavailable": "ChatGPT couldn't check your plan usage right now. Try again shortly.",
    "cannot_reach": "Couldn't reach ChatGPT. Check your connection and try again.",
    "failed": "ChatGPT couldn't finish this response. Try again.",
}

_ERROR_KINDS = {
    (429, "subscription_sharing_usage_limit_exceeded"): "usage_limit",
    (403, "subscription_sharing_user_not_eligible"): "not_eligible",
    (403, "subscription_sharing_route_not_supported"): "route_not_supported",
    (403, "chatpass_v2_scope_not_authorized"): "config",
    (403, "chatpass_v2_invalid_authorization_context"): "config",
    (401, "subscription_sharing_invalid_user"): "sign_in_required",
    (400, "subscription_sharing_unsupported_capability"): "unsupported_capability",
    (503, "subscription_sharing_usage_unavailable"): "unavailable",
    (503, "subscription_sharing_user_unavailable"): "unavailable",
}

_CODE_KINDS = {code: kind for (_status, code), kind in _ERROR_KINDS.items()}


class ChatGPTError(Exception):
    def __init__(self, kind: str, *, status: int | None = None, param: str | None = None):
        super().__init__(_MESSAGES[kind])
        self.kind = kind
        self.status = status
        self.param = param


def error_from_response(status: int, body_text: str) -> ChatGPTError:
    try:
        error = json.loads(body_text).get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    code = error.get("code")
    kind = _ERROR_KINDS.get((status, code)) or ("sign_in_required" if status == 401 else "failed")
    return ChatGPTError(kind, status=status, param=error.get("param"))


def _function_tool(tool: dict) -> dict:
    return {
        "type": "function",
        "name": tool["name"],
        "description": tool.get("description", ""),
        "parameters": project_json_schema(
            tool.get("input_schema") or {"type": "object", "properties": {}}
        ),
    }


def _image_url(source: dict) -> str:
    return f"data:{source.get('media_type', 'image/png')};base64,{source.get('data', '')}"


def _user_items(content) -> list[dict]:
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    items: list[dict] = []
    parts: list[dict] = []
    for block in content:
        btype = block.get("type")
        if btype == "tool_result":
            tool_content = block.get("content", "")
            if isinstance(tool_content, list):
                tool_content = " ".join(b.get("text", "") for b in tool_content if b.get("type") == "text")
            items.append({"type": "function_call_output", "call_id": block.get("tool_use_id", ""),
                          "output": tool_content or ""})
        elif btype == "text" and block.get("text"):
            parts.append({"type": "input_text", "text": block["text"]})
        elif btype == "image":
            parts.append({"type": "input_image", "image_url": _image_url(block.get("source", {}))})
    if len(parts) == 1 and parts[0]["type"] == "input_text":
        items.append({"role": "user", "content": parts[0]["text"]})
    elif parts:
        items.append({"role": "user", "content": parts})
    return items


def _assistant_items(content) -> list[dict]:
    if isinstance(content, str):
        return [{"role": "assistant", "content": content}] if content else []
    items: list[dict] = []
    text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
    if text:
        items.append({"role": "assistant", "content": text})
    for block in content:
        if block.get("type") == "tool_use":
            items.append({"type": "function_call", "call_id": block.get("id", ""),
                          "name": block.get("name", ""),
                          "arguments": json.dumps(block.get("input", {}))})
    return items


def _input_items(messages: list[dict]) -> list[dict]:
    items: list[dict] = []
    for message in messages:
        if message.get("role") == "assistant":
            items.extend(_assistant_items(message.get("content", "")))
        else:
            items.extend(_user_items(message.get("content", "")))
    return items


def _system_text(system) -> str:
    if isinstance(system, str):
        return system
    return " ".join(b.get("text", "") for b in system if b.get("type") == "text")


def build_request(model: str, system, messages: list[dict], tools: list[dict]) -> dict:
    body: dict[str, Any] = {
        "model": model,
        "instructions": _system_text(system),
        "input": _input_items(messages),
        "store": False,
        "stream": True,
    }
    if tools:
        body["tools"] = [{
            "type": "namespace",
            "name": TOOL_NAMESPACE,
            "description": "Gator tools",
            "tools": [_function_tool(t) for t in tools],
        }]
    return body


def visible_models(payload: dict) -> list[dict]:
    return [
        {"slug": m["slug"], "display_name": m.get("display_name") or m["slug"]}
        for m in payload.get("models", [])
        if m.get("visibility") == "list" and m.get("slug")
    ]


class SSEReader:
    def __init__(self) -> None:
        self._data: list[str] = []

    def feed(self, line: str) -> dict | None:
        if line == "":
            if not self._data:
                return None
            payload = "\n".join(self._data)
            self._data = []
            if payload == "[DONE]":
                return None
            try:
                return json.loads(payload)
            except ValueError as exc:
                raise ChatGPTError("failed") from exc
        if line.startswith("data:"):
            value = line[5:]
            self._data.append(value[1:] if value.startswith(" ") else value)
        return None


class TurnAccumulator:
    def __init__(self) -> None:
        self._text: list[str] = []
        self._calls: list[dict] = []
        self._call_ids: dict[str, str] = {}
        self._usage = {"input_tokens": 0, "output_tokens": 0}
        self._completed = False
        self._stop_reason = "end_turn"

    def feed(self, event: dict) -> list[dict]:
        try:
            return self._handle(event)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ChatGPTError("failed") from exc

    def _handle(self, event: dict) -> list[dict]:
        kind = event.get("type")
        if kind == "response.output_text.delta":
            delta = event.get("delta", "")
            self._text.append(delta)
            return [{"type": "text_delta", "text": delta}]
        if kind == "response.output_item.added" and event["item"].get("type") == "function_call":
            item = event["item"]
            self._call_ids[item["id"]] = item["call_id"]
            return [{"type": "tool_call_start", "tool_name": item["name"], "call_id": item["call_id"]}]
        if kind == "response.function_call_arguments.delta":
            call_id = self._call_ids.get(event.get("item_id", ""), event.get("item_id", ""))
            return [{"type": "tool_call_progress", "call_id": call_id,
                     "bytes_received": len(event.get("delta", ""))}]
        if kind == "response.output_item.done" and event["item"].get("type") == "function_call":
            item = event["item"]
            inputs = json.loads(item.get("arguments") or "{}")
            self._calls.append({"id": item["call_id"], "name": item["name"], "inputs": inputs})
            return [{"type": "tool_call", "id": item["call_id"], "name": item["name"], "inputs": inputs}]
        if kind == "response.completed":
            self._record_usage(event)
            return []
        if kind == "response.incomplete":
            reason = ((event.get("response") or {}).get("incomplete_details") or {}).get("reason")
            if reason != "max_output_tokens":
                raise ChatGPTError("failed")
            self._record_usage(event)
            self._stop_reason = "max_tokens"
            return []
        if kind in ("response.failed", "error"):
            error = (event.get("response") or {}).get("error") or event.get("error") or {}
            raise ChatGPTError(_CODE_KINDS.get(error.get("code"), "failed"))
        return []

    def _record_usage(self, event: dict) -> None:
        response = event.get("response") or {}
        usage = response.get("usage") or {}
        self._usage = {"input_tokens": usage.get("input_tokens", 0),
                       "output_tokens": usage.get("output_tokens", 0)}
        self._completed = True

    def finish(self) -> dict:
        if not self._completed:
            raise ChatGPTError("failed")
        text = "".join(self._text)
        raw_content: list[dict] = []
        if text:
            raw_content.append({"type": "text", "text": text})
        for call in self._calls:
            raw_content.append({"type": "tool_use", "id": call["id"], "name": call["name"],
                                "input": call["inputs"]})
        return {
            "type": "done",
            "stop_reason": "tool_use" if self._calls else self._stop_reason,
            "text": text,
            "thinking": "",
            "usage": dict(self._usage),
            "raw_content": raw_content,
            "tool_calls": [ToolCall(id=c["id"], name=c["name"], inputs=c["inputs"]) for c in self._calls],
        }
