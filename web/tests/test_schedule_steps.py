"""schedule_task `steps`: chat builds the same If / Parallel graph the builder saves."""

from unittest.mock import AsyncMock, patch

import pytest

import app  # noqa: F401  (builds the tool registry)
import schedule_steps
from workflow_compiler import needs_executor, validate_graph
from workflow_runner import build_plan, run_plan

CRON = {"hour": 8, "minute": 0}

IF_STEPS = [
    {"type": "step", "skill": "email", "instruction": "Count the unread emails I received today. Answer with the number only."},
    {
        "type": "if",
        "question": "Is the number greater than 0?",
        "yes": [{"type": "step", "skill": "email", "instruction": "Summarise today's unread emails in 5 bullet points."}],
        "no": [{"type": "step", "instruction": 'Say "Nothing new today".'}],
    },
]

PARALLEL_STEPS = [
    {
        "type": "parallel",
        "branches": [
            [{"type": "step", "skill": "email", "instruction": "List today's unread emails."}],
            [{"type": "step", "skill": "calendar", "instruction": "List today's meetings."}],
        ],
    },
    {"type": "step", "instruction": "Write one short brief from both lists."},
]


def _build(steps, *, trigger_type="cron", trigger_args=None, memory=False, end_date=None):
    return schedule_steps.build_job("Unread", trigger_type, dict(trigger_args or CRON), end_date, memory, steps)


def _types(graph):
    return [n["type"] for n in graph["nodes"]]


async def _run(graph, answer):
    ran = []

    async def step_fn(node, upstream, memory):
        ran.append(node.instruction)
        return f"did {node.instruction}"

    async def judge_fn(question, context, strict=False):
        return answer

    async def memory_fn(node, text):
        return ""

    result = await run_plan(build_plan(graph), step_fn=step_fn, judge_fn=judge_fn, memory_fn=memory_fn)
    return ran, result


def test_if_steps_become_a_valid_branching_graph():
    graph, kwargs = _build(IF_STEPS)
    assert validate_graph(graph) == []
    assert needs_executor(graph)
    assert graph["min_reader"] == 2
    assert _types(graph) == ["trigger", "skill", "if", "skill", "skill", "output"]
    handles = sorted(e["sourceHandle"] for e in graph["edges"] if e["source"] == graph["nodes"][2]["id"])
    assert handles == ["no", "yes"]
    assert kwargs["trigger_type"] == "cron" and kwargs["trigger_args"]["hour"] in (8, "8")
    assert kwargs["skills"] == ["email"]


@pytest.mark.parametrize("answer,ran_path,skipped_path", [
    ("Yes", "Summarise", "Say"),
    ("No", "Say", "Summarise"),
])
async def test_the_if_path_that_runs_follows_the_answer(answer, ran_path, skipped_path):
    graph, _ = _build(IF_STEPS)
    ran, result = await _run(graph, answer)
    assert result.status == "ok"
    assert any(i.startswith(ran_path) for i in ran) and not any(i.startswith(skipped_path) for i in ran)


async def test_parallel_paths_rejoin_before_the_step_after_them():
    graph, kwargs = _build(PARALLEL_STEPS)
    assert validate_graph(graph) == []
    assert _types(graph) == ["trigger", "parallel", "skill", "skill", "merge", "skill", "output"]
    assert kwargs["skills"] == ["email", "calendar"]
    ran, result = await _run(graph, "Yes")
    assert result.status == "ok" and ran[-1].startswith("Write one short brief")


async def test_an_empty_path_goes_straight_on():
    steps = [{"type": "if", "question": "Any mail?", "no": [],
              "yes": [{"type": "step", "skill": "email", "instruction": "Summarise it."}]}]
    graph, _ = _build(steps)
    assert validate_graph(graph) == []
    assert _types(graph)[-1] == "output"
    ran, result = await _run(graph, "No")
    assert result.status == "ok" and ran == []


def test_memory_is_on_the_graph():
    graph, kwargs = _build(IF_STEPS, memory=True)
    assert "memory" in _types(graph) and kwargs["memory_enabled"] is True
    assert validate_graph(graph) == []


def test_midnight_is_not_turned_into_nine():
    _, kwargs = _build(IF_STEPS, trigger_args={"hour": 0, "minute": 0})
    assert str(kwargs["trigger_args"]["hour"]) == "0"


def test_a_cron_without_an_hour_still_runs_every_hour():
    _, kwargs = _build(IF_STEPS, trigger_args={"minute": 15})
    assert kwargs["trigger_args"]["hour"] == "*"


def test_interval_date_and_end_date_carry_over():
    _, kwargs = _build(IF_STEPS, trigger_type="interval", trigger_args={"minutes": 30}, end_date="2026-12-31T17:00:00")
    assert kwargs["trigger_args"] == {"minutes": 30} and kwargs["end_date"] == "2026-12-31T17:00:00"
    _, kwargs = _build(IF_STEPS, trigger_type="date", trigger_args={"run_date": "2027-01-02T09:00:00"})
    assert kwargs["trigger_args"] == {"run_date": "2027-01-02T09:00:00"}


@pytest.mark.parametrize("steps", [
    [],
    "summarise my email",
    [{"type": "loop", "steps": []}],
    [{"type": "step", "instruction": ""}],
    [{"type": "step", "instruction": "x", "retries": 3}],
    [{"type": "if", "question": "", "yes": [{"type": "step", "instruction": "x"}]}],
    [{"type": "if", "question": "q", "yes": [], "no": []}],
    [{"type": "if", "question": "q", "yes": [{"type": "step", "instruction": "x"}], "else_if": []}],
    [{"type": "parallel", "branches": [[{"type": "step", "instruction": "x"}]]}],
    [{"type": "parallel", "branches": [[{"type": "step", "instruction": "x"}], []]}],
    [{"type": "step", "instruction": "x"}] * 41,
])
def test_what_cannot_be_built_is_refused_not_dropped(steps):
    with pytest.raises(schedule_steps.StepsError):
        _build(steps)


def test_very_deep_nesting_is_refused():
    steps = [{"type": "step", "instruction": "x"}]
    for _ in range(9):
        steps = [{"type": "if", "question": "q", "yes": steps}]
    with pytest.raises(schedule_steps.StepsError):
        _build(steps)


def test_flow_steps_switched_off_creates_nothing():
    with patch("workflow_compiler.flow_enabled", return_value=False):
        with pytest.raises(schedule_steps.StepsError):
            _build(IF_STEPS)


def test_a_skill_that_needs_a_code_runner_is_refused_for_steps(monkeypatch):
    import shared

    monkeypatch.setitem(shared.SKILL_DEPENDENCIES_MAP, "email", [{"id": "code_runner"}])
    with pytest.raises(schedule_steps.StepsError, match="code_runner"):
        _build(IF_STEPS)


@pytest.fixture
def add_job():
    fake = AsyncMock(return_value={"job_id": "j1", "next_run_time": None})
    with patch("scheduler.add_job", new=fake):
        yield fake


async def _schedule(steps, prompt="Unread mail check"):
    from skills._always_on.tools import _tool_schedule_task

    return await _tool_schedule_task(
        name="Unread", prompt=prompt, trigger_type="cron", cron_hour=8, cron_minute=0,
        skills=["email", "jira"], steps=steps,
    )


async def test_schedule_task_saves_the_graph_with_the_job(add_job):
    result = await _schedule(IF_STEPS)
    assert result.get("ok") is True
    sent = add_job.await_args.kwargs
    assert _types(sent["graph"]) == ["trigger", "skill", "if", "skill", "skill", "output"]
    # Skills come from the steps, not from the list the model passed alongside.
    assert sent["skills"] == ["email"]
    assert "Count the unread emails" in sent["prompt"]


async def test_schedule_task_creates_nothing_for_steps_it_cannot_build(add_job):
    result = await _schedule([{"type": "loop"}])
    assert "error" in result
    add_job.assert_not_awaited()


async def test_the_preview_chat_guard_covers_step_instructions(add_job):
    steps = [{"type": "step", "skill": "teams", "instruction": 'Post to chat_id "19:preview-abc".'}]
    result = await _schedule(steps)
    assert "preview" in result["error"].lower()
    add_job.assert_not_awaited()


@pytest.mark.parametrize("text,kind", [
    ("Count mail. If: Is it more than 0? Yes path: summarise. No path: say nothing.", "if"),
    ("if yes, summarise it", "if"),
    ("On the no branch, say nothing", "if"),
    ("No path: say nothing", "if"),
    ("Check mail and calendar in parallel", "parallel"),
])
def test_explicit_flow_wording_is_recognised(text, kind):
    assert kind in schedule_steps.asked_flow(text)


@pytest.mark.parametrize("text", [
    "Every day at the same time, summarise my email",
    "If there are no meetings, say so",
    "For each meeting that has a transcript, save the VTT",
    "Reply yes: to nothing, just list the paths to the files",
    "List the repos with no branch protection",
    "Report builds that have no path filter",
])
def test_ordinary_wording_is_not_a_flow(text):
    assert schedule_steps.asked_flow(text) == set()


def test_a_plain_chain_with_no_skill_anywhere_goes_in_the_prompt_instead():
    # It would run as a flat job, which works skills out from the text; the card said "no skill".
    with pytest.raises(schedule_steps.StepsError, match="`prompt`"):
        schedule_steps.check([{"type": "step", "instruction": "Read my unread email."}])
