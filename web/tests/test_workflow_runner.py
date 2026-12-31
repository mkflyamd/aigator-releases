"""Graph runner: branching, parallel, merge, failure, timeouts, locks. All fake LLM."""

import asyncio

import pytest

from workflow_runner import (
    RunResult,
    build_plan,
    exclusive_kinds,
    parse_yes_no,
    run_plan,
    topo_order,
)


def trig():
    return {"id": "t", "type": "trigger", "data": {"label": "Flow", "type": "interval"}}


def step(nid, skill="web", text=None):
    return {"id": nid, "type": "skill", "data": {"id": skill, "instruction": text or nid}}


def cond(nid, q="Is it ready?"):
    return {"id": nid, "type": "if", "data": {"question": q}}


def flow(nid, kind):
    return {"id": nid, "type": kind, "data": {}}


def edge(src, dst, handle="out"):
    return {"id": f"{src}-{dst}-{handle}", "source": src, "target": dst,
            "sourceHandle": handle, "targetHandle": "in"}


def plan_of(nodes, edges):
    return build_plan({"nodes": nodes, "edges": edges})


class Recorder:
    def __init__(self, answers=None, fail=(), delay=0.0):
        self.calls = []
        self.inputs = {}
        self.memory = {}
        self.answers = list(answers or [])
        self.fail = set(fail)
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.judged = []

    async def step(self, node, text, memory):
        self.calls.append(node.id)
        self.inputs[node.id] = text
        self.memory[node.id] = memory
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if node.id in self.fail:
                raise RuntimeError(f"{node.id} broke")
            return f"[{node.id}]"
        finally:
            self.active -= 1

    async def judge(self, question, context, strict=False):
        self.judged.append((question, context, strict))
        return self.answers.pop(0) if self.answers else "yes"


async def go(plan, rec, **kw):
    return await run_plan(plan, step_fn=rec.step, judge_fn=rec.judge, **kw)


@pytest.mark.parametrize("text,want", [
    ("Yes", "yes"), ("no.", "no"), ("  YES, because it is.", "yes"),
    ("No\nmaybe yes", "no"), ("maybe", None), ("", None), ("yes or no?", None),
    ("I think yes", None),
])
def test_parse_yes_no(text, want):
    assert parse_yes_no(text) == want


async def test_linear_chain_passes_output_forward():
    plan = plan_of([trig(), step("a"), step("b")], [edge("t", "a"), edge("a", "b")])
    rec = Recorder()
    res = await go(plan, rec)
    assert res.status == "ok"
    assert rec.calls == ["a", "b"]
    assert rec.inputs["b"] == "[a]"
    assert res.text == "[b]"


async def test_memory_note_is_ignored_and_memory_chain_is_walked():
    nodes = [trig(), {"id": "m", "type": "memory", "data": {"enabled": True}}, step("a"),
             {"id": "n", "type": "note", "data": {"text": "hi"}}]
    plan = plan_of(nodes, [edge("t", "m"), edge("m", "a")])
    rec = Recorder()

    async def memory_fn(node, text):
        return f"facts-for-{node.id}"

    res = await go(plan, rec, memory_fn=memory_fn)
    assert res.status == "ok"
    assert rec.memory["a"] == "facts-for-a"
    assert "m" not in plan.nodes and "n" not in plan.nodes


async def test_memory_off_passes_empty_memory():
    plan = plan_of([trig(), step("a")], [edge("t", "a")])
    rec = Recorder()

    async def memory_fn(node, text):
        raise AssertionError("must not be called")

    await go(plan, rec, memory_fn=memory_fn)
    assert rec.memory["a"] == ""


async def test_memory_failure_does_not_fail_the_step():
    nodes = [trig(), {"id": "m", "type": "memory", "data": {}}, step("a")]
    plan = plan_of(nodes, [edge("t", "a")])
    rec = Recorder()

    async def memory_fn(node, text):
        raise RuntimeError("down")

    res = await go(plan, rec, memory_fn=memory_fn)
    assert res.status == "ok" and rec.memory["a"] == ""


def if_graph():
    nodes = [trig(), cond("c"), step("y"), step("n")]
    edges = [edge("t", "c"), edge("c", "y", "yes"), edge("c", "n", "no")]
    return nodes, edges


@pytest.mark.parametrize("answer,ran,skipped", [("Yes", "y", "n"), ("no", "n", "y")])
async def test_if_takes_one_branch(answer, ran, skipped):
    rec = Recorder(answers=[answer])
    res = await go(plan_of(*if_graph()), rec)
    assert res.status == "ok"
    assert rec.calls == [ran]
    assert res.states[skipped] == "skipped"
    assert res.text == f"[{ran}]"


async def test_if_sees_question_and_upstream_text():
    nodes = [trig(), step("a"), cond("c", "Was it big?"), step("y"), step("n")]
    edges = [edge("t", "a"), edge("a", "c"), edge("c", "y", "yes"), edge("c", "n", "no")]
    rec = Recorder()
    await go(plan_of(nodes, edges), rec)
    assert rec.judged == [("Was it big?", "[a]", False)]


async def test_ambiguous_answer_retries_once_strictly_then_ok():
    rec = Recorder(answers=["hmm", "No"])
    res = await go(plan_of(*if_graph()), rec)
    assert res.status == "ok" and rec.calls == ["n"]
    assert [j[2] for j in rec.judged] == [False, True]


async def test_ambiguous_twice_fails_the_run_and_starts_nothing_downstream():
    rec = Recorder(answers=["maybe", "perhaps"])
    res = await go(plan_of(*if_graph()), rec)
    assert res.status == "failed"
    assert "Yes or No" in res.errors["c"]
    assert rec.calls == []
    assert res.states["y"] == "blocked" and res.states["n"] == "blocked"


async def test_on_state_reports_running_then_the_settled_state_and_survives_a_bad_callback():
    events = []
    rec = Recorder(answers=["Yes"])
    res = await go(plan_of(*if_graph()), rec, on_state=lambda nid, st, detail: events.append((nid, st, detail)))
    assert res.status == "ok"
    assert ("c", "running", None) in events and ("c", "done", "yes") in events
    assert ("y", "running", None) in events and ("y", "done", None) in events
    assert ("n", "skipped", None) in events

    def boom(nid, st, detail):
        raise ValueError("callback broke")

    res = await go(plan_of(*if_graph()), Recorder(answers=["No"]), on_state=boom)
    assert res.status == "ok"


def fork_join():
    nodes = [trig(), flow("p", "parallel"), step("a"), step("b"), step("c"), flow("m", "merge"), step("z")]
    edges = [edge("t", "p"), edge("p", "a"), edge("p", "b"), edge("p", "c"),
             edge("a", "m"), edge("b", "m"), edge("c", "m"), edge("m", "z")]
    return nodes, edges


async def test_parallel_branches_overlap_and_merge_waits_for_all():
    rec = Recorder(delay=0.05)
    res = await go(plan_of(*fork_join()), rec)
    assert res.status == "ok"
    assert rec.peak == 3
    assert rec.calls[-1] == "z"
    assert rec.inputs["z"] == "[a]\n\n[b]\n\n[c]"


async def test_parallel_is_capped():
    nodes = [trig(), flow("p", "parallel")] + [step(f"s{i}") for i in range(6)]
    edges = [edge("t", "p")] + [edge("p", f"s{i}") for i in range(6)]
    rec = Recorder(delay=0.03)
    res = await go(plan_of(nodes, edges), rec)
    assert res.status == "ok"
    assert rec.peak == 3
    assert len(rec.calls) == 6


async def test_max_parallel_one_runs_serially():
    rec = Recorder(delay=0.02)
    await go(plan_of(*fork_join()), rec, max_parallel=1)
    assert rec.peak == 1


async def test_merge_order_is_deterministic_not_by_finish_time():
    nodes = [trig(), flow("p", "parallel"), step("slow"), step("fast"), flow("m", "merge"), step("z")]
    edges = [edge("t", "p"), edge("p", "slow"), edge("p", "fast"),
             edge("slow", "m"), edge("fast", "m"), edge("m", "z")]
    rec = Recorder()
    orig = rec.step

    async def uneven(node, text, memory):
        await asyncio.sleep(0.06 if node.id == "slow" else 0)
        return await orig(node, text, memory)

    res = await run_plan(plan_of(nodes, edges), step_fn=uneven, judge_fn=rec.judge)
    assert res.status == "ok"
    assert rec.inputs["z"] == "[slow]\n\n[fast]"


async def test_merge_after_if_with_dead_branch_does_not_deadlock():
    nodes = [trig(), cond("c"), step("y"), step("n"), flow("m", "merge"), step("z")]
    edges = [edge("t", "c"), edge("c", "y", "yes"), edge("c", "n", "no"),
             edge("y", "m"), edge("n", "m"), edge("m", "z")]
    rec = Recorder(answers=["yes"])
    res = await asyncio.wait_for(go(plan_of(nodes, edges), rec), 5)
    assert res.status == "ok"
    assert rec.calls == ["y", "z"]
    assert rec.inputs["z"] == "[y]"


async def test_failure_lets_siblings_finish_and_blocks_downstream():
    rec = Recorder(delay=0.02, fail={"b"})
    res = await go(plan_of(*fork_join()), rec)
    assert res.status == "failed"
    assert res.errors == {"b": "b broke"}
    assert res.states["a"] == "done" and res.states["c"] == "done"
    assert res.states["b"] == "failed"
    assert res.states["m"] == "blocked" and res.states["z"] == "blocked"
    assert "z" not in rec.calls
    assert res.text == "[a]\n\n[c]"


async def test_failure_on_one_branch_of_if_chain_stops_only_downstream():
    nodes = [trig(), step("a"), step("b"), step("c")]
    edges = [edge("t", "a"), edge("a", "b"), edge("b", "c")]
    res = await go(plan_of(nodes, edges), Recorder(fail={"b"}))
    assert res.status == "failed"
    assert res.states == {"t": "done", "a": "done", "b": "failed", "c": "blocked"}
    assert res.text == "[a]"


async def test_node_timeout_fails_that_node():
    plan = plan_of([trig(), step("a"), step("b")], [edge("t", "a"), edge("a", "b")])
    res = await go(plan, Recorder(delay=1), node_timeout=0.05)
    assert res.status == "failed"
    assert res.errors["a"] == "Timed out."
    assert res.states["b"] == "blocked"


async def test_run_timeout_cancels_and_keeps_partial_result():
    nodes = [trig(), step("a"), step("b")]
    plan = plan_of(nodes, [edge("t", "a"), edge("a", "b")])
    rec = Recorder()
    orig = rec.step

    async def slow_b(node, text, memory):
        if node.id == "b":
            await asyncio.sleep(5)
        return await orig(node, text, memory)

    res = await run_plan(plan, step_fn=slow_b, judge_fn=rec.judge, run_timeout=0.1)
    assert res.status == "timeout"
    assert res.states["a"] == "done" and res.states["b"] == "cancelled"
    assert res.text == "[a]"


async def test_cancel_event_stops_the_run():
    plan = plan_of([trig(), step("a"), step("b")], [edge("t", "a"), edge("a", "b")])
    rec = Recorder(delay=5)
    cancel = asyncio.Event()
    task = asyncio.ensure_future(go(plan, rec, cancel_event=cancel))
    await asyncio.sleep(0.05)
    cancel.set()
    res = await asyncio.wait_for(task, 2)
    assert res.status == "cancelled"
    assert res.states["a"] == "cancelled" and res.states["b"] == "skipped"
    assert rec.active == 0


def test_exclusive_kinds():
    assert exclusive_kinds(build_plan({"nodes": [trig(), step("a", "browser")], "edges": []}).nodes["a"]) == {"browser"}
    p = build_plan({"nodes": [trig(), step("x", "excel"), step("y", "docx"), step("w", "web"), step("e", "")],
                    "edges": []})
    assert exclusive_kinds(p.nodes["x"]) == {"office"}
    assert exclusive_kinds(p.nodes["y"]) == {"office"}
    assert exclusive_kinds(p.nodes["w"]) == frozenset()
    assert exclusive_kinds(p.nodes["e"]) == {"browser", "office"}
    assert exclusive_kinds(p.nodes["t"]) == frozenset()


@pytest.mark.parametrize("skill", ["browser", "excel", ""])
async def test_exclusive_steps_never_overlap(skill):
    nodes = [trig(), flow("p", "parallel"), step("a", skill), step("b", skill), step("c", skill)]
    edges = [edge("t", "p"), edge("p", "a"), edge("p", "b"), edge("p", "c")]
    rec = Recorder(delay=0.03)
    res = await go(plan_of(nodes, edges), rec)
    assert res.status == "ok"
    assert rec.peak == 1


async def test_browser_and_office_steps_do_not_overlap_with_the_holder_step():
    nodes = [trig(), flow("p", "parallel"), step("a", "browser"), step("b", "excel"), step("h", "")]
    edges = [edge("t", "p"), edge("p", "a"), edge("p", "b"), edge("p", "h")]
    rec = Recorder(delay=0.03)
    await go(plan_of(nodes, edges), rec)
    assert rec.peak == 2  # browser and excel may overlap; the holder waits for both


async def test_ordinary_skills_run_concurrently_with_an_exclusive_one():
    nodes = [trig(), flow("p", "parallel"), step("a", "browser"), step("b", "web")]
    edges = [edge("t", "p"), edge("p", "a"), edge("p", "b")]
    rec = Recorder(delay=0.05)
    await go(plan_of(nodes, edges), rec)
    assert rec.peak == 2


def test_topo_order_is_stable_by_saved_position():
    plan = plan_of(*fork_join())
    assert topo_order(plan) == ["t", "p", "a", "b", "c", "m", "z"]


async def test_plan_can_be_run_twice():
    plan = plan_of(*if_graph())
    first = await go(plan, Recorder(answers=["yes"]))
    second = await go(plan, Recorder(answers=["no"]))
    assert first.text == "[y]" and second.text == "[n]"


def test_run_result_defaults():
    assert RunResult(status="ok").text == ""
