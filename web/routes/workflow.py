"""Workflow builder route — node graph → scheduled job."""

from __future__ import annotations

import asyncio
import logging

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

_log = logging.getLogger(__name__)

router = APIRouter()

BUILDER_HTML = Path(__file__).parent.parent / "static" / "workflow-builder.html"


class WorkflowSaveRequest(BaseModel):
    graph: dict  # serialized {nodes, edges}
    job_id: str | None = None  # present → update the existing job instead of creating


def _flow_enabled() -> bool:
    from workflow_compiler import flow_enabled

    return flow_enabled()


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
    from workflow_compiler import is_foreign, needs_executor, workflow_graph_from_job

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
    # View-only: made by a newer build, or branching while the Flow nodes are switched off.
    readonly = is_foreign(graph) or (needs_executor(graph) and not _flow_enabled())
    return {"job_id": job_id, "name": job["name"], "graph": graph,
            "synthesized": synthesized, "readonly": readonly}


@router.get("/api/workflow/run/{task_id}")
async def get_workflow_run(task_id: str):
    """Per-node progress of one graph run: which steps ran, were skipped or failed."""
    import scheduler as sched
    import task_queue

    task = await task_queue.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Run not found")
    nodes = await sched.list_run_nodes(task_id)
    return {"task_id": task_id, "status": task["status"], "nodes": nodes}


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
        # The engine starts disabled after every restart (list_facts returns []
        # while off); this job has memory on, so turn it on like scheduler.py does.
        engine.toggle(True)
        facts = await engine.list_facts(job_id, query=q)
    except Exception:
        # Memory unavailable (graphiti-core not installed, DB locked, gateway
        # down) — the facts panel is a convenience view; never 500 the
        # builder over it. The detail goes to the log, the page gets a fixed message.
        _log.exception("Workflow memory facts failed for job %s", job_id)
        return {"job_id": job_id, "enabled": True, "facts": [], "error": "Memory service unavailable"}
    return {"job_id": job_id, "enabled": True, "facts": facts}


# Builder Add-step picker catalog (v4). Design-approved subset: every
# built-in skill a user would sensibly schedule, minus internal chat
# plumbing and minus the m365-* provider aliases (each duplicates a plain
# id). If a new skill id appears in _BUILTIN_SKILL_IDS, adding it here is
# a deliberate choice — not an accidental picker row.
_PALETTE_INTERNAL = frozenset({
    "context", "skill_manager", "tabs", "pin", "webpin", "fetch_image",
    "gator-demo-recorder", "code_agent", "file_ops", "code_runner",
    "shell_runner", "opencode_agent",
})

# Design-approved display names (workflow-builder-next.html CAT table);
# descriptions come live from SKILL.md frontmatter via shared.SKILL_DESCRIPTIONS.
_PALETTE_LABELS = {
    "browser": "Browser", "calendar": "Calendar", "confluence": "Confluence",
    "contacts": "Contacts", "docx": "Word", "email": "Email", "excel": "Excel",
    "github": "GitHub", "jira": "Jira", "onedrive": "OneDrive",
    "onenote": "OneNote", "people": "People", "ppt": "PowerPoint",
    "sharepoint": "SharePoint", "slack": "Slack", "teams": "Teams",
}


def _palette_excluded(skill_id: str) -> bool:
    return skill_id in _PALETTE_INTERNAL or skill_id.startswith("m365-")


@router.get("/api/workflow/palette")
async def get_workflow_palette():
    """Skill steps the workflow builder offers. GET → no CSRF dependency."""
    import shared

    items = []
    for skill_id in sorted(shared._BUILTIN_SKILL_IDS):
        if _palette_excluded(skill_id):
            continue
        items.append({
            "id": skill_id,
            "label": _PALETTE_LABELS.get(skill_id, skill_id.replace("_", " ").title()),
            "description": shared.SKILL_DESCRIPTIONS.get(skill_id, ""),
        })
    items.sort(key=lambda s: s["label"].lower())
    return {"skills": items, "flow_enabled": _flow_enabled()}


@router.post("/api/workflow/save", dependencies=[Depends(verify_csrf)])
async def save_workflow(body: WorkflowSaveRequest):
    """Compile a node graph and create or update a scheduled job."""
    from workflow_compiler import compile_workflow, stamp_graph, validate_graph

    flow = _flow_enabled()
    issues = await asyncio.to_thread(validate_graph, body.graph, flow_enabled=flow)
    if issues:
        first = issues[0]
        message = (
            "Invalid workflow graph — missing trigger or skills."
            if first["code"] in ("malformed", "no_trigger")
            else first["message"]
        )
        return {"ok": False, "error": message, "error_code": first["code"], "issues": issues}
    kwargs = await asyncio.to_thread(compile_workflow, body.graph, flow_enabled=flow)
    if kwargs is None:
        return {"ok": False, "error": "Invalid workflow graph — missing trigger or skills."}
    graph = stamp_graph(body.graph)

    import scheduler as sched

    try:
        if body.job_id:
            job = await sched.update_job(body.job_id, graph=graph, **kwargs)
            if job is None:
                return {"ok": False, "error": "Job not found.", "not_found": True}
            return {"ok": True, "updated": True, **job}
        job = await sched.add_job(graph=graph, **kwargs)
        return {"ok": True, **job}
    except sched.NewerFormatError as e:
        return {"ok": False, "error": str(e), "error_code": "newer_format"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
