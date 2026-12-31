"""A saved branching workflow, end to end below the LLM: scheduler -> task queue ->
graph run -> per-node rows, with the agent run and the Yes/No judge faked."""

import asyncio
import json
from unittest.mock import AsyncMock

import aiosqlite
import pytest

import scheduler as sched
import task_queue
import workflow_compiler as wc
import workflow_exec as wx


def sse(obj):
    return f"data: {json.dumps(obj)}\n\n"


# ── collect_final_text ───────────────────────────────────────────────────────


async def stream(*chunks):
    for c in chunks:
        yield c


async def test_collect_keeps_only_text_after_the_last_tool_round():
    got = await wx.collect_final_text(
        stream(
            sse({"token": "Let me check. "}),
            sse({"phase": "tool_round"}),
            sse({"token": "The answer "}),
            sse({"text": "is 4."}),
            sse({"usage": {"input_tokens": 10, "output_tokens": 3}}),
            "data: [DONE]\n\n",
        )
    )
    assert got.text == "The answer is 4."
    assert (got.input_tokens, got.output_tokens) == (10, 3)
    assert got.exhausted is None


async def test_collect_reports_the_step_limit_and_skips_noise():
    got = await wx.collect_final_text(stream("not sse", "data: {oops", sse({"exhausted": True, "iterations": 7})))
    assert got.exhausted == 7


async def test_collect_hands_pane_and_draft_chunks_to_the_caller():
    seen = []
    draft = sse({"draft": "email", "draftData": {"draft_id": "d1"}})
    await wx.collect_final_text(stream(draft, sse({"token": "x"})), on_signal=seen.append)
    assert seen == [draft]


# ── fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
async def dbs(tmp_path, monkeypatch):
    sched_db = tmp_path / "sched.db"
    async with aiosqlite.connect(sched_db) as db:
        await db.execute(sched._DDL_JOB_META)
        await db.execute(sched._DDL_JOB_HISTORY)
        await db.execute(sched._DDL_JOB_RUN_NODES)
        for ddl in (sched._DDL_ADD_GRAPH_COL, sched._DDL_ADD_MODEL_COL):
            try:
                await db.execute(ddl)
            except Exception:
                pass
        await db.commit()
    monkeypatch.setattr(sched, "DB_PATH", sched_db)
    monkeypatch.setattr(task_queue, "DB_PATH", tmp_path / "tasks.db")
    await task_queue.init_db()
    monkeypatch.setattr(wc, "flow_enabled", lambda: True)
    return tmp_path


async def add_job(job_id, graph, *, prompt="Execute this workflow: Fruit", tab=None, model=None):
    async with aiosqlite.connect(sched.DB_PATH) as db:
        await db.execute(
            "INSERT INTO job_meta (job_id, name, prompt, trigger_type, trigger_args, skills, created_at, graph, "
            "tab_context_id, model) VALUES (?, 'Fruit', ?, 'interval', '{}', '[]', 'now', ?, ?, ?)",
            (job_id, prompt, json.dumps(graph) if graph is not None else None, tab, model),
        )
        await db.commit()


def n(nid, type_, **data):
    return {"id": nid, "type": type_, "position": {"x": 0, "y": 0}, "data": data}


def e(src, dst, handle="out"):
    return {"id": f"{src}-{dst}", "source": src, "target": dst, "sourceHandle": handle, "targetHandle": "in"}


def stamped(nodes, edges):
    return wc.stamp_graph({"nodes": nodes, "edges": edges})


def citrus_graph():
    return stamped(
        [
            n("t", "trigger", label="Fruit", type="interval", minutes="30"),
            n("a", "skill", id="web", instruction="List three fruits"),
            n("c", "if", question="Is there a citrus fruit?"),
            n("y", "skill", id="web", instruction="Write the word CITRUS"),
            n("no", "skill", id="web", instruction="Write the word OTHER"),
            n("m", "merge", mode="all"),
            n("o", "output"),
        ],
        [e("t", "a"), e("a", "c"), e("c", "y", "yes"), e("c", "no", "no"), e("y", "m"), e("no", "m"), e("m", "o")],
    )


class FakeAgent:
    """Stands in for _bg_run_fn: answers by a rule keyed on words in the prompt."""

    def __init__(self, answers=None, delay=0.0):
        self.answers = answers or {}
        self.delay = delay
        self.calls = []
        self.active = 0
        self.max_active = 0

    async def __call__(self, prompt, skills=None, model=None):
        self.calls.append({"prompt": prompt, "skills": list(skills or []), "model": model})
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            for needle, reply in self.answers.items():
                if needle in prompt:
                    if isinstance(reply, Exception):
                        raise reply
                    yield sse({"token": reply})
                    yield sse({"usage": {"input_tokens": 5, "output_tokens": 2}})
                    return
            yield sse({"token": "ok"})
        finally:
            self.active -= 1


class FakeJudge:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, question, context, strict=False, model=None):
        self.calls.append({"question": question, "context": context, "strict": strict, "model": model})
        return self.replies.pop(0) if self.replies else "Yes"


async def run(job_id, agent, judge, task_id="task-1", model=None):
    fn = wx.make_graph_run_fn(agent, judge)
    chunks = []
    error = None
    try:
        async for c in fn(job_id, task_id, model=model):
            chunks.append(c)
    except RuntimeError as exc:
        error = str(exc)
    return chunks, error


def final_text(chunks):
    out = []
    for c in chunks:
        msg = json.loads(c[6:])
        if "token" in msg:
            out.append(msg["token"])
    return "".join(out)


async def rows(task_id="task-1"):
    return {r["node_id"]: r for r in await sched.list_run_nodes(task_id)}


# ── a run ────────────────────────────────────────────────────────────────────


async def test_if_yes_runs_the_yes_branch_and_skips_the_other(dbs):
    await add_job("j", citrus_graph())
    agent = FakeAgent({"List three fruits": "orange, apple, pear", "CITRUS": "CITRUS", "OTHER": "OTHER"})
    judge = FakeJudge("Yes")
    chunks, error = await run("j", agent, judge)

    assert error is None
    assert final_text(chunks) == "CITRUS"
    assert [c["prompt"] for c in agent.calls][0].startswith("Use web to: List three fruits")
    assert "orange, apple, pear" in agent.calls[1]["prompt"]
    assert judge.calls[0]["question"] == "Is there a citrus fruit?"
    assert "orange, apple, pear" in judge.calls[0]["context"]
    r = await rows()
    assert {k: v["status"] for k, v in r.items()} == {
        "t": "done", "a": "done", "c": "done", "y": "done", "no": "skipped", "m": "done", "o": "done",
    }
    assert r["c"]["result"] == "Answer: Yes"
    assert r["y"]["result"] == "CITRUS"
    assert r["a"]["input_tokens"] == 5 and r["a"]["output_tokens"] == 2
    usage = [json.loads(c[6:])["usage"] for c in chunks if '"usage"' in c][0]
    assert usage == {"input_tokens": 10, "output_tokens": 4}


async def test_if_no_runs_the_other_branch(dbs):
    await add_job("j", citrus_graph())
    agent = FakeAgent({"CITRUS": "CITRUS", "OTHER": "OTHER"})
    chunks, error = await run("j", agent, FakeJudge("No"))
    assert error is None and final_text(chunks) == "OTHER"
    r = await rows()
    assert r["y"]["status"] == "skipped" and r["no"]["status"] == "done"


async def test_an_unclear_answer_is_retried_once_then_fails_the_run(dbs):
    await add_job("j", citrus_graph())
    judge = FakeJudge("Hmm, hard to say", "Maybe")
    chunks, error = await run("j", FakeAgent(), judge)
    assert [c["strict"] for c in judge.calls] == [False, True]
    assert "clear Yes or No" in error
    r = await rows()
    assert r["c"]["status"] == "failed" and "clear Yes or No" in r["c"]["error"]
    assert r["y"]["status"] == r["no"]["status"] == "blocked"
    assert r["m"]["status"] == "blocked" and r["o"]["status"] == "blocked"


async def test_a_failed_step_stops_downstream_and_the_message_names_it(dbs):
    await add_job("j", citrus_graph())
    agent = FakeAgent({"List three fruits": RuntimeError("provider down")})
    chunks, error = await run("j", agent, FakeJudge())
    assert 'The workflow stopped. "web" failed: provider down' in error
    assert len(agent.calls) == 1
    r = await rows()
    assert r["a"]["status"] == "failed" and r["a"]["error"] == "provider down"
    assert r["c"]["status"] == "blocked"


async def test_needs_your_input_fails_the_step_with_the_question(dbs):
    await add_job("j", citrus_graph())
    agent = FakeAgent({"List three fruits": "NEEDS YOUR INPUT: which market?\nmore"})
    _, error = await run("j", agent, FakeJudge())
    assert "NEEDS YOUR INPUT: which market?" in error


async def test_a_step_that_hits_the_step_limit_fails(dbs):
    await add_job("j", citrus_graph())

    async def tired(prompt, skills=None, model=None):
        yield sse({"exhausted": True, "iterations": 9})

    _, error = await run("j", tired, FakeJudge())
    assert "9-step limit" in error


async def test_drafts_from_a_step_reach_the_task_queue(dbs):
    await add_job("j", citrus_graph())
    draft = sse({"draft": "email", "draftData": {"draft_id": "d1"}})

    async def drafting(prompt, skills=None, model=None):
        yield draft
        yield sse({"token": "done"})

    chunks, error = await run("j", drafting, FakeJudge("Yes"))
    assert error is None and draft in chunks


async def test_the_job_model_reaches_steps_and_the_judge(dbs):
    await add_job("j", citrus_graph())
    agent, judge = FakeAgent(), FakeJudge("Yes")
    await run("j", agent, judge, model="claude-x")
    assert {c["model"] for c in agent.calls} == {"claude-x"}
    assert judge.calls[0]["model"] == "claude-x"


async def test_tab_pins_and_memory_reach_every_step(dbs, monkeypatch):
    graph = stamped(
        [
            n("t", "trigger", label="Fruit", type="interval", minutes="30"),
            n("mem", "memory", enabled=True),
            n("p", "parallel"),
            n("a", "skill", id="web", instruction="Write A"),
            n("b", "skill", id="web", instruction="Write B"),
            n("m", "merge", mode="all"),
        ],
        [e("t", "p"), e("p", "a"), e("p", "b"), e("a", "m"), e("b", "m")],
    )
    await add_job("j", graph, tab="tab-1")
    monkeypatch.setattr(sched, "_render_pins_block", lambda tab: ("PINS\n\n---\n\n", ["excel"]))
    retrieved = AsyncMock(return_value="REMEMBERED")
    engine = type("E", (), {"toggle": lambda self, on: None, "retrieve_context": retrieved})()
    import types, sys

    monkeypatch.setitem(sys.modules, "graphiti_memory", types.SimpleNamespace(get_memory_engine=lambda: engine))
    agent = FakeAgent()
    chunks, error = await run("j", agent, FakeJudge())
    assert error is None
    assert retrieved.await_count == 1
    for call in agent.calls:
        assert call["prompt"].startswith("PINS")
        assert "REMEMBERED" in call["prompt"]
        assert "excel" in call["skills"] and "web" in call["skills"]


async def test_urls_in_a_step_make_it_hold_the_browser_but_plain_steps_overlap(dbs):
    def fork(instr_a, instr_b):
        return stamped(
            [
                n("t", "trigger", label="Fork", type="interval", minutes="30"),
                n("p", "parallel"),
                n("a", "skill", id="web", instruction=instr_a),
                n("b", "skill", id="web", instruction=instr_b),
                n("m", "merge", mode="all"),
            ],
            [e("t", "p"), e("p", "a"), e("p", "b"), e("a", "m"), e("b", "m")],
        )

    await add_job("browsing", fork("Read https://a.example/x", "Read https://b.example/y"))
    agent = FakeAgent(delay=0.05)
    await run("browsing", agent, FakeJudge(), task_id="t1")
    assert agent.max_active == 1
    assert all("browser" in c["skills"] for c in agent.calls)

    await add_job("plain", fork("Write A", "Write B"))
    agent = FakeAgent(delay=0.05)
    await run("plain", agent, FakeJudge(), task_id="t2")
    assert agent.max_active == 2


async def test_a_step_with_nothing_to_do_passes_its_input_through(dbs):
    graph = stamped(
        [
            n("t", "trigger", label="Fruit", type="interval", minutes="30"),
            n("a", "skill", id="web", instruction="Write A"),
            n("blank", "skill", id="", instruction=""),
        ],
        [e("t", "a"), e("a", "blank")],
    )
    graph["nodes"].append(n("p", "parallel"))
    graph["edges"] = [e("t", "p"), e("p", "a"), e("a", "blank")]
    await add_job("j", graph)
    agent = FakeAgent({"Write A": "A!"})
    chunks, error = await run("j", agent, FakeJudge())
    assert error is None and len(agent.calls) == 1
    assert final_text(chunks) == "A!"


async def test_a_graph_that_cannot_run_here_is_refused(dbs, monkeypatch):
    await add_job("j", citrus_graph())
    monkeypatch.setattr(wc, "flow_enabled", lambda: False)
    _, error = await run("j", FakeAgent(), FakeJudge())
    assert "switched off" in error

    foreign = citrus_graph()
    foreign["min_reader"] = 99
    await add_job("f", foreign)
    monkeypatch.setattr(wc, "flow_enabled", lambda: True)
    _, error = await run("f", FakeAgent(), FakeJudge())
    assert "newer version" in error

    _, error = await run("missing", FakeAgent(), FakeJudge())
    assert "no longer exists" in error


async def test_cancelling_the_task_stops_the_running_steps(dbs):
    await add_job("j", citrus_graph())
    agent = FakeAgent(delay=5)
    fn = wx.make_graph_run_fn(agent, FakeJudge())

    async def drain():
        async for _ in fn("j", "task-c", model=None):
            pass

    t = asyncio.ensure_future(drain())
    await asyncio.sleep(0.1)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    await asyncio.sleep(0.05)
    assert agent.active == 0
    r = await rows("task-c")
    assert r["a"]["status"] == "failed" and "Cancelled" in r["a"]["error"]
    assert "running" not in {v["status"] for v in r.values()}


async def test_a_rerun_of_the_same_task_starts_from_clean_rows(dbs):
    await add_job("j", citrus_graph())
    await sched.record_run_node("task-1", "ghost", label="old", status="done", result="stale")
    await run("j", FakeAgent({"List three fruits": "orange"}), FakeJudge("Yes"))
    assert "ghost" not in await rows()


# ── scheduler and queue ──────────────────────────────────────────────────────


async def test_run_mode(dbs):
    assert sched.run_mode(None) == ("flat", "")
    assert sched.run_mode("not json") == ("flat", "")
    linear = stamped(
        [n("t", "trigger", label="L", type="interval", minutes="5"), n("a", "skill", id="web", instruction="x")],
        [e("t", "a")],
    )
    assert sched.run_mode(json.dumps(linear)) == ("flat", "")
    assert sched.run_mode(json.dumps(citrus_graph()))[0] == "graph"


async def test_a_fired_graph_job_is_queued_as_a_graph_task(dbs, monkeypatch):
    await add_job("j", citrus_graph())
    enqueue = AsyncMock(return_value="task-9")
    monkeypatch.setattr(task_queue, "enqueue", enqueue)
    await sched._execute_job("j")
    assert enqueue.await_args.kwargs["graph_job_id"] == "j"
    hist = await sched.get_job_history("j")
    assert [h["task_id"] for h in hist] == ["task-9"]


async def test_a_fired_plain_job_still_runs_flat(dbs, monkeypatch):
    plain = stamped(
        [n("t", "trigger", label="L", type="interval", minutes="5"), n("a", "skill", id="web", instruction="x")],
        [e("t", "a")],
    )
    await add_job("p", plain, prompt="Do x")
    enqueue = AsyncMock(return_value="task-1")
    monkeypatch.setattr(task_queue, "enqueue", enqueue)
    await sched._execute_job("p")
    assert "graph_job_id" not in enqueue.await_args.kwargs
    assert enqueue.await_args.args[0] == "Do x"


async def test_a_refused_graph_is_recorded_failed_and_never_queued(dbs, monkeypatch):
    foreign = citrus_graph()
    foreign["min_reader"] = 99
    await add_job("f", foreign)
    enqueue = AsyncMock(return_value="task-1")
    monkeypatch.setattr(task_queue, "enqueue", enqueue)
    await sched._execute_job("f")
    enqueue.assert_not_awaited()
    hist = await sched.get_job_history("f")
    assert [h["status"] for h in hist] == ["failed"]
    with pytest.raises(ValueError, match="newer version"):
        await sched.run_job_now("f")


async def test_run_now_queues_a_graph_task(dbs, monkeypatch):
    await add_job("j", citrus_graph())
    enqueue = AsyncMock(return_value="task-2")
    monkeypatch.setattr(task_queue, "enqueue", enqueue)
    assert await sched.run_job_now("j") == "task-2"
    assert enqueue.await_args.kwargs["graph_job_id"] == "j"


async def test_the_queue_remembers_the_graph_job_and_runs_the_graph_fn(dbs):
    seen = {}

    async def flat(prompt, skills=None, model=None):
        seen["flat"] = prompt
        yield sse({"token": "flat"})

    async def graph(job_id, task_id, model=None):
        seen["graph"] = (job_id, task_id, model)
        yield sse({"token": "graph result"})

    task_id = await task_queue.enqueue("flat text", context_id="j", model="m1", graph_job_id="j")
    assert (await task_queue.get_task(task_id))["graph_job_id"] == "j"
    plain_id = await task_queue.enqueue("plain text")
    assert (await task_queue.get_task(plain_id))["graph_job_id"] is None

    worker = asyncio.ensure_future(task_queue.worker(flat, graph))
    try:
        for _ in range(100):
            done = [(await task_queue.get_task(i))["status"] for i in (task_id, plain_id)]
            if done == ["done", "done"]:
                break
            await asyncio.sleep(0.1)
    finally:
        worker.cancel()
    assert done == ["done", "done"]
    assert seen["graph"] == ("j", task_id, "m1")
    assert seen["flat"] == "plain text"
    assert (await task_queue.get_task(task_id))["result"] == "graph result"


async def test_a_graph_task_without_a_graph_runner_fails_instead_of_running_flat(dbs):
    async def flat(prompt, skills=None, model=None):
        raise AssertionError("must not run the flat prompt")
        yield

    task_id = await task_queue.enqueue("flat text", graph_job_id="j")
    worker = asyncio.ensure_future(task_queue.worker(flat))
    try:
        for _ in range(100):
            status = (await task_queue.get_task(task_id))["status"]
            if status == "failed":
                break
            await asyncio.sleep(0.1)
    finally:
        worker.cancel()
    assert status == "failed"


async def test_deleting_tasks_drops_their_node_rows(dbs):
    import routes.tasks as rt

    one = await task_queue.enqueue("x", graph_job_id="j")
    two = await task_queue.enqueue("y", graph_job_id="j")
    for t in (one, two):
        await sched.record_run_node(t, "a", label="web", status="done", result="hi")
    await rt.delete_task(one)
    assert await sched.list_run_nodes(one) == []
    assert len(await sched.list_run_nodes(two)) == 1

    import aiosqlite

    async with aiosqlite.connect(task_queue.DB_PATH) as db:
        await db.execute("UPDATE tasks SET status = 'done' WHERE task_id = ?", (two,))
        await db.commit()
    assert (await rt.clear_completed_tasks())["deleted"] == 1
    assert await sched.list_run_nodes(two) == []


async def test_run_now_route_turns_a_refusal_into_409(dbs):
    import routes.scheduler as rs
    from fastapi import HTTPException

    foreign = citrus_graph()
    foreign["min_reader"] = 99
    await add_job("f", foreign)
    with pytest.raises(HTTPException) as exc:
        await rs.run_job_now("f")
    assert exc.value.status_code == 409 and "newer version" in exc.value.detail


async def test_run_route_lists_node_rows(dbs):
    import routes.workflow as rw
    from fastapi import HTTPException

    task_id = await task_queue.enqueue("x", graph_job_id="j")
    await sched.record_run_node(task_id, "a", label="web", status="running")
    await sched.record_run_node(task_id, "a", label="web", status="done", result="hi", output_tokens=3)
    out = await rw.get_workflow_run(task_id)
    assert out["status"] == "pending"
    [row] = out["nodes"]
    assert row["node_id"] == "a" and row["status"] == "done" and row["result"] == "hi"
    assert row["started_at"] and row["completed_at"] and row["output_tokens"] == 3
    with pytest.raises(HTTPException) as exc:
        await rw.get_workflow_run("nope")
    assert exc.value.status_code == 404


async def test_a_step_waiting_for_approval_does_not_let_its_dependents_run(dbs, monkeypatch):
    import task_approvals as ta

    monkeypatch.setattr(ta, "DB_PATH", dbs / "approvals.db")
    await ta.init_table()
    await add_job("j", citrus_graph())
    prompts = []

    async def saving(prompt, skills=None, model=None):
        prompts.append(prompt)
        await ta.record("task-1", "file_transfer", {"source_item_id": "i"}, {})
        yield sse({"token": "Saved for you to approve."})

    _, error = await run("j", saving, FakeJudge("Yes"))
    assert (
        '": Waiting for your approval. The steps that depend on this one did not run, '
        "and approving will not start them."
    ) in error
    assert "failed:" not in error
    assert len(prompts) == 1
    r = await rows()
    assert r["a"]["status"] == "failed" and r["c"]["status"] == "blocked"
    assert ta.saved_in_step.get() is None


# ── how a run ends ───────────────────────────────────────────────────────────


async def raised(job_id, agent, judge=None):
    try:
        async for _ in wx.make_graph_run_fn(agent, judge or FakeJudge("Yes"))(job_id, "task-1"):
            pass
    except RuntimeError as exc:
        return exc
    return None


def fork_graph():
    return stamped(
        [
            n("t", "trigger", label="Fruit", type="interval", minutes="30"),
            n("a", "skill", id="web", instruction="List apples"),
            n("b", "skill", id="web", instruction="List pears"),
            n("m", "merge", mode="all"),
            n("o", "output"),
        ],
        [e("t", "a"), e("t", "b"), e("a", "m"), e("b", "m"), e("m", "o")],
    )


async def test_a_model_error_fails_the_step_and_its_dependents_do_not_run(dbs):
    await add_job("j", citrus_graph())
    prompts = []

    async def broken(prompt, skills=None, model=None):
        prompts.append(prompt)
        yield sse({"text": "LLM error: 529", "run_error": "The AI model returned an error."})

    exc = await raised("j", broken)
    assert exc.run_reason == '"web" failed: The AI model returned an error.'
    assert len(prompts) == 1
    r = await rows()
    assert r["a"]["status"] == "failed" and r["c"]["status"] == "blocked"


async def test_a_failed_model_call_is_not_read_as_yes_or_no():
    chunks = stream(sse({"text": "LLM error: no", "run_error": "The AI model returned an error."}))
    with pytest.raises(RuntimeError, match="The AI model returned an error."):
        await wx.collect_judge_reply(chunks)


async def test_a_step_that_asks_for_input_needs_you(dbs):
    await add_job("j", citrus_graph())
    exc = await raised("j", FakeAgent({"List three fruits": "NEEDS YOUR INPUT: which market?"}))
    assert isinstance(exc, wx.run_outcome.NeedsYou) and exc.reason == "which market?"


async def test_a_step_with_a_saved_approval_needs_you(dbs, monkeypatch):
    import task_approvals as ta

    monkeypatch.setattr(ta, "DB_PATH", dbs / "approvals.db")
    await ta.init_table()
    await add_job("j", citrus_graph())

    async def saving(prompt, skills=None, model=None):
        await ta.record("task-1", "file_transfer", {"source_item_id": "i"}, {})
        yield sse({"token": "Saved for you to approve."})

    exc = await raised("j", saving)
    assert isinstance(exc, wx.run_outcome.NeedsYou) and exc.reason == wx.run_outcome.APPROVAL_WAITING


async def test_a_real_failure_beats_a_question_in_another_branch(dbs):
    await add_job("j", fork_graph())
    agent = FakeAgent({"List apples": "NEEDS YOUR INPUT: which?", "List pears": RuntimeError("provider down")})
    exc = await raised("j", agent)
    assert exc.run_reason == '"web" failed: provider down'


async def test_a_refusal_in_one_step_is_not_cleared_by_another(dbs):
    await add_job("j", citrus_graph())

    async def acting(prompt, skills=None, model=None):
        first = "List three fruits" in prompt
        result = {"error": "irreversible_not_allowed_unattended"} if first else {"ok": True}
        wx.run_outcome.note_tool_result("send_email", result)
        yield sse({"token": "ok"})

    refused = {}
    token = wx.run_outcome.refused_in_run.set(refused)
    try:
        assert await raised("j", acting) is None
    finally:
        wx.run_outcome.refused_in_run.reset(token)
    assert refused == {"send_email": wx.run_outcome.REFUSED_CHANGE}


async def test_a_question_in_another_branch_is_still_asked_after_the_approval(dbs, monkeypatch):
    import task_approvals as ta

    monkeypatch.setattr(ta, "DB_PATH", dbs / "approvals.db")
    await ta.init_table()
    await add_job("j", fork_graph())

    async def acting(prompt, skills=None, model=None):
        if "List apples" in prompt:
            yield sse({"token": "NEEDS YOUR INPUT: which?"})
            return
        await ta.record("task-1", "file_transfer", {"source_item_id": "i"}, {})
        yield sse({"token": "Saved for you to approve."})

    exc = await raised("j", acting)
    assert (exc.reason, exc.later) == (wx.run_outcome.APPROVAL_WAITING, "which?")


async def test_a_step_that_saves_and_asks_keeps_the_question(dbs, monkeypatch):
    import task_approvals as ta

    monkeypatch.setattr(ta, "DB_PATH", dbs / "approvals.db")
    await ta.init_table()
    await add_job("j", citrus_graph())

    async def acting(prompt, skills=None, model=None):
        await ta.record("task-1", "file_transfer", {"source_item_id": "i"}, {})
        yield sse({"token": "NEEDS YOUR INPUT: which market?"})

    saved = []
    token = ta.saved_in_step.set(saved)
    try:
        exc = await raised("j", acting)
    finally:
        ta.saved_in_step.reset(token)
    assert (exc.reason, exc.later) == (wx.run_outcome.APPROVAL_WAITING, "which market?")
    assert saved == ["file_transfer"]  # the run as a whole still knows that it saved one


async def test_a_workflow_that_runs_out_of_time_says_so(dbs, monkeypatch):
    real = wx.run_plan
    monkeypatch.setattr(wx, "run_plan", lambda plan, **kw: real(plan, run_timeout=0.05, **kw))
    await add_job("j", citrus_graph())

    async def slow(prompt, skills=None, model=None):
        await asyncio.sleep(5)
        yield sse({"token": "late"})

    exc = await raised("j", slow)
    assert exc.run_reason == "The workflow ran out of time."


# ── steps approved from chat run with the skills the card showed, no others ──


async def test_a_step_approved_with_no_skill_does_not_get_skills_inferred(dbs):
    seen = []

    async def agent(prompt, skills=None, model=None, **kwargs):
        seen.append((list(skills or []), kwargs))
        yield sse({"token": "ok"})

    graph = stamped(
        [
            n("t", "trigger", label="Fruit", type="interval", minutes="30"),
            n("i", "if", question="Is there a citrus fruit?"),
            n("a", "skill", id="", instruction="Say the calendar is quiet", skill_free=True),
            n("b", "skill", id="", instruction="Read the calendar"),
        ],
        [e("t", "i"), e("i", "a", "yes"), e("i", "b", "no")],
    )
    await add_job("j", graph)
    for task_id, answer in (("task-yes", "Yes"), ("task-no", "No")):
        _, error = await run("j", agent, FakeJudge(answer), task_id=task_id)
        assert error is None
    # A builder step with no skill keeps today's behaviour; only the approved one is pinned to none.
    assert seen == [([], {"infer_skills": False}), ([], {})]


def test_a_step_gets_the_skills_its_skill_requires_but_no_runner(monkeypatch):
    import shared
    from workflow_runner import PlanNode

    monkeypatch.setitem(shared.SKILL_REQUIRES, "email", ["calendar", "code_runner"])
    node = PlanNode(id="a", type="skill", data={}, rank=0)
    node.skill_id, node.instruction = "email", "Summarise it."
    assert wx.step_skills(node, []) == ["email", "calendar"]


def test_a_step_that_carries_tools_runs_with_them():
    from workflow_runner import PlanNode

    node = PlanNode(id="a", type="skill", data={"id": "", "skills": ["onedrive", "ppt"]}, rank=0)
    node.skill_id, node.instruction = "", "Add the next count."
    assert wx.step_skills(node, []) == ["onedrive", "ppt"]


async def test_a_background_run_told_not_to_infer_picks_no_skills():
    import app

    prompt = "Read my unread email"
    assert await app._background_inferred_skills(prompt, [], infer_skills=False) == []
    assert "email" in await app._background_inferred_skills(prompt, [])
    assert await app._background_inferred_skills(prompt, ["calendar"]) == ["calendar"]
    intent = {"skill": "email", "tool": "search_email"}
    assert not app._direct_intent_in_approved_skills(intent, [], prompt, infer_skills=False)
    assert app._direct_intent_in_approved_skills(intent, [], prompt)
