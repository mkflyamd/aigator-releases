"""GitHub Copilot plan provider: runs the Copilot CLI in ACP mode, one session per turn."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections import deque
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator

from llm.base import LLMProvider, StreamEvent, ToolCall
from llm.subscriptions import outcomes, turn_tools
from llm.subscriptions.copilot import acp, bridge, install, launch, signin

logger = logging.getLogger(__name__)

_PROTOCOL_VERSION = 1
_STREAM_LIMIT = 16 * 1024 * 1024
_STOP_WAIT = 5.0
_HANDSHAKE_SECONDS = 60.0
_IDLE_SECONDS = 300.0
_STDERR_LINES = 20
_STDERR_TAIL_CHARS = 2000
_END = object()
_TOOL_DONE = object()
_INITIALIZE = {
    "protocolVersion": _PROTOCOL_VERSION,
    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
}
_MESSAGES = {
    "failed": "GitHub Copilot couldn't finish this request. Try again; if it keeps failing, check the Copilot CLI.",
    "not_installed": "The GitHub Copilot CLI isn't installed. Install it in Settings > AI Model.",
    "sign_in_required": "Sign in to GitHub Copilot in Settings > AI Model, then try again.",
    "model_unavailable": "GitHub Copilot doesn't offer that model on your account. Pick another one.",
    "blocked": "GitHub is blocking Copilot for this account. Settings > AI Model says who can allow it.",
}
_SECRET = re.compile(r"(Bearer\s+)\S+|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]+|\bgithub_pat_[A-Za-z0-9_]+", re.IGNORECASE)
_SIGN_IN_WORDS = ("auth", "sign in", "sign-in", "login", "log in")
# GitHub's policy refusals also say "unauthorized", so they are matched before the sign-in words.
_BLOCKED_WORDS = ("not authorized to use this copilot feature", "access denied by policy")


class CopilotError(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(_MESSAGES[kind])
        self.kind = kind


def is_blocked(error: Exception) -> bool:
    return isinstance(error, acp.AcpError) and any(word in str(error).lower() for word in _BLOCKED_WORDS)


def _failure_kind(error: Exception) -> str:
    if not isinstance(error, acp.AcpError):
        return "failed"
    text = f"{error.code} {error}".lower()
    if 'model "' in text and "is not available" in text:
        return "model_unavailable"
    if is_blocked(error):
        return "blocked"
    if any(word in text for word in _SIGN_IN_WORDS):
        return "sign_in_required"
    return "failed"


def _redacted(text: str) -> str:
    return _SECRET.sub(lambda match: (match.group(1) or "") + "[redacted]", text)[-_STDERR_TAIL_CHARS:]


async def _drain_stderr(stream, lines: deque) -> None:
    while True:
        line = await stream.readline()
        if not line:
            return
        lines.append(line.decode("utf-8", errors="replace").rstrip())


def _approve_granted(names: list[str]) -> acp.Approve:
    granted = set(names)

    # An MCP request arrives as kind "other" titled with the tool's name. A built-in's title can be
    # text the model wrote (for a shell, the command itself), so nothing looser than this is safe.
    async def approve(tool_call: dict) -> bool:
        return tool_call.get("kind") == "other" and tool_call.get("title") in granted

    return approve


def _text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind == "tool_use":
            parts.append(f"[tool call {block.get('name', '')} {json.dumps(block.get('input', {}), default=str)}]")
        elif kind == "tool_result":
            parts.append(f"[tool result {_text(block.get('content', ''))}]")
        elif kind == "image":
            parts.append("[image]")
    return "\n".join(part for part in parts if part)


def transcript(system, messages: list[dict]) -> str:
    sections = []
    if system:
        sections.append(f"System instructions:\n{_text(system)}")
    sections.extend(f"{message['role']}:\n{_text(message['content'])}" for message in messages)
    return "\n\n".join(sections)


async def _forward_side_events(events: asyncio.Queue, chunks: asyncio.Queue) -> None:
    while True:
        chunks.put_nowait({"type": "side", "event": await events.get()})


def _accepts_http_mcp(initialized) -> bool:
    capabilities = (initialized or {}).get("agentCapabilities") or {}
    return bool((capabilities.get("mcpCapabilities") or {}).get("http"))


async def _pump(stream, conn: acp.Connection) -> None:
    try:
        while True:
            line = await stream.readline()
            if not line:
                return
            await conn.receive(line)
    finally:
        conn.close()


def _models_in(created: dict) -> list[dict]:
    """The models a new session offers, the current one first."""
    models = created.get("models") or {}
    current = models.get("currentModelId")
    offered = [(m.get("modelId"), m.get("name")) for m in models.get("availableModels") or []]
    if not offered:
        option = next((o for o in created.get("configOptions") or []
                       if "model" in (o.get("category"), o.get("id"))), {})
        current = option.get("currentValue")
        offered = [(o.get("value"), o.get("name")) for o in option.get("options") or [] if isinstance(o, dict)]
    listed = [{"id": mid, "label": name or mid} for mid, name in offered if mid]
    return sorted(listed, key=lambda model: model["id"] != current)


async def list_models(argv: list[str] | None = None, cwd: str | None = None) -> list[dict]:
    """The models the signed-in account offers; empty when the CLI names none."""
    if argv is None:
        binary = install.find_binary()
        if binary is None or not signin.signed_in():
            return []
        argv = launch.command(binary)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=signin.environment(os.environ), limit=_STREAM_LIMIT, **launch.popen_kwargs(),
    )

    async def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        await proc.stdin.drain()

    async def refuse(_tool_call: dict) -> bool:
        return False

    conn = acp.Connection(send=send, approve=refuse, on_notification=lambda *_: None)
    reader = asyncio.ensure_future(_pump(proc.stdout, conn))
    try:
        await asyncio.wait_for(conn.request("initialize", _INITIALIZE), _HANDSHAKE_SECONDS)
        created = await asyncio.wait_for(conn.request(
            "session/new", {"cwd": cwd or os.path.expanduser("~"), "mcpServers": []}), _HANDSHAKE_SECONDS)
        return _models_in(created)
    finally:
        reader.cancel()
        if proc.returncode is None:
            await asyncio.to_thread(launch.kill_tree, proc.pid)
        await proc.wait()


class CopilotProvider(LLMProvider):
    is_subscription = True
    supports_thinking = False
    supports_vision = False
    receives_tool_images = False

    def __init__(self, profile: dict, *, argv: list[str] | None = None,
                 approve: acp.Approve | None = None, cwd: str | None = None,
                 run_tool: bridge.ToolRunner | None = None, bridge_url: str | None = None) -> None:
        self._profile = profile
        self._argv = argv
        self._approve = approve
        self._cwd = cwd or os.path.expanduser("~")
        self._run_tool = run_tool or bridge.no_tools
        self._bridge_url = bridge_url

    def simple_complete(self, prompt: str, model: str | None = None, max_tokens: int = 200) -> str:
        messages = [{"role": "user", "content": prompt}]
        return self._run_sync(self._collect_text(messages)).strip()

    def _run_sync(self, coroutine) -> str:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coroutine).result()

    async def _collect_text(self, messages: list[dict]) -> str:
        async for event in self.stream_turn("", "", messages, []):
            if event["type"] == "done":
                return event["text"]
        return ""

    def _command(self, model: str) -> list[str]:
        # The caller's model counts only if this plan lists it; anything else means the plan's own choice.
        if model not in self._profile.get("models", []):
            model = self._profile.get("active_model", "")
        if self._argv is not None:
            return [*self._argv, *launch.model_arguments(model)]
        binary = install.find_binary()
        if binary is None:
            raise CopilotError("not_installed")
        if not signin.signed_in():
            raise CopilotError("sign_in_required")
        return [*launch.command(binary), *launch.model_arguments(model)]

    async def stream_turn(self, model, system, messages, tools, max_tokens=8192) -> AsyncIterator[StreamEvent]:
        proc = await asyncio.create_subprocess_exec(
            *self._command(model),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=signin.environment(os.environ),
            limit=_STREAM_LIMIT,
            **launch.popen_kwargs(),
        )
        chunks: asyncio.Queue = asyncio.Queue()

        def on_notification(method: str, params: dict) -> None:
            if method != "session/update":
                return
            update = params.get("update") or {}
            if update.get("sessionUpdate") == "agent_message_chunk":
                text = (update.get("content") or {}).get("text", "")
                if text:
                    chunks.put_nowait({"type": "text_delta", "text": text})

        async def send(message: dict) -> None:
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            await proc.stdin.drain()

        approve = self._approve or _approve_granted([tool["name"] for tool in tools or []])
        conn = acp.Connection(send=send, approve=approve, on_notification=on_notification)
        reader = asyncio.ensure_future(_pump(proc.stdout, conn))
        stderr_lines: deque = deque(maxlen=_STDERR_LINES)
        stderr_reader = asyncio.ensure_future(_drain_stderr(proc.stderr, stderr_lines))
        failure = None
        turn = turn_tools.current.get()
        run_tool = turn.run if turn is not None else self._run_tool
        running = 0

        async def run_counted(name: str, inputs: dict) -> dict:
            nonlocal running
            running += 1
            try:
                return await run_tool(name, inputs)
            finally:
                running -= 1
                chunks.put_nowait(_TOOL_DONE)

        forward = asyncio.ensure_future(_forward_side_events(turn.events, chunks)) if turn is not None else None
        prompt = None
        token = None
        finished = False
        try:
            initialized = await asyncio.wait_for(conn.request("initialize", _INITIALIZE), _HANDSHAKE_SECONDS)
            servers: list[dict] = []
            if tools and _accepts_http_mcp(initialized):
                token = bridge.issue(tools, run_counted)
                servers = [bridge.server_entry(self._bridge_url or bridge.endpoint(), token)]
            created = await asyncio.wait_for(conn.request("session/new", {"cwd": self._cwd, "mcpServers": servers}),
                                             _HANDSHAKE_SECONDS)
            prompt = asyncio.ensure_future(conn.request("session/prompt", {
                "sessionId": created["sessionId"],
                "prompt": [{"type": "text", "text": transcript(system, messages)}],
            }))
            prompt.add_done_callback(lambda _: chunks.put_nowait(_END))
            parts: list[str] = []
            while True:
                try:
                    item = await asyncio.wait_for(chunks.get(), _IDLE_SECONDS)
                except asyncio.TimeoutError:
                    # A running tool keeps the CLI quiet; one that just finished has already queued _TOOL_DONE.
                    if running or not chunks.empty():
                        continue
                    raise
                if item is _END:
                    break
                if item is _TOOL_DONE:
                    continue
                if item["type"] == "text_delta":
                    parts.append(item["text"])
                yield item
            result = prompt.result()
            finished = True
        except (acp.AcpError, OSError) as error:
            kind = _failure_kind(error)
            failure = (kind, getattr(error, "code", type(error).__name__))
            if kind == "sign_in_required":
                outcomes.record("copilot", outcomes.SIGNED_OUT)
            elif kind == "blocked":
                outcomes.record("copilot", outcomes.BLOCKED)
            raise CopilotError(kind) from None
        finally:
            reader.cancel()
            if forward is not None:
                forward.cancel()
            if token is not None:
                bridge.revoke(token)
            if finished:
                outcomes.clear("copilot")
                proc.stdin.close()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), _STOP_WAIT)
                if proc.returncode is None:
                    await asyncio.to_thread(launch.kill_tree, proc.pid)
            else:
                if proc.returncode is None:
                    await asyncio.to_thread(launch.kill_tree, proc.pid)
                if prompt is not None:
                    prompt.cancel()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(conn.cancel_pending(), _STOP_WAIT)
            await proc.wait()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stderr_reader, _STOP_WAIT)
            stderr_reader.cancel()
            if failure is not None:
                logger.warning("Copilot CLI turn failed (%s, %s): %s", failure[0], failure[1],
                               _redacted("\n".join(stderr_lines)))

        text = "".join(parts)
        yield {
            "type": "done",
            "stop_reason": "max_tokens" if (result or {}).get("stopReason") == "max_tokens" else "end_turn",
            "text": text,
            "thinking": "",
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "raw_content": [{"type": "text", "text": text}] if text else [],
            "tool_calls": [],
        }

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
