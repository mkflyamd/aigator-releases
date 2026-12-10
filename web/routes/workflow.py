"""Workflow builder route — React Flow graph → scheduled job."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from pathlib import Path

from security import verify_csrf, get_csrf_token

router = APIRouter()

BUILDER_HTML = Path(__file__).parent.parent / "static" / "workflow-builder.html"


class WorkflowSaveRequest(BaseModel):
    graph: dict  # React Flow serialized {nodes, edges}


@router.get("/workflow-builder")
async def workflow_builder(request: Request):
    """Serve the React Flow workflow builder page with embedded CSRF token."""
    html = BUILDER_HTML.read_text(encoding="utf-8")
    csrf = get_csrf_token(request.headers.get("host", ""))
    injected = html.replace(
        '<div class="wf-toolbar">',
        f'<script>window.__CSRF_TOKEN__ = "{csrf}";</script>\n<div class="wf-toolbar">',
    )
    return HTMLResponse(content=injected)


@router.post("/api/workflow/save", dependencies=[Depends(verify_csrf)])
async def save_workflow(body: WorkflowSaveRequest):
    """Compile a React Flow graph and create a scheduled job."""
    from workflow_compiler import compile_workflow

    kwargs = compile_workflow(body.graph)
    if kwargs is None:
        return {"ok": False, "error": "Invalid workflow graph — missing trigger or skills."}

    import scheduler as sched

    try:
        job = await sched.add_job(**kwargs)
        return {"ok": True, **job}
    except Exception as e:
        return {"ok": False, "error": str(e)}
