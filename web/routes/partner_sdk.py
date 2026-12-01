"""Partner SDK API: pairing, shelf, events and rail control for host apps."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from partner_sdk import windows
from partner_sdk.auth import require_browser_origin, require_scope
from partner_sdk.store import Grant, store
from pydantic import BaseModel, Field
from security import require_shell_key, verify_csrf

router = APIRouter(prefix="/api/sdk")


class PairRequest(BaseModel):
    host_name: str = Field(min_length=1, max_length=80, pattern=r"\S")


class PinRequest(BaseModel):
    label: str = Field(max_length=200, pattern=r"\S")
    url: str = Field(default="", max_length=2000, pattern=r"^(https?://\S*)?$")


@router.get("/pair/ping")
async def pair_ping():
    return {"gator": True}


@router.post("/pair/request", status_code=202, dependencies=[Depends(require_browser_origin)])
async def pair_request(body: PairRequest, request: Request):
    return {"id": store.request_pairing(body.host_name.strip(), request.headers["origin"])}


@router.get("/pair/status/{pairing_id}")
async def pair_status(pairing_id: str, request: Request):
    return store.pairing_status(pairing_id, request.headers.get("origin", ""))


@router.get("/context")
async def get_context(grant: Grant = Depends(require_scope("context:read"))):
    return {"items": store.items()}


@router.post("/context/pin", status_code=201)
async def pin(body: PinRequest, grant: Grant = Depends(require_scope("context:write"))):
    try:
        return store.add_item(body.label.strip(), body.url, "user" if grant.is_ui else "host")
    except ValueError:
        raise HTTPException(status_code=409, detail="Shelf is full")


@router.delete("/context/pin/{item_id}")
async def unpin(item_id: str, grant: Grant = Depends(require_scope("context:write"))):
    if not store.remove_item(item_id):
        raise HTTPException(status_code=404, detail="No such item")
    return {"ok": True}


async def sse_frames(queue: asyncio.Queue, heartbeat_s: float = 15.0):
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), heartbeat_s)
        except asyncio.TimeoutError:
            yield ": ping\n\n"
            continue
        yield f"data: {json.dumps(event)}\n\n"


@router.get("/events")
async def events(grant: Grant = Depends(require_scope("context:read"))):
    async def stream():
        queue = store.subscribe()
        try:
            yield ": connected\n\n"
            async with contextlib.aclosing(sse_frames(queue)) as frames:
                async for frame in frames:
                    yield frame
        finally:
            store.unsubscribe(queue)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


class LayoutInset(BaseModel):
    inset: int = Field(ge=0, le=4000)


class ApprovalAnswer(BaseModel):
    id: str
    allow: bool


@router.post("/rail/open")
async def rail_open(grant: Grant = Depends(require_scope("rail"))):
    hwnd = windows.capture_foreground({os.getpid(), os.getppid()})
    if hwnd is None:
        raise HTTPException(status_code=409, detail="No host window in the foreground")
    store.set_host_window(hwnd)
    store.enqueue_shell_command({"type": "rail.open"})
    return {"ok": True}


@router.post("/rail/close")
async def rail_close(grant: Grant = Depends(require_scope("rail"))):
    store.set_host_window(None)
    store.enqueue_shell_command({"type": "rail.close"})
    return {"ok": True}


APPS = [{"id": "context", "label": "Context"}, {"id": "outlook", "label": "Outlook"}]


class OpenAppRequest(BaseModel):
    app_id: str


@router.get("/apps")
async def list_apps(grant: Grant = Depends(require_scope("apps:open"))):
    return APPS


@router.post("/apps/open")
async def open_app(body: OpenAppRequest, grant: Grant = Depends(require_scope("apps:open"))):
    if body.app_id not in {a["id"] for a in APPS}:
        raise HTTPException(status_code=404, detail="No such app")
    store.enqueue_shell_command({"type": "pane.open", "app_id": body.app_id})
    return {"ok": True}


@router.post("/shell/poll",dependencies=[Depends(require_shell_key), Depends(verify_csrf)])
async def shell_poll():
    hwnd = store.host_window()
    host = None
    if hwnd is not None:
        host = windows.host_state(hwnd)
        if not host["alive"]:
            store.set_host_window(None)
    return {
        "approvals": store.pending_approvals(),
        "commands": store.drain_shell_commands(),
        "host": host,
    }


@router.post("/shell/approve", dependencies=[Depends(require_shell_key), Depends(verify_csrf)])
async def shell_approve(body: ApprovalAnswer):
    if not store.resolve(body.id, body.allow):
        raise HTTPException(status_code=404, detail="No such pending request")
    return {"ok": True}


@router.post("/shell/layout", dependencies=[Depends(require_shell_key), Depends(verify_csrf)])
async def shell_layout(body: LayoutInset):
    store.publish_layout(body.inset)
    return {"ok": True}


@router.post("/shell/handoff", status_code=201, dependencies=[Depends(require_shell_key), Depends(verify_csrf)])
async def shell_handoff(body: PinRequest):
    try:
        return store.hand_to_composer(body.label.strip(), body.url)
    except ValueError:
        raise HTTPException(status_code=409, detail="Shelf is full")
