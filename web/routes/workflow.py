"""Workflow builder route — node graph → scheduled job."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from pathlib import Path

from security import (
    build_csp,
    csp_header_name,
    get_csrf_token,
    new_csp_nonce,
    require_shell_key,
    verify_csrf,
)

router = APIRouter()

BUILDER_HTML = Path(__file__).parent.parent / "static" / "workflow-builder.html"


class WorkflowSaveRequest(BaseModel):
    graph: dict  # serialized {nodes, edges}
    job_id: str | None = None  # present → update the existing job instead of creating


@router.get("/workflow-builder", dependencies=[Depends(require_shell_key)])
async def workflow_builder(request: Request):
    """Serve the workflow builder page.

    Gated like the main shell and served with the same CSP + nonce-scoped token
    injection, so the page's inline script runs only under the shell key and the
    CSRF token is never exposed to a page the shell did not open.
    """
    from routes.health import inject_page_data

    host = request.headers.get("host", "")
    nonce = new_csp_nonce()
    html = BUILDER_HTML.read_text(encoding="utf-8")
    return HTMLResponse(
        await inject_page_data(html, host, nonce),
        headers={csp_header_name(): build_csp(nonce, host)},
    )


@router.get("/api/workflow/graph/{job_id}")
async def get_workflow_graph(job_id: str):
    """Return the builder graph for one job.

    Jobs with a persisted graph (saved from the builder) return it as-is.
    Chat-created jobs and pre-graph jobs have no stored graph — one is
    synthesized from their text fields so every workflow is editable in the
    builder; 'synthesized' tells the page to label it, and the first save
    persists it for real.
    """
    import scheduler as sched
    from workflow_compiler import workflow_graph_from_job

    job = await sched.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    graph = job.get("graph")
    synthesized = False
    if not graph:
        graph = workflow_graph_from_job(job)
        synthesized = True
    if not graph:
        raise HTTPException(status_code=404, detail="Workflow graph not found")
    return {"job_id": job_id, "name": job["name"], "graph": graph,
            "synthesized": synthesized}


@router.get("/api/workflow/memory/{job_id}")
async def get_workflow_memory(job_id: str, q: str = ""):
    """Facts the temporal graph holds for one job, for the builder's memory panel.

    Read-only view so users can see what the 🧠 node will actually recall on
    the next run. Returns enabled=false when memory is off for the job (the
    node itself is the toggle), and an empty list when nothing is stored yet.
    """
    import scheduler as sched

    job = await sched.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if not job.get("memory_enabled"):
        return {"job_id": job_id, "enabled": False, "facts": []}

    try:
        from graphiti_memory import get_memory_engine

        engine = get_memory_engine()
        facts = await engine.list_facts(job_id, query=q)
    except Exception as e:
        # Memory unavailable (graphiti-core not installed, DB locked, gateway
        # down) — the facts panel is a convenience view; never 500 the
        # builder over it. The reason goes to the page as a plain string.
        return {"job_id": job_id, "enabled": True, "facts": [], "error": str(e)}
    return {"job_id": job_id, "enabled": True, "facts": facts}


@router.post("/api/workflow/save", dependencies=[Depends(verify_csrf)])
async def save_workflow(body: WorkflowSaveRequest):
    """Compile a node graph and create or update a scheduled job."""
    from workflow_compiler import compile_workflow

    kwargs = compile_workflow(body.graph)
    if kwargs is None:
        return {"ok": False, "error": "Invalid workflow graph — missing trigger or skills."}

    import scheduler as sched

    try:
        if body.job_id:
            job = await sched.update_job(body.job_id, graph=body.graph, **kwargs)
            if job is None:
                return {"ok": False, "error": "Job not found.", "not_found": True}
            return {"ok": True, "updated": True, **job}
        job = await sched.add_job(graph=body.graph, **kwargs)
        return {"ok": True, **job}
    except Exception as e:
        return {"ok": False, "error": str(e)}
