"""ACP client for the Copilot CLI: newline-delimited JSON-RPC over the CLI's stdio."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Awaitable, Callable

METHOD_NOT_FOUND = -32601
PERMISSION_METHOD = "session/request_permission"

Send = Callable[[dict], Awaitable[None]]
Approve = Callable[[dict], Awaitable[bool]]
Notify = Callable[[str, dict], None]


class AcpError(Exception):
    def __init__(self, code, message: str = "") -> None:
        super().__init__(message or str(code))
        self.code = code


def permission_outcome(options: list[dict], approved: bool) -> dict:
    wanted = "allow_once" if approved else "reject_once"
    for option in options:
        if option.get("kind") == wanted:
            return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


class Connection:
    def __init__(self, *, send: Send, approve: Approve, on_notification: Notify) -> None:
        self._send = send
        self._approve = approve
        self._on_notification = on_notification
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future] = {}
        self._answering: dict = {}
        self._closed = False

    async def request(self, method: str, params: dict):
        if self._closed:
            raise AcpError("connection_closed")
        request_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = future
        await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return await future

    async def receive(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if method is None:
            self._resolve(message)
        elif "id" not in message:
            self._on_notification(method, message.get("params") or {})
        elif method == PERMISSION_METHOD:
            self._answering[message["id"]] = asyncio.ensure_future(
                self._answer_permission(message["id"], message.get("params") or {})
            )
        else:
            await self._send({"jsonrpc": "2.0", "id": message["id"],
                              "error": {"code": METHOD_NOT_FOUND, "message": f"{method} is not available"}})

    async def cancel_pending(self) -> None:
        for request_id, task in list(self._answering.items()):
            task.cancel()
            await self._send({"jsonrpc": "2.0", "id": request_id,
                              "result": {"outcome": {"outcome": "cancelled"}}})
        self._answering.clear()

    def close(self) -> None:
        self._closed = True
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(AcpError("connection_closed"))
        self._waiting.clear()

    def _resolve(self, message: dict) -> None:
        future = self._waiting.pop(message.get("id"), None)
        if future is None or future.done():
            return
        if "error" in message:
            error = message["error"] or {}
            future.set_exception(AcpError(error.get("code"), error.get("message", "")))
        else:
            future.set_result(message.get("result"))

    async def _answer_permission(self, request_id, params: dict) -> None:
        try:
            approved = await self._approve(params.get("toolCall") or {})
        except Exception:
            approved = False
        result = permission_outcome(params.get("options") or [], approved)
        self._answering.pop(request_id, None)
        await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})
