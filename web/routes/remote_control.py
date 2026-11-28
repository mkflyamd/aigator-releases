"""The Remote control switch: one 12 hour window for Teams and Slack."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from remote import loop, status
from remote.state import shared
from security import verify_csrf

router = APIRouter()


class HeldRequest(BaseModel):
    session_id: str


@router.get("/api/remote/status")
async def remote_status():
    return {**status.compute(shared()), **loop.overview()}


@router.post("/api/remote/held/{action}", dependencies=[Depends(verify_csrf)])
async def remote_held(action: Literal["send-anyway", "cancel"], body: HeldRequest):
    if not await loop.resolve_held(action, body.session_id):
        raise HTTPException(status_code=409, detail="Nothing is waiting to send for that chat.")
    return {**status.compute(shared()), **loop.overview()}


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
