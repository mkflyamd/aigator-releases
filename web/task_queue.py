"""Background task queue — SQLite-backed, asyncio worker.

Schema (tasks.db):
  task_id       TEXT PRIMARY KEY
  prompt        TEXT NOT NULL
  status        TEXT NOT NULL  -- pending | running | done | failed | cancelled
  created_at    TEXT NOT NULL  -- ISO8601
  completed_at  TEXT
  result        TEXT
  input_tokens  INTEGER DEFAULT 0
  output_tokens INTEGER DEFAULT 0
"""

import asyncio, json, logging, uuid
from datetime import datetime, timedelta, timezone
import aiosqlite

from config import TASKS_DB as DB_PATH

_log = logging.getLogger(__name__)

_worker_task = None
_notify_callback = None
# task_id -> the asyncio.Task actually running _run_task for it. Tracked so
# cancel_task() can interrupt an ALREADY-RUNNING task, not just one that
# hasn't started yet (see cancel_task's docstring for why the previous
# pending-only cancel existed with no equivalent for "running").
_RUNNING_TASKS: dict[str, "asyncio.Task"] = {}


def set_notify_callback(cb):
    global _notify_callback
    _notify_callback = cb


async def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id       TEXT PRIMARY KEY,
                prompt        TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'pending',
                created_at    TEXT NOT NULL,
                completed_at  TEXT,
                result        TEXT,
                input_tokens  INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0
            )
        """)
        # Usage log — tracks ALL token usage (interactive chat + background tasks)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS usage_log (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                source        TEXT NOT NULL DEFAULT 'chat',
                prompt_preview TEXT,
                input_tokens  INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                created_at    TEXT NOT NULL
            )
        """)
        # Migration: add columns if missing (existing DBs)
        for col_sql in [
            "ALTER TABLE tasks ADD COLUMN skills TEXT DEFAULT '[]'",
            "ALTER TABLE tasks ADD COLUMN pane_data TEXT",
            "ALTER TABLE tasks ADD COLUMN context_id TEXT",
            # Per-task model override (per-job model for scheduled runs).
            # NULL/empty → the worker uses the globally active model, exactly
            # as before, so every existing caller and recovered row is unchanged.
            "ALTER TABLE tasks ADD COLUMN model TEXT",
            # Set for a branching workflow: the worker runs that job's saved graph
            # instead of `prompt`. Stored (not in memory) so a restart cannot turn
            # a pending graph run into its flat fallback prompt.
            "ALTER TABLE tasks ADD COLUMN graph_job_id TEXT",
        ]:
            try:
                await db.execute(col_sql)
            except Exception:
                pass
        # Recover tasks that were running when the process was killed
        await db.execute("UPDATE tasks SET status='pending' WHERE status='running'")
        await db.commit()
    # Turn telemetry table (created here so it's initialized at the same time
    # as the other tables, but in its own connection to keep the module self-
    # contained — see turn_telemetry.init_table).
    try:
        import turn_telemetry
        await turn_telemetry.init_table()
    except Exception:
        pass
    # Durable task-bound draft mirror (issue #54) — same self-contained
    # own-connection pattern as turn_telemetry above.
    try:
        import task_drafts
        await task_drafts.init_table()
    except Exception:
        pass


async def enqueue(
    prompt: str,
    skills: list[str] | None = None,
    context_id: str | None = None,
    model: str | None = None,
    graph_job_id: str | None = None,
) -> str:
    task_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO tasks (task_id, prompt, status, created_at, skills, context_id, model, graph_job_id) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?)",
            (task_id, prompt, now, json.dumps(skills or []), context_id, model or None, graph_job_id or None),
        )
        await db.commit()
    return task_id


async def get_task(task_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def log_usage(
    source: str, prompt_preview: str, input_tokens: int, output_tokens: int
):
    """Log token usage for any response (chat or background)."""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO usage_log (source, prompt_preview, input_tokens, output_tokens, created_at) VALUES (?, ?, ?, ?, ?)",
            (source, (prompt_preview or "")[:100], input_tokens, output_tokens, now),
        )
        await db.commit()


async def get_usage_summary() -> dict:
    """Return token usage summary: today, this week, all time."""
    async with aiosqlite.connect(DB_PATH) as db:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d")
        # Today
        async with db.execute(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*) FROM usage_log WHERE created_at >= ?",
            (today,),
        ) as cur:
            row = await cur.fetchone()
            today_in, today_out, today_count = row
        # Last 7 days
        async with db.execute(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*) FROM usage_log WHERE created_at >= ?",
            (week_ago,),
        ) as cur:
            row = await cur.fetchone()
            week_in, week_out, week_count = row
        # All time
        async with db.execute(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), COUNT(*) FROM usage_log"
        ) as cur:
            row = await cur.fetchone()
            all_in, all_out, all_count = row
        return {
            "today": {
                "input_tokens": today_in,
                "output_tokens": today_out,
                "requests": today_count,
                "total_tokens": today_in + today_out,
            },
            "last_7_days": {
                "input_tokens": week_in,
                "output_tokens": week_out,
                "requests": week_count,
                "total_tokens": week_in + week_out,
            },
            "all_time": {
                "input_tokens": all_in,
                "output_tokens": all_out,
                "requests": all_count,
                "total_tokens": all_in + all_out,
            },
        }


async def list_tasks(limit: int = 50) -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def cancel_task(task_id: str) -> bool:
    """Cancel a task, whether it's still queued or already running.

    Previously this only handled the queued case (an UPDATE gated on
    status='pending') — the instant a task flipped to 'running', Cancel
    silently did nothing at all, forever, with no error shown, until the
    task finished or crashed on its own. This mirrors the mechanism
    interactive chat already uses for the same problem (chat_task_store.
    cancel(): actually cancel the underlying asyncio.Task, which raises
    CancelledError at its current await point, instead of only flagging it
    and hoping the code checks a flag between steps.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE tasks SET status='cancelled' WHERE task_id=? AND status='pending'",
            (task_id,),
        )
        await db.commit()
        if cur.rowcount > 0:
            return True
    running = _RUNNING_TASKS.get(task_id)
    if running is not None and not running.done():
        running.cancel()
        return True
    return False


async def _run_task(
    task_id: str,
    prompt: str,
    run_fn,
    skills: list[str] | None = None,
    context_id: str | None = None,
    model: str | None = None,
):
    result_parts, in_tok, out_tok, status = [], 0, 0, "done"
    _final_start = 0
    _pane_data = None  # capture last pane signal for "View in chat" replay
    try:
        # Deliberately the FIRST thing inside this try (not before it): a
        # cancel() landing in this narrow window, before the try/except
        # below existed, would raise CancelledError here uncaught (it's a
        # BaseException — no `except Exception` catches it) and unwind
        # straight out of _run_task AND worker()'s own `await running`,
        # killing the whole background-task worker loop, not just this one
        # task. Covering the whole function body closes that race.
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE tasks SET status='running' WHERE task_id=?", (task_id,)
            )
            await db.commit()

        async for chunk in run_fn(prompt, skills=skills, model=model):
            if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
                try:
                    msg = json.loads(chunk[6:])
                    # A completed tool round means everything streamed so far was
                    # narration/tool-data, not the answer — discard it so the
                    # stored result is only the final post-tool text. (Fixes raw
                    # "[Data from read_calendar]: {...}" leaking into briefings.)
                    if msg.get("phase") == "tool_round":
                        result_parts = []
                    if msg.get("exhausted"):
                        result_parts = [
                            f"Stopped at the {msg.get('iterations')}-step limit before finishing, "
                            "so there is no final report. Run the task again to continue."
                        ]
                    if msg.get("phase") == "final":
                        _final_start = len(result_parts)
                    if "token" in msg:
                        result_parts.append(msg["token"])
                    if "text" in msg:
                        result_parts.append(msg["text"])
                    if "usage" in msg:
                        in_tok = msg["usage"].get("input_tokens", 0)
                        out_tok = msg["usage"].get("output_tokens", 0)
                    # Forward pane signals (compose panes) to frontend via notification queue
                    if "pane" in msg:
                        _pane_data = {
                            "pane": msg["pane"],
                            "paneData": msg.get("paneData", {}),
                        }
                        try:
                            import shared

                            shared.notify_all({"type": "pane_signal", **_pane_data})
                        except Exception:
                            pass
                    # Durably record any HITL draft this task's tool calls created
                    # (issue #54) — a scheduled job goes through the exact same
                    # tool dispatch / skills._drafts.create_draft() path as
                    # interactive chat, so the draft already exists live in
                    # _pending_drafts by the time this SSE chunk arrives; this
                    # just mirrors it durably, keyed by this task_id, so
                    # GET /api/tasks/{task_id} can render it (and, if the process
                    # restarts before anyone approves it, routes/drafts.py can
                    # rehydrate it back into _pending_drafts from here). Unlike
                    # "pane" above, nothing else in this app currently surfaces a
                    # background task's draft to any tab at all — see issue #54.
                    if "draft" in msg:
                        _draft_data = msg.get("draftData", {})
                        _draft_id = _draft_data.get("draft_id")
                        if _draft_id:
                            try:
                                from skills._drafts import get_draft as _get_pending_draft
                                import task_drafts

                                _live = _get_pending_draft(_draft_id)
                                if _live is None:
                                    # Shouldn't happen (create_draft() just ran
                                    # synchronously inside this same tool call,
                                    # moments before this SSE chunk was emitted)
                                    # — logged rather than silently swallowed
                                    # (issue #54 review) since params={} means
                                    # this draft durably records with an empty
                                    # mutation payload and can never actually
                                    # be delivered on rehydration.
                                    _log.warning(
                                        "task %s: draft %s missing from "
                                        "_pending_drafts at capture time — "
                                        "durable params will be empty",
                                        task_id, _draft_id,
                                    )
                                _params = _live.get("params", {}) if _live else {}
                                await task_drafts.record_draft(
                                    task_id, _draft_id, msg["draft"], _draft_data, _params
                                )
                            except Exception:
                                _log.warning(
                                    "task %s: failed to durably record draft %s",
                                    task_id, _draft_id, exc_info=True,
                                )
                except Exception:
                    pass
    except asyncio.CancelledError:
        # Deliberately caught, not re-raised: asyncio.CancelledError is a
        # BaseException, so the `except Exception` branch below never sees
        # it — without this, cancel_task()'s running.cancel() would unwind
        # straight past all the completion-recording code beneath this
        # try/except (status/completed_at write, usage log, notification),
        # leaving the DB row stuck showing 'running' forever even though
        # the task had, in fact, stopped. Swallowing it here and falling
        # through to that same completion code (with status='cancelled')
        # is what actually makes a user's Cancel click visible anywhere.
        status = "cancelled"
        result_parts = []
    except Exception as exc:
        status = "failed"
        result_parts = [f"Error: {exc}"]

    # result_parts holds only the final post-tool answer: every completed tool
    # round resets it (phase:tool_round above), so intermediate narration / raw
    # "[Data from ...]" blocks never survive into the stored result.
    result_text = "".join(result_parts)
    if status == "cancelled":
        result_text = "Cancelled by user."

    # Seed conversation_store so "view this chat" follow-ups have server-side history.
    if context_id and result_text:
        try:
            import shared as _shared

            await _shared.conversation_store.append(
                context_id,
                [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": result_text},
                ],
            )
        except Exception:
            pass

    done_at = datetime.now(timezone.utc).isoformat()
    pane_json = json.dumps(_pane_data) if _pane_data else None
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE tasks SET status=?, completed_at=?, result=?, input_tokens=?, output_tokens=?, pane_data=? WHERE task_id=?",
            (status, done_at, result_text, in_tok, out_tok, pane_json, task_id),
        )
        await db.commit()

    # Log usage for background tasks
    try:
        await log_usage("background", (prompt or "")[:100], in_tok, out_tok)
    except Exception:
        pass

    if _notify_callback:
        try:
            # Show the END of the result (the actual answer), not the beginning (the plan)
            _summary = (
                result_text.strip()[-200:] if len(result_text) > 200 else result_text
            )
            await _notify_callback(task_id, _summary, status, in_tok, out_tok)
        except Exception:
            pass


def _graph_task_run_fn(graph_run_fn, task_id: str, graph_job_id: str):
    """Adapt graph_run_fn(job_id, task_id, ...) to the run_fn(prompt, ...) shape _run_task expects."""
    if graph_run_fn is None:

        async def unavailable(prompt, skills=None, model=None):
            raise RuntimeError("Branching workflows cannot run here.")
            yield  # pragma: no cover - makes this an async generator

        return unavailable

    def run(prompt, skills=None, model=None):
        return graph_run_fn(graph_job_id, task_id, model=model)

    return run


async def worker(run_fn, graph_run_fn=None):
    while True:
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT task_id, prompt, skills, context_id, model, graph_job_id FROM tasks WHERE status='pending' ORDER BY created_at LIMIT 1"
                ) as cur:
                    row = await cur.fetchone()
            if row:
                skills = json.loads(row["skills"] or "[]") if row["skills"] else []
                task_id = row["task_id"]
                task_run_fn = (
                    _graph_task_run_fn(graph_run_fn, task_id, row["graph_job_id"])
                    if row["graph_job_id"]
                    else run_fn
                )
                # Wrapped in its own asyncio.Task (not a plain await) so
                # cancel_task() can cancel THIS specific task without
                # touching the worker loop's own long-lived task — cancelling
                # the wrong one would kill background-task processing
                # entirely, not just the one job the user wanted to stop.
                running = asyncio.create_task(
                    _run_task(
                        task_id,
                        row["prompt"],
                        task_run_fn,
                        skills=skills,
                        context_id=row["context_id"],
                        model=row["model"] or None,
                    )
                )
                _RUNNING_TASKS[task_id] = running
                try:
                    # Not `await running`: that forwards the worker's own cancel
                    # into _run_task, which swallows it, and the loop never ends.
                    try:
                        await asyncio.wait({running})
                    except asyncio.CancelledError:
                        running.cancel()
                        await asyncio.wait({running})
                        raise
                    if not running.cancelled():
                        running.result()
                finally:
                    _RUNNING_TASKS.pop(task_id, None)
            else:
                await asyncio.sleep(2)
        except Exception:
            await asyncio.sleep(5)


async def start_worker(run_fn, graph_run_fn=None):
    global _worker_task
    if _worker_task and not _worker_task.done():
        return  # already running — guard against duplicate lifespan calls
    await init_db()
    _worker_task = asyncio.create_task(worker(run_fn, graph_run_fn))


async def stop_worker():
    global _worker_task
    if _worker_task:
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
        _worker_task = None
