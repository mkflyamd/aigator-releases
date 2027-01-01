"""The Remote control switch: one 12 hour window for Teams and Slack."""

from __future__ import annotations

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field

from remote import away, loop, status
from remote.master import Master
from remote.state import shared
from security import verify_csrf

router = APIRouter()


class HeldRequest(BaseModel):
    session_id: str


class AwayRequest(BaseModel):
    session_ids: list[str] = Field(max_length=200)


@router.get("/api/remote/status")
async def remote_status():
    return {**status.compute(shared()), **await loop.overview()}


@router.post("/api/remote/held/{action}", dependencies=[Depends(verify_csrf)])
async def remote_held(action: Literal["send-anyway", "cancel"], body: HeldRequest):
    if not await loop.resolve_held(action, body.session_id):
        raise HTTPException(status_code=409, detail="Nothing is waiting to send for that chat.")
    return {**status.compute(shared()), **await loop.overview()}


@router.post("/api/remote/arm", dependencies=[Depends(verify_csrf)])
def remote_arm():
    refused = status.arm(shared())
    if refused:
        raise HTTPException(status_code=409, detail=status.reason(refused))
    return status.compute(shared())


@router.post("/api/remote/restart", dependencies=[Depends(verify_csrf)])
def remote_restart():
    refused = status.restart(shared())
    if refused:
        raise HTTPException(status_code=409, detail=status.reason(refused))
    return status.compute(shared())


@router.post("/api/remote/disarm", dependencies=[Depends(verify_csrf)])
def remote_disarm():
    status.disarm(shared())
    return status.compute(shared())


@router.get("/api/remote/away")
async def remote_away():
    state = shared()
    away.warm()
    return await asyncio.to_thread(away.snapshot, state, Master(state).active())


@router.get("/api/remote/away/idle")
async def remote_away_idle():
    """The stored sessions nothing is running. Separate from the list above: it can take seconds when cold."""
    state = shared()
    return await asyncio.to_thread(away.idle_snapshot, state, Master(state).active())


@router.post("/api/remote/away", dependencies=[Depends(verify_csrf)])
async def remote_set_away(body: AwayRequest, background: BackgroundTasks):
    """Confirms the sessions chat may reach. Turns Remote on first when it is off, so the 12 hours start now."""
    state = shared()
    if not Master(state).active():
        refused = await asyncio.to_thread(status.arm, state)
        if refused:
            raise HTTPException(status_code=409, detail=status.reason(refused))
    added, _ = await asyncio.to_thread(away.apply_choice, state, body.session_ids, time.time())
    if added:
        background.add_task(away.resume_added, added, "Remote control")
    return {**status.compute(state), "away": await asyncio.to_thread(away.snapshot, state, True)}
