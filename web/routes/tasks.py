"""Background task queue endpoints and notification stream."""

import asyncio as _asyncio
import json
import logging

from fastapi import APIRouter, HTTPException, Request, Depends
from security import verify_csrf
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Literal

from task_queue import enqueue, get_task, list_tasks, cancel_task, get_usage_summary, settle_decided_runs
import scheduler as sched
import shared

router = APIRouter()
_log = logging.getLogger(__name__)


async def _waiting_approvals() -> dict[str, int]:
    try:
        import task_approvals

        return await task_approvals.waiting_counts()
    except Exception:
        _log.warning("could not count the waiting approvals", exc_info=True)
        return {}


async def _settle_decided_runs() -> None:
    try:
        await settle_decided_runs()
    except Exception:
        _log.warning("could not update the runs whose approvals were decided", exc_info=True)


async def _discard_approvals(task_ids: list[str]) -> None:
    try:
        import task_approvals
        import task_drafts

        for task_id in task_ids:
            await task_approvals.discard_for_task(task_id)
            await task_drafts.discard_for_task(task_id)
    except Exception:
        _log.warning("could not discard saved approvals", exc_info=True)


class ConfirmScope(BaseModel):
    scope: Literal["always", "tab", "once"] | None = None
    countdown: bool = False  # the card pressed Allow itself


@router.get("/api/notifications/stream")
async def notification_stream():
    q = shared.subscribe_notifications()

    async def _gen():
        try:
            yield 'data: {"type": "connected"}\n\n'
            while True:
                try:
                    msg = await _asyncio.wait_for(q.get(), timeout=30)
                    yield f"data: {json.dumps(msg)}\n\n"
                except _asyncio.TimeoutError:
                    yield 'data: {"type": "ping"}\n\n'
        finally:
            shared.unsubscribe_notifications(q)

    return StreamingResponse(_gen(), media_type="text/event-stream")


@router.post("/api/tasks", dependencies=[Depends(verify_csrf)])
async def create_task_endpoint(request: Request):
    body = await request.json()
    prompt = body.get("prompt", "").strip()
    if not prompt:
        raise HTTPException(400, "prompt required")
    task_id = await enqueue(prompt)
    return {"task_id": task_id, "status": "pending"}


@router.get("/api/tasks/summary")
async def tasks_summary():
    tasks = await list_tasks(limit=20)
    running = [t for t in tasks if t["status"] == "running"]
    recent_done = [t for t in tasks if t["status"] in ("done", "failed", "needs_you")][:5]
    return {
        "running_count": len(running),
        "recent": [
            {
                "task_id": t["task_id"],
                "status": t["status"],
                "completed_at": t.get("completed_at"),
                "result_preview": (t.get("result") or "")[:60],
            }
            for t in recent_done
        ],
    }


@router.get("/api/tasks")
async def get_tasks_endpoint():
    await _settle_decided_runs()  # also covers approvals that expired since the last read
    tasks = await list_tasks()
    counts = await _waiting_approvals()
    # A task still waiting on the user stays listed however many newer ones there are.
    for task_id in counts.keys() - {t["task_id"] for t in tasks}:
        older = await get_task(task_id)
        if older:
            tasks.append(older)
    for task in tasks:
        task["pending_approvals"] = counts.get(task["task_id"], 0)
    return tasks


@router.delete("/api/tasks/completed", dependencies=[Depends(verify_csrf)])
async def clear_completed_tasks():
    """Clear completed (done/failed) tasks, keeping those with an approval still waiting.

    A scheduled run is only hidden, so its result stays openable from its job.
    """
    import aiosqlite
    from task_queue import DB_PATH

    # Not _waiting_approvals: an unreadable count must stop the delete, not read as "none waiting".
    try:
        import task_approvals

        waiting = await task_approvals.waiting_counts(include_running=True)
    except Exception:
        _log.warning("could not count the waiting approvals", exc_info=True)
        raise HTTPException(503, "Gator could not check for waiting approvals. Nothing was cleared.")
    async with aiosqlite.connect(DB_PATH) as db:
        query = "SELECT task_id FROM tasks WHERE status IN ('done', 'failed') AND cleared IS NOT 1"
        async with db.execute(query) as rows:
            ids = [r[0] for r in await rows.fetchall() if r[0] not in waiting]
        scheduled = await sched.scheduled_task_ids()
        kept = [i for i in ids if i in scheduled]
        removed = [i for i in ids if i not in scheduled]
        await db.executemany("UPDATE tasks SET cleared = 1 WHERE task_id = ?", [(i,) for i in kept])
        await db.executemany("DELETE FROM tasks WHERE task_id = ?", [(i,) for i in removed])
        await db.commit()
    await _discard_approvals(removed)
    await sched.delete_run_nodes(removed)
    return {"deleted": len(ids)}


@router.get("/api/tasks/{task_id}")
async def get_task_status(task_id: str):
    task = await get_task(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    # Re-seed conversation_store if empty — covers server restarts and tab closes.
    # This ensures "view this chat" follow-ups always have server-side history.
    ctx = task.get("context_id")
    result = task.get("result") or ""
    prompt = task.get("prompt") or ""
    if ctx and result and not shared.conversation_store.has(ctx):
        await shared.conversation_store.append_outside(
            ctx,
            [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": result},
            ],
        )
    # Attach any HITL drafts this task's tool calls created (issue #54) so
    # the frontend can render the actual approval card — or an explicit
    # sent/expired/in-progress state — instead of only plain result text.
    try:
        import task_drafts

        task["drafts"] = await task_drafts.list_for_task(task_id)
    except Exception:
        task["drafts"] = []
    try:
        import task_approvals

        task["approvals"] = await task_approvals.list_for_task(task_id)
    except Exception:
        _log.warning("could not list the saved approvals of task %s", task_id, exc_info=True)
        task["approvals"] = []
    return task


@router.post("/api/approvals/{approval_id}/approve", dependencies=[Depends(verify_csrf)])
async def approve_saved_action(approval_id: str):
    """Run an action a background run saved for approval. The user's click is the approval."""
    import task_approvals

    import page_approvals
    import save_check
    import shared_changes

    row = await task_approvals.claim(approval_id)
    if row is None:
        raise HTTPException(409, "This request is no longer open. It was already handled, or it expired.")
    async with shared_changes.one_at_a_time(row):
        # read again: an edit written while this one waited may have moved its version
        row["details"] = (await task_approvals.get(approval_id))["details"]
        try:
            problem = await _asyncio.to_thread(task_approvals.source_problem, row)
        except task_approvals.SourceUnreadable:
            await task_approvals.release(approval_id)
            thing = "page" if row["tool"] in page_approvals.PAGE_TOOLS | {"update_onenote_page"} else "file"
            raise HTTPException(503, f"Gator could not check the {thing} just now, so nothing was done. Try again.")
        try:
            from app import execute_tool

            if problem:
                result = {"error": problem}
            elif row["tool"] == "file_upload":  # the tool would ask again for the local file the card showed
                result = await _asyncio.to_thread(shared_changes.upload, row)
            else:
                since = save_check.started()
                result = await execute_tool(row["tool"], row["inputs"], task_id=row["task_id"])
                if row["tool"] in shared_changes.TEXT_TOOLS:  # saved here is not yet what others see
                    result = await save_check.confirm_upload(result, row["inputs"], since)
                    upload = result.get("upload") or {}
                    if upload.get("confirmed") is False:
                        result = {"error": upload["reason"], "ambiguous": True}
        except Exception as exc:
            # The call may have reached Microsoft 365 before it broke.
            _log.exception("saved action %s did not return", approval_id)
            result = {"error": str(exc), "ambiguous": True}
        outcome = task_approvals.outcome_of(result)
        try:
            await task_approvals.finish(approval_id, outcome["outcome"], outcome)
        except Exception:
            _log.exception("could not save the outcome of approval %s", approval_id)
        # a partly written edit failed, and still moved the file on
        if outcome["outcome"] == task_approvals.APPROVED or shared_changes.wrote_something(result):
            try:
                await shared_changes.follow_own_write(row)
            except Exception:
                _log.warning("could not move the other saved edits on from approval %s", approval_id,
                             exc_info=True)
    await _settle_decided_runs()
    return {"approval_id": approval_id, "status": outcome["outcome"], "result": outcome}


@router.post("/api/approvals/{approval_id}/skip", dependencies=[Depends(verify_csrf)])
async def skip_saved_action(approval_id: str):
    import task_approvals

    if not await task_approvals.skip(approval_id):
        raise HTTPException(409, "This request is no longer open. It was already handled, or it expired.")
    await _settle_decided_runs()
    return {"approval_id": approval_id, "status": task_approvals.SKIPPED}


@router.post("/api/tasks/{task_id}/cancel")
async def cancel_task_endpoint(task_id: str):
    return {"cancelled": await cancel_task(task_id)}


@router.delete("/api/tasks/{task_id}", dependencies=[Depends(verify_csrf)])
async def delete_task(task_id: str):
    """Delete a single task by ID."""
    import aiosqlite
    from task_queue import DB_PATH

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
        await db.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "task not found")
    await _discard_approvals([task_id])
    await sched.delete_run_nodes([task_id])
    return {"deleted": True}


@router.get("/api/usage")
async def usage_summary():
    """Token usage summary: today + all time."""
    return await get_usage_summary()


@router.get("/api/browser/status")
async def browser_status():
    """Check if browser is active and/or paused."""
    import browser_agent as _ba

    return {
        "active": _ba.is_browser_active(),
        "paused": _ba.is_browser_paused(),
        "bot_block": _ba._bot_block_reason or "",
    }


@router.get("/api/browser/playwright-status")
async def browser_playwright_status():
    """Report whether Playwright's Chromium binary is installed on disk."""
    import browser_agent as _ba

    return {"installed": _ba.playwright_chromium_installed()}


@router.get("/api/browser/default-engine")
def browser_default_engine():
    """Preselect the browser this computer already uses as its default.

    Returns {"engine": "chrome"|"edge"|"pw", "installed": {"chrome": bool, "edge": bool}}.
    """
    import browser_agent as _ba

    return _ba.default_browser_engine()


@router.get("/api/browser/stream")
async def browser_stream():
    """SSE stream of browser step updates (screenshots + status)."""
    from browser_agent import is_browser_active, is_browser_paused, get_step_updates

    async def _gen():
        yield 'data: {"type": "connected"}\n\n'
        cursor = 0
        while True:
            try:
                updates, cursor = get_step_updates(cursor)
                for update in updates:
                    yield f"data: {json.dumps({'type': 'step', **update})}\n\n"

                active = is_browser_active()
                paused = is_browser_paused()
                yield f"data: {json.dumps({'type': 'status', 'active': active, 'paused': paused})}\n\n"

                if not active and not updates:
                    yield 'data: {"type": "done"}\n\n'
                    break

                await _asyncio.sleep(1.5)
            except Exception:
                break

    return StreamingResponse(_gen(), media_type="text/event-stream")


@router.post("/api/browser/pause")
async def browser_pause():
    """Pause the browser agent — user takes over."""
    from browser_agent import pause_browser, is_browser_active

    if not is_browser_active():
        raise HTTPException(400, "No browser task running")
    pause_browser()
    return {"paused": True}


@router.post("/api/browser/resume")
async def browser_resume():
    """Resume the browser agent — user hands back."""
    from browser_agent import resume_browser, is_browser_active

    if not is_browser_active():
        raise HTTPException(400, "No browser task running")
    resume_browser()
    return {"paused": False}


@router.post("/api/browser/cancel")
async def browser_cancel():
    """Cancel the running browser task."""
    from browser_agent import cancel_browser_task, is_browser_active

    cancel_browser_task()
    return {"cancelled": True}


@router.post("/api/browser/confirm/{confirm_id}", dependencies=[Depends(verify_csrf)])
async def browser_confirm_allow(confirm_id: str, body: ConfirmScope | None = None):
    """Allow a pending browser confirm gate. The scope says how long: "always", "tab" or "once"."""
    from browser_agent import resolve_browser_confirm

    if not resolve_browser_confirm(confirm_id, allowed=True, scope=body.scope if body else None,
                                   countdown=bool(body and body.countdown)):
        return {"ok": False, "expired": True}
    return {"ok": True}


@router.post("/api/browser/confirm/{confirm_id}/cancel", dependencies=[Depends(verify_csrf)])
async def browser_confirm_cancel(confirm_id: str):
    """Cancel a pending browser confirm gate."""
    from browser_agent import resolve_browser_confirm

    if not resolve_browser_confirm(confirm_id, allowed=False):
        return {"ok": False, "expired": True}
    return {"ok": True}


@router.post("/api/failover/confirm/{consent_id}", dependencies=[Depends(verify_csrf)])
async def failover_confirm_allow(consent_id: str, body: ConfirmScope | None = None):
    """Allow a pending failover consent gate — user clicked 'Switch to fallback'."""
    from agent_loop import resolve_failover_consent
    if not resolve_failover_consent(consent_id, allowed=True, scope=body.scope if body else None,
                                    countdown=bool(body and body.countdown)):
        return {"ok": False, "expired": True}
    return {"ok": True}


@router.post("/api/failover/confirm/{consent_id}/cancel", dependencies=[Depends(verify_csrf)])
async def failover_confirm_cancel(consent_id: str):
    """Cancel a pending failover consent gate — user declined the fallback."""
    from agent_loop import resolve_failover_consent
    resolve_failover_consent(consent_id, allowed=False)
    return {"ok": True}


@router.get("/api/shell/background-processes")
async def list_background_processes():
    """List all background processes started by run_shell(background=True)."""
    from skills.shell_runner.tools import _BG_REGISTRY
    import time
    procs = []
    for pid, e in _BG_REGISTRY.items():
        popen = e.get("popen")
        if popen is None or e.get("stopped"):
            continue
        running = popen.poll() is None
        procs.append({
            "pid": pid,
            "command": e.get("command", "")[:120],
            "running": running,
            "started_at": e.get("started_at", 0),
            "elapsed_s": round(time.time() - e.get("started_at", time.time())),
            "log_file": e.get("log_file", ""),
            "shell_used": e.get("shell_used", ""),
        })
    return {"processes": procs, "count": len(procs)}


@router.post("/api/shell/background-processes/{pid}/stop")
async def stop_background_process(pid: int):
    """Stop a specific background process by PID."""
    from skills.shell_runner.tools import _tool_stop_shell_process
    import asyncio
    result = await asyncio.to_thread(_tool_stop_shell_process, pid)
    return result
