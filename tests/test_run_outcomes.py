"""#274 B: a background run ends Done, Failed, Needs you or Cancelled, with a short plain reason."""

import asyncio
import json
import pathlib
import sys
from types import SimpleNamespace

import aiosqlite
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import run_outcome
import scheduler
import task_approvals
import task_queue
from routes import tasks as task_routes
from agent_loop import _make_tool_runner, _single_agent_loop


def sse(obj):
    return f"data: {json.dumps(obj)}\n\n"


@pytest.fixture
async def queue(tmp_path, monkeypatch):
    async def delete_run_nodes(ids):
        return None

    monkeypatch.setattr(task_queue, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(task_approvals, "DB_PATH", tmp_path / "approvals.db")
    monkeypatch.setattr(scheduler, "DB_PATH", tmp_path / "sched.db")
    monkeypatch.setattr(scheduler, "delete_run_nodes", delete_run_nodes)
    async with aiosqlite.connect(scheduler.DB_PATH) as db:
        await db.execute(scheduler._DDL_JOB_HISTORY)
        await db.commit()
    await task_queue.init_db()
    await task_approvals.init_table()
    yield task_queue
    task_approvals.current_task_id.set(None)


async def run(queue, *chunks, before=None, raises=None):
    async def run_fn(prompt, skills=None, model=None):
        if before:
            await before()
        for chunk in chunks:
            yield sse(chunk)
        if raises:
            raise raises

    task_id = await queue.enqueue("do it")
    await queue._run_task(task_id, "do it", run_fn)
    return await queue.get_task(task_id)


def refusal(tool, code):
    async def before():
        run_outcome.note_tool_result(tool, {"error": code})

    return before


async def test_a_clean_run_is_done_with_no_reason(queue):
    task = await run(queue, {"token": "All finished."})
    assert (task["status"], task["reason"]) == ("done", None)


async def test_a_run_error_on_the_stream_fails_the_run(queue):
    task = await run(queue, {"text": "LLM error: boom", "run_error": "The AI model returned an error."})
    assert (task["status"], task["reason"]) == ("failed", "The AI model returned an error.")
    assert task["result"] == "LLM error: boom"


async def test_the_words_of_an_answer_never_decide_that_it_failed(queue):
    task = await run(queue, {"text": "LLM error: is a heading in the report."})
    assert task["status"] == "done"


async def test_a_stalled_run_fails(queue):
    task = await run(queue, {"stalled": True, "message": "stopped"})
    assert (task["status"], task["reason"]) == ("failed", run_outcome.STEP_FAILED)


async def test_the_step_limit_fails_the_run(queue):
    task = await run(queue, {"exhausted": True, "iterations": 25})
    assert (task["status"], task["reason"]) == ("failed", "It stopped at the 25-step limit.")


async def test_a_run_that_raises_fails_with_a_plain_reason(queue):
    task = await run(queue, raises=ValueError("kaboom"))
    assert (task["status"], task["reason"]) == ("failed", run_outcome.UNEXPECTED)
    assert task["result"] == "Error: kaboom"


@pytest.mark.parametrize(
    "answer, reason",
    [
        ("NEEDS YOUR INPUT: which market?\nmore", "which market?"),
        ("**Needs your input:** which market?", "which market?"),
        ("\n## NEEDS YOUR INPUT\nPick one.", run_outcome.HAS_QUESTION),
    ],
)
async def test_an_answer_that_asks_for_input_needs_you(queue, answer, reason):
    task = await run(queue, {"token": answer})
    assert (task["status"], task["reason"]) == ("needs_you", reason)


async def test_asking_for_input_further_down_is_still_done(queue):
    task = await run(queue, {"token": "Report.\nNEEDS YOUR INPUT: is what I write when stuck."})
    assert task["status"] == "done"


async def test_a_saved_approval_makes_the_run_need_you(queue):
    async def save():
        await task_approvals.record(task_approvals.current_task_id.get(), "file_transfer", {"source_item_id": "i"}, {})

    task = await run(queue, {"token": "Saved a copy for you."}, before=save)
    assert (task["status"], task["reason"]) == ("needs_you", run_outcome.APPROVAL_WAITING)


async def test_a_refused_action_makes_the_run_need_you(queue):
    task = await run(queue, {"token": "I could not send it."},
                     before=refusal("send_email", "irreversible_not_allowed_unattended"))
    assert (task["status"], task["reason"]) == ("needs_you", run_outcome.REFUSED_CHANGE)


async def test_a_refusal_the_run_got_past_does_not_count(queue):
    async def before():
        run_outcome.note_tool_result("update_event", {"error": "irreversible_not_allowed_unattended"})
        run_outcome.note_tool_result("update_event", {"ok": True})

    task = await run(queue, {"token": "Updated."}, before=before)
    assert task["status"] == "done"


async def test_the_banner_for_a_refused_action_needs_you_rather_than_fails(queue):
    task = await run(queue, {"stalled": True, "refusal_only": True, "message": "stopped"},
                     before=refusal("send_email", "irreversible_not_allowed_unattended"))
    assert task["status"] == "needs_you"


async def test_failed_beats_needs_you(queue):
    task = await run(queue, {"token": "NEEDS YOUR INPUT: which?"}, {"exhausted": True, "iterations": 3},
                     before=refusal("send_email", "irreversible_not_allowed_unattended"))
    assert task["status"] == "failed"


async def test_a_needs_you_raise_is_not_reported_as_an_error(queue):
    task = await run(queue, raises=run_outcome.NeedsYou("The workflow stopped.", run_outcome.APPROVAL_WAITING))
    assert (task["status"], task["reason"]) == ("needs_you", run_outcome.APPROVAL_WAITING)
    assert task["result"] == "The workflow stopped."


async def test_the_notice_of_an_unfinished_run_carries_its_reason(queue, monkeypatch):
    seen = []

    async def notify(task_id, summary, status, in_tok, out_tok):
        seen.append((summary, status))

    monkeypatch.setattr(task_queue, "_notify_callback", notify)
    await run(queue, {"text": "LLM error: x", "run_error": "The AI model returned an error."})
    assert seen == [("The AI model returned an error.", "failed")]


@pytest.mark.parametrize(
    "result, reason",
    [
        ({"error": "irreversible_not_allowed_unattended"}, run_outcome.REFUSED_CHANGE),
        ({"error": "browser_not_allowed_unattended"}, run_outcome.REFUSED_BROWSER),
        ({"error": "schedule_not_allowed_unattended"}, run_outcome.REFUSED_SCHEDULE),
        ({"error": "run_on_host needs a person", "needs_person": True}, run_outcome.REFUSED_COMMAND),
        ({"error": "skill_request_not_allowed_unattended"}, None),
        ({"error": "ask_user_not_allowed_unattended"}, None),
        ({"error": "tool_not_offered"}, None),
        ({"error": "Jira returned 500"}, None),
    ],
)
def test_which_refusals_count(result, reason):
    refused = {}
    token = run_outcome.refused_in_run.set(refused)
    try:
        run_outcome.note_tool_result("t", result)
    finally:
        run_outcome.refused_in_run.reset(token)
    assert list(refused.values()) == ([reason] if reason else [])


@pytest.mark.parametrize(
    "status, word",
    [("done", "completed"), ("failed", "failed"), ("needs_you", "needs you"), ("cancelled", "cancelled")],
)
def test_each_status_has_its_own_word(status, word):
    assert run_outcome.finished_word(status) == word


# ── what the agent loop puts on the stream ───────────────────────────────────


class Provider:
    context_window = 200_000

    def __init__(self, *turns):
        self.turns = list(turns)

    def normalize_tool_schema(self, t):
        return t

    def build_assistant_message(self, raw):
        return {"role": "assistant", "content": raw}

    def build_tool_result_message(self, tool_calls, results):
        return {"role": "user", "content": json.dumps(results)}

    async def stream_turn(self, model, system, msgs, tools):
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        for piece in turn.pop("pieces", []):
            yield {"type": "text_delta", "text": piece}
        yield {"type": "done", "usage": {}, "tool_calls": [], "raw_content": "", **turn}


def call(name, inputs=None, call_id="c1"):
    return SimpleNamespace(id=call_id, name=name, inputs=inputs or {})


async def stream_of(provider, tools=(), execute=None):
    async def ok(name, inputs):
        return {"ok": True}

    chunks = []
    async for chunk in _single_agent_loop(
        provider=provider, model="m", system="s", msgs=[{"role": "user", "content": "go"}],
        normalized_tools=[{"name": t} for t in tools], execute_tool=execute or ok,
        COM_BOUND_TOOLS=set(), TOOL_STATUS={}, _tool_toast=lambda *a, **k: None, _SLACK_SAFE_MSG="safe",
    ):
        if chunk.startswith("data: {"):
            chunks.append(json.loads(chunk[6:]))
    return chunks


def errors_in(chunks):
    return [c["run_error"] for c in chunks if "run_error" in c]


async def test_a_model_error_is_marked_on_the_stream():
    chunks = await stream_of(Provider(ValueError("boom")))
    assert errors_in(chunks) == [run_outcome.MODEL_ERROR]


async def test_an_empty_tool_request_is_marked():
    chunks = await stream_of(Provider({"stop_reason": "tool_use"}))
    assert errors_in(chunks) == [run_outcome.NO_REPLY]


async def test_a_model_refusal_is_marked():
    chunks = await stream_of(Provider({"stop_reason": "refusal"}))
    assert errors_in(chunks) == [run_outcome.MODEL_DECLINED]


async def test_a_loop_that_repeats_itself_is_marked():
    turn = {"stop_reason": "tool_use", "tool_calls": [call("read_file")]}
    chunks = await stream_of(Provider(dict(turn), dict(turn), dict(turn)), tools=["read_file"])
    assert errors_in(chunks) == [run_outcome.REPEATING]


async def test_a_clean_answer_is_not_marked():
    chunks = await stream_of(Provider({"stop_reason": "end_turn", "pieces": ["Done."]}))
    assert errors_in(chunks) == []


@pytest.mark.parametrize(
    "error, refusal_only",
    [("irreversible_not_allowed_unattended", True), ("saved_for_approval", True), ("timed out", False)],
)
async def test_the_banner_says_when_only_a_refusal_stopped_the_run(error, refusal_only):
    async def execute(name, inputs):
        return {"error": error}

    chunks = await stream_of(
        Provider(
            {"stop_reason": "tool_use", "tool_calls": [call("read_file")]},
            {"stop_reason": "end_turn", "pieces": ["Sorry."]},
        ),
        tools=["read_file"], execute=execute,
    )
    [banner] = [c for c in chunks if c.get("stalled")]
    assert banner.get("refusal_only", False) is refusal_only


async def _unattended(tool, inputs):
    ran = []

    async def execute(name, args):
        ran.append(name)
        return {"ok": True}

    run_tool, _, _ = _make_tool_runner(execute, frozenset(), {}, lambda n, r: None, "safe", context_id=None)
    refused = {}
    token = run_outcome.refused_in_run.set(refused)
    try:
        result = await asyncio.wait_for(run_tool(call(tool, inputs), asyncio.Queue()), 5)
    finally:
        run_outcome.refused_in_run.reset(token)
    return result, ran, refused


async def test_an_unattended_browser_call_is_refused_at_once(monkeypatch):
    import permissions

    monkeypatch.setattr(permissions, "decision", lambda *a, **k: "ask")
    result, ran, refused = await _unattended("browser_navigate", {"url": "https://example.com"})
    assert result["error"] == "browser_not_allowed_unattended" and ran == []
    assert refused == {"browser_navigate": run_outcome.REFUSED_BROWSER}


def test_an_unattended_host_command_says_it_needs_a_person():
    from skills.shell_runner.tools import _tool_run_on_host

    result = _tool_run_on_host("dir")
    assert result["needs_person"] is True


# ── A run stops needing the user once its saved actions are decided ──


async def waiting_run(queue, *tools, answer="Saved a copy for you."):
    async def save():
        for tool in tools or ("i",):
            await task_approvals.record(
                task_approvals.current_task_id.get(), "file_transfer", {"source_item_id": tool}, {}
            )

    task = await run(queue, {"token": answer}, before=save)
    async with aiosqlite.connect(scheduler.DB_PATH) as db:
        await db.execute(
            "INSERT INTO job_history (job_id, task_id, status, started_at) VALUES (?, ?, ?, ?)",
            ("j1", task["task_id"], "needs_you", "2026-12-31T00:00:00+00:00"),
        )
        await db.commit()
    ids = [a["approval_id"] for a in await task_approvals.list_for_task(task["task_id"])]
    return task["task_id"], ids


async def state(queue, task_id):
    task = await queue.get_task(task_id)
    async with aiosqlite.connect(scheduler.DB_PATH) as db:
        async with db.execute("SELECT status FROM job_history WHERE task_id=?", (task_id,)) as cur:
            history = (await cur.fetchone())[0]
    assert history == task["status"], "the job's run line does not follow the task"
    return task["status"], task["reason"]


def tool_answers(monkeypatch, result):
    import app

    async def execute_tool(name, inputs, **kwargs):
        return result

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    monkeypatch.setattr(task_approvals, "source_problem", lambda row: "")


async def test_approving_the_last_saved_action_finishes_the_run(queue, monkeypatch):
    tool_answers(monkeypatch, {"status": "moved", "message": "Copied."})
    task_id, (first, second) = await waiting_run(queue, "a", "b")
    await task_routes.approve_saved_action(first)
    assert await state(queue, task_id) == ("needs_you", run_outcome.APPROVAL_WAITING)
    await task_routes.approve_saved_action(second)
    assert await state(queue, task_id) == ("done", None)


async def test_declining_the_saved_action_finishes_the_run(queue):
    task_id, (only,) = await waiting_run(queue)
    await task_routes.skip_saved_action(only)
    assert await state(queue, task_id) == ("done", None)


@pytest.mark.parametrize(
    "result, reason",
    [
        ({"error": "no room"}, run_outcome.ACTION_FAILED),
        ({"error": "timed out", "ambiguous": True}, run_outcome.ACTION_UNCONFIRMED),
    ],
)
async def test_an_approved_action_that_breaks_fails_the_run(queue, monkeypatch, result, reason):
    tool_answers(monkeypatch, result)
    task_id, (only,) = await waiting_run(queue)
    await task_routes.approve_saved_action(only)
    assert await state(queue, task_id) == ("failed", reason)


async def test_an_expired_approval_fails_the_run_when_the_list_is_read(queue):
    task_id, (only,) = await waiting_run(queue)
    async with aiosqlite.connect(task_approvals.DB_PATH) as db:
        await db.execute("UPDATE task_approvals SET created_at='2020-01-01T00:00:00+00:00'")
        await db.commit()
    await task_routes.get_tasks_endpoint()
    assert await state(queue, task_id) == ("failed", run_outcome.APPROVAL_EXPIRED)


async def test_a_question_is_still_open_after_the_approval(queue):
    task_id, (only,) = await waiting_run(queue, answer="NEEDS YOUR INPUT: which market?")
    await task_routes.skip_saved_action(only)
    assert await state(queue, task_id) == ("needs_you", "which market?")


async def test_a_refused_action_is_not_forgotten_after_the_approval(queue):
    async def before():
        await task_approvals.record(task_approvals.current_task_id.get(), "file_transfer", {"source_item_id": "i"}, {})
        run_outcome.note_tool_result("send_email", {"error": "irreversible_not_allowed_unattended"})

    task = await run(queue, {"token": "Partly done."}, before=before)
    (only,) = await task_approvals.list_for_task(task["task_id"])
    await task_routes.skip_saved_action(only["approval_id"])
    task = await queue.get_task(task["task_id"])
    assert (task["status"], task["reason"]) == ("needs_you", run_outcome.REFUSED_CHANGE)


async def test_workflow_steps_that_never_ran_fail_the_run_after_the_approval(queue, monkeypatch):
    async def list_run_nodes(task_id):
        return [{"status": "failed"}, {"status": "blocked"}]

    monkeypatch.setattr(scheduler, "list_run_nodes", list_run_nodes)
    task_id, (only,) = await waiting_run(queue)
    async with aiosqlite.connect(task_queue.DB_PATH) as db:
        await db.execute("UPDATE tasks SET graph_job_id='j1'")
        await db.commit()
    await task_routes.skip_saved_action(only)
    assert await state(queue, task_id) == ("failed", run_outcome.STEPS_NOT_RUN)
