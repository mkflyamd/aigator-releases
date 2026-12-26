"""Gator's tools for the Copilot CLI: an MCP endpoint that answers only the token of a live turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

MOUNT_PATH = "/copilot-mcp"
SERVER_NAME = "gator"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

ToolRunner = Callable[[str, dict], Awaitable[dict]]


class _Grant:
    def __init__(self, tools: dict[str, dict], run: ToolRunner) -> None:
        self.tools = tools
        self.run = run
        self.calls: dict[tuple[str, str], asyncio.Future] = {}
        self.revoked = False


_grants: dict[str, _Grant] = {}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def mcp_tool(tool: dict) -> dict:
    return {
        "name": tool["name"],
        "description": tool.get("description", ""),
        "inputSchema": tool.get("input_schema") or {"type": "object", "properties": {}},
    }


def issue(tools: list[dict], run: ToolRunner) -> str:
    token = secrets.token_urlsafe(32)
    _grants[_digest(token)] = _Grant({tool["name"]: mcp_tool(tool) for tool in tools}, run)
    return token


def revoke(token: str) -> None:
    grant = _grants.pop(_digest(token), None)
    if grant is None:
        return
    grant.revoked = True
    for call in list(grant.calls.values()):
        call.cancel()


def server_entry(url: str, token: str) -> dict:
    return {
        "type": "http",
        "name": SERVER_NAME,
        "url": url,
        "headers": [{"name": "Authorization", "value": f"Bearer {token}"}],
    }


def endpoint() -> str:
    import agent_mcp

    return f"http://127.0.0.1:{agent_mcp.backend_port()}{MOUNT_PATH}/"


async def no_tools(name: str, inputs: dict) -> dict:
    return {"error": "tool_unavailable", "tool": name}


def _rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _result(text: str, is_error: bool) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


async def _run(grant: _Grant, name: str, arguments: dict) -> dict:
    key = (name, json.dumps(arguments, sort_keys=True, default=str))
    call = grant.calls.get(key)
    if call is None:
        call = asyncio.ensure_future(grant.run(name, arguments))
        grant.calls[key] = call
        call.add_done_callback(lambda _: grant.calls.pop(key, None))
    try:
        outcome = await asyncio.shield(call)
    except asyncio.CancelledError:
        if not grant.revoked:
            raise
        return _result("The turn ended before this tool finished.", is_error=True)
    except Exception:
        logger.exception("Copilot bridge tool %s failed", name)
        return _result("The tool did not finish.", is_error=True)
    outcome.pop("_images", None)
    return _result(json.dumps(outcome, default=str), is_error="error" in outcome)


async def _dispatch(grant: _Grant, body: dict) -> dict | None:
    method, request_id, params = body.get("method"), body.get("id"), body.get("params") or {}
    if request_id is None:
        return None
    if method == "initialize":
        wanted = params.get("protocolVersion")
        result = {
            "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "1"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": list(grant.tools.values())}
    elif method == "tools/call":
        name = params.get("name")
        if name not in grant.tools:
            return _rpc_error(request_id, -32602, "Unknown tool.")
        result = await _run(grant, name, params.get("arguments") or {})
    else:
        return _rpc_error(request_id, -32601, "Method not found.")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _bearer(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else None


async def _respond(request: Request) -> Response:
    token = _bearer(request)
    grant = _grants.get(_digest(token)) if token else None
    if grant is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse(_rpc_error(None, -32700, "Expected one JSON-RPC message."), status_code=400)
    reply = await _dispatch(grant, body)
    return Response(status_code=202) if reply is None else JSONResponse(reply)


async def app(scope, receive, send):
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    if scope["type"] != "http":
        return
    response = await _respond(Request(scope, receive))
    await response(scope, receive, send)
