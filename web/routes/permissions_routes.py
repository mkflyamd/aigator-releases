"""Settings routes for the permissions the user saved with "Always allow".

Every route that changes a rule is guarded by verify_csrf, so the in-process agent loop
and widgets cannot grant a permission on the user's behalf.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import permissions
from permissions import auto_approve, registry
from security import verify_csrf

router = APIRouter()


class PermissionModeRequest(BaseModel):
    category: str
    mode: Literal["ask", "always"]


def _category_json(category: registry.Category, rules: list[dict]) -> dict:
    whole = any(r["category"] == category.id and r["subject"] == "" for r in rules)
    return {
        "id": category.id, "label": category.label, "description": category.description, "risk": category.risk,
        "rememberable": category.rememberable, "subject_scoped": category.subject_scoped,
        "mode": None if category.subject_scoped or not category.rememberable else ("always" if whole else "ask"),
        "card": permissions.card_options(category.id),
    }


@router.get("/api/permissions", dependencies=[Depends(verify_csrf)])
def list_permissions():
    rules = permissions.list_rules()
    categories = registry.known()
    shown = {c.id for c in categories}
    for rule in rules:  # a rule for a server that is no longer connected stays visible so it can be removed
        if rule["category"] not in shown:
            extra = registry.get(rule["category"])
            if extra is not None:
                categories.append(extra)
                shown.add(extra.id)
    labels = {c.id: c.label for c in categories}
    return {
        "persistent_allowed": permissions.persistent_allowed(),
        "categories": [_category_json(c, rules) for c in categories],
        "rules": [{"id": r["id"], "category": r["category"], "label": labels.get(r["category"], f'{r["category"]} (obsolete)'),
                   "subject": r["subject"], "created": r["created"]} for r in rules],
    }


@router.post("/api/permissions/mode", dependencies=[Depends(verify_csrf)])
def set_permission_mode(body: PermissionModeRequest):
    category = registry.get(body.category)
    if category is None or category.subject_scoped or not category.rememberable:
        raise HTTPException(status_code=404, detail="That permission has no setting.")
    if body.mode == "always" and not permissions.persistent_allowed():
        raise HTTPException(status_code=409, detail="Your administrator has turned off Always allow.")
    try:
        permissions.set_mode(body.category, body.mode)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True}


@router.delete("/api/permissions/rules/{rule_id}", dependencies=[Depends(verify_csrf)])
def remove_permission_rule(rule_id: str):
    if not permissions.remove_rule(rule_id):
        raise HTTPException(status_code=404, detail="That permission was not found.")
    return {"ok": True}


@router.delete("/api/permissions/rules", dependencies=[Depends(verify_csrf)])
def remove_all_permission_rules():
    permissions.remove_all_rules()
    return {"ok": True}


class AutoApproveSwitch(BaseModel):
    context_id: str = Field(min_length=1)
    on: bool


class AutoApproveEntry(BaseModel):
    id: str
    setting: Literal["ask", "allow"]


def _change_list(change):
    if not auto_approve.editable():
        raise HTTPException(status_code=409, detail="Your administrator has locked this list.")
    try:
        change()
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/auto-approve", dependencies=[Depends(verify_csrf)])
def auto_approve_state(context_id: str = ""):
    return {
        "available": auto_approve.available(),
        "on": auto_approve.is_on(context_id),
        "on_chats": auto_approve.chats_on(),
        "editable": auto_approve.editable(),
        "kinds": [{"id": k.id, "label": k.label, "description": k.description, "default": k.default,
                   "setting": auto_approve.setting(k.id), "locked": k.locked} for k in auto_approve.KINDS],
    }


@router.post("/api/auto-approve/session", dependencies=[Depends(verify_csrf)])
def switch_auto_approve(body: AutoApproveSwitch):
    if not body.on:
        auto_approve.turn_off(body.context_id)
    elif not auto_approve.available():
        raise HTTPException(status_code=409, detail="Your administrator has turned off auto-approve.")
    else:
        auto_approve.turn_on(body.context_id)
    return {"on": auto_approve.is_on(body.context_id)}


@router.post("/api/auto-approve/kinds", dependencies=[Depends(verify_csrf)])
def set_auto_approve_entry(body: AutoApproveEntry):
    if not auto_approve.is_editable_kind(body.id):
        raise HTTPException(status_code=404, detail="That entry cannot be changed.")
    return _change_list(lambda: auto_approve.set_setting(body.id, body.setting))


@router.delete("/api/auto-approve/kinds", dependencies=[Depends(verify_csrf)])
def reset_auto_approve_list():
    return _change_list(auto_approve.reset_settings)
