"""MCP connection save service: validation and orchestration shared by the
POST /api/config/mcp route and the chat connect_mcp_server tool. No FastAPI
imports; callers translate MCPSaveError into their own error surface."""
import logging
import threading
from typing import Literal

from pydantic import BaseModel

from mcp.manager import add_or_update

logger = logging.getLogger(__name__)

SAVE_DEADLINE_SECONDS = 30.0


class MCPConnectionRequest(BaseModel):
    transport: Literal["http", "stdio"] = "http"
    # http fields
    url: str = ""
    auth_type: str = "none"   # none | bearer | api_key | basic | oauth2
    auth_value: str = ""
    headers: dict[str, str] = {}
    oauth_provider_id: str = ""   # set when auth_type=oauth2
    # stdio fields
    command: str = ""
    args: list[str] = []
    env: dict[str, str] = {}
    # common
    name: str = ""            # empty = auto-detect from server
    connection_id: str = ""   # set on edit to keep id stable across rename
    defer_start: bool = False  # stdio: save awaiting approval; the setup stepper starts it


class MCPSaveError(Exception):
    def __init__(self, detail: str, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def save_connection(req: MCPConnectionRequest) -> dict:
    """Validate and save an MCP connection. Raises MCPSaveError on invalid input
    or a failed connect."""
    logger.info("save transport=%s name=%r url=%r command=%r args=%r",
                req.transport, req.name, req.url, req.command, req.args)
    if req.transport == "stdio":
        if not req.command.strip():
            raise MCPSaveError("command is required for stdio transport")
    else:
        if not req.url.strip():
            raise MCPSaveError("URL is required")
        # On edit, blank credential fields mean "keep existing" — the manager fills them in.
        is_edit = bool(req.connection_id.strip())
        # If the user supplies the credential via an explicit Authorization
        # header (common when pasting JSON configs with {placeholder}
        # templates), don't also demand auth_value — the header IS the
        # credential. This skips validation for bearer/api_key/basic when an
        # Authorization header is present.
        has_authz_header = any(str(k).lower() == "authorization" for k in (req.headers or {}))
        has_apikey_header = any(
            str(k).lower() in ("x-api-key", "api-key", "apikey")
            or str(k).lower().endswith("-api-key") or str(k).lower().endswith("-key")
            for k in (req.headers or {})
        )
        if not is_edit:
            if req.auth_type in ("bearer", "api_key") and not req.auth_value.strip() and not (has_authz_header or has_apikey_header):
                raise MCPSaveError("Token/key is required for this auth type")
            if req.auth_type == "basic" and not has_authz_header:
                if not req.auth_value.strip() or ":" not in req.auth_value:
                    raise MCPSaveError("Basic auth requires 'identifier:secret' (e.g. 'email@example.com:api_token')")
            if req.auth_type == "oauth2" and not req.oauth_provider_id.strip():
                raise MCPSaveError("Click 'Sign in with OAuth' before saving.")
        else:
            # Edit: only validate if user actually typed something new.
            if req.auth_type == "basic" and req.auth_value.strip() and ":" not in req.auth_value:
                raise MCPSaveError("Basic auth requires 'identifier:secret' (e.g. 'email@example.com:api_token')")
    try:
        result = add_or_update(req.model_dump())
    except Exception as e:
        logger.warning("add_or_update raised unhandled exception url=%r cmd=%r: %s",
                       req.url or None, req.command or None, e)
        raise MCPSaveError(str(e))
    if not result.get("ok"):
        logger.warning("add_or_update failed url=%r cmd=%r: %s",
                       req.url or None, req.command or None, result.get("error"))
        if result.get("oauth_required"):
            # Return 200 with oauth_required payload — frontend handles it specially
            return result
        if result.get("auth_probe_failed"):
            # Return 200 so the frontend can re-render the form with the Headers field focused
            return result
        raise MCPSaveError(result.get("error", "Failed to connect"))
    logger.info("save ok name=%r tool_count=%s status=%s", result.get("name"),
                result.get("tool_count"), result.get("status"))
    return result


def save_connection_within_deadline(
    req: MCPConnectionRequest, timeout: float | None = None
) -> dict:
    """save_connection() with an overall wall-clock deadline covering validation,
    discovery and retries. On expiry the caller gets MCPSaveError(504); the
    abandoned worker is a daemon thread and finishes (or fails) on its own."""
    if timeout is None:
        timeout = SAVE_DEADLINE_SECONDS
    box: dict = {}

    def _run() -> None:
        try:
            box["result"] = save_connection(req)
        except BaseException as e:  # re-raised on the caller's thread
            box["error"] = e

    worker = threading.Thread(target=_run, name="mcp-save", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise MCPSaveError(f"connection attempt timed out after {timeout:g}s", status_code=504)
    if "error" in box:
        raise box["error"]
    return box["result"]
