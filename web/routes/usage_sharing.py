"""Usage sharing: delivery status, first-run notice acknowledgement and the Settings opt-out."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

import shared
import usage_report
from security import verify_csrf

router = APIRouter()


class EnabledBody(BaseModel):
    enabled: bool


@router.get("/api/usage-sharing")
async def get_usage_sharing():
    return usage_report.delivery_status(shared.cfg)


@router.post("/api/usage-sharing/acknowledge", dependencies=[Depends(verify_csrf)])
async def acknowledge_usage_notice():
    usage_report.acknowledge_notice()
    return usage_report.delivery_status(shared.cfg)


@router.put("/api/usage-sharing/enabled", dependencies=[Depends(verify_csrf)])
async def set_usage_sharing_enabled(body: EnabledBody):
    usage_report.set_enabled(body.enabled)
    return usage_report.delivery_status(shared.cfg)
