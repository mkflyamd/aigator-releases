"""Runs a saved branching workflow: workflow_runner on top of the app's agent loop.

The app passes in two functions it owns: `bg_run_fn` (the background agent run, used
for every step) and `judge_call` (a no-tools Yes/No call, used for If). Everything else
here is plumbing: build the prompt for a step, record per-node rows, and stream the
final answer back to the task queue in the format it already reads.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable

import run_outcome
import scheduler as sched
import task_approvals
from workflow_compiler import node_tool_skills
from workflow_runner import (
    OFFICE_SKILLS,
    PlanNode,
    build_plan,
    exclusive_kinds,
    run_plan,
)

_log = logging.getLogger(__name__)

MEMORY_MAX = 3000
UPSTREAM_MAX = 12000
RESULT_STORE_MAX = 20000

BgRunFn = Callable[..., AsyncIterator[str]]
JudgeCall = Callable[..., Awaitable[str]]


@dataclass
class Collected:
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    exhausted: int | None = None
    failure: str | None = None


async def collect_final_text(chunks, on_signal: Callable[[str], None] | None = None) -> Collected:
    """Read an agent-run stream down to its final answer.

    Same rules as task_queue._run_task: a finished tool round discards what was
    streamed so far (narration and raw tool data), so only post-tool text is kept.
    Pane and draft chunks are handed to on_signal untouched.
    """
    parts: list[str] = []
    out = Collected()
    async for chunk in chunks:
        if not chunk.startswith("data: ") or chunk.startswith("data: [DONE]"):
            continue
        try:
            msg = json.loads(chunk[6:])
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("phase") == "tool_round":
            parts = []
        out.failure = out.failure or run_outcome.stream_failure(msg)
        if msg.get("exhausted"):
            out.exhausted = msg.get("iterations") or 0
        if "token" in msg:
            parts.append(msg["token"])
        if "text" in msg:
            parts.append(msg["text"])
        if "usage" in msg:
            out.input_tokens = msg["usage"].get("input_tokens", 0)
            out.output_tokens = msg["usage"].get("output_tokens", 0)
        if on_signal is not None and ("pane" in msg or "draft" in msg):
            on_signal(chunk)
    out.text = "".join(parts)
    return out


async def collect_judge_reply(chunks) -> str:
    """The If step's answer; a failed call must not be read as Yes or No."""
    collected = await collect_final_text(chunks)
    if collected.failure:
        raise RuntimeError(collected.failure)
    return collected.text


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def step_task(node: PlanNode) -> str:
    sid, instr = node.skill_id, node.instruction
    if not sid:
        return instr
    return f"Use {sid} to: {instr}" if instr else f"Run the {sid} skill"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n... (truncated)"


def build_step_prompt(node: PlanNode, upstream: str, memory: str, pins_prefix: str) -> str:
    prompt = step_task(node)
    if upstream:
        prompt += "\n\nResults of earlier steps:\n" + _truncate(upstream, UPSTREAM_MAX)
    if memory:
        prompt = _truncate(memory, MEMORY_MAX) + "\n" + prompt
    return pins_prefix + prompt


def step_skills(node: PlanNode, pin_skills: list[str]) -> list[str]:
    skills = [node.skill_id] if node.skill_id else []
    if node.skill_id:
        from routes.chat import _is_gated_runner, _skill_requires

        # What the skill's own steps need, as a flat schedule gets; a runner is only ever chosen, never implied.
        skills += [d for d in _skill_requires(node.skill_id) if d not in skills and not _is_gated_runner(d)]
    for sid in (*node_tool_skills(node.data), *pin_skills):
        if sid not in skills:
            skills.append(sid)
    if "browser" not in skills and sched.wants_browser(step_task(node)):
        skills.append("browser")
    return skills


def node_label(node: PlanNode) -> str:
    label = (node.data.get("label") or "").strip()
    if label:
        return label
    if node.type == "if":
        return node.question[:80] or "If"
    if node.type == "skill":
        return node.skill_id or "Step"
    return node.type.title()


APPROVAL_WAIT = (
    "Waiting for your approval. The steps that depend on this one did not run, "
    "and approving will not start them."
)


def failure_message(plan, result) -> str:
    if result.status == "timeout":
        head = "The workflow ran out of time."
    else:
        failed = [
            f'"{node_label(plan.nodes[nid])}"{":" if err == APPROVAL_WAIT else " failed:"} {err}'
            for nid, err in result.errors.items()
            if nid in plan.nodes
        ]
        head = "The workflow stopped. " + "; ".join(failed)
    if result.text:
        head += "\n\nResults so far:\n" + result.text
    return head


async def _close_running(running: set[str], record) -> None:
    """A cancelled run leaves no node showing as still running."""
    for nid in list(running):
        await record(nid, "failed", "Cancelled before it finished.", {})


def make_graph_run_fn(bg_run_fn: BgRunFn, judge_call: JudgeCall):
    """Build graph_run_fn(job_id, task_id, model=None): an async generator of task-queue chunks."""

    async def graph_run_fn(job_id: str, task_id: str, model: str | None = None):
        job = await sched.get_graph_job(job_id)
        if job is None or not job["graph"]:
            raise RuntimeError("This workflow no longer exists.")
        mode, reason = sched.run_mode(job["graph"])
        if mode != "graph":
            raise RuntimeError(reason or "This workflow does not run as a graph.")
        plan = build_plan(json.loads(job["graph"]))

        pins_prefix, pin_skills = "", []
        if job["tab_context_id"]:
            try:
                pins_prefix, pin_skills = sched._render_pins_block(job["tab_context_id"])
            except Exception:
                _log.exception("[workflow] pin lookup failed for job %s", job_id)

        memory_box: list[str] = []
        memory_lock = asyncio.Lock()

        async def memory_fn(node: PlanNode, text: str) -> str:
            async with memory_lock:
                if not memory_box:
                    ctx = ""
                    try:
                        from graphiti_memory import get_memory_engine

                        engine = get_memory_engine()
                        engine.toggle(True)
                        ctx = await engine.retrieve_context(job["prompt"], job_id=job_id) or ""
                    except Exception:
                        _log.exception("[workflow] memory retrieve failed for job %s", job_id)
                    memory_box.append(ctx)
            return memory_box[0]

        try:
            await sched.delete_run_nodes([task_id])
        except Exception:
            _log.exception("[workflow] could not clear old node rows of run %s", task_id)

        queue: asyncio.Queue = asyncio.Queue()
        stats: dict[str, Collected] = {}
        texts: dict[str, str] = {}
        running: set[str] = set()
        waiting: dict[str, str] = {}  # node id -> why it needs the user (not a failure)
        questions: list[str] = []  # kept apart: a step can save an approval and ask as well

        async def step_fn(node: PlanNode, upstream: str, memory: str) -> str:
            texts[node.id] = await run_step(node, upstream, memory)
            return texts[node.id]

        async def run_step(node: PlanNode, upstream: str, memory: str) -> str:
            if not step_task(node):
                return upstream
            saved: list[str] = []
            refused: dict[str, str] = {}
            run_refused = run_outcome.refused_in_run.get()
            run_saved = task_approvals.saved_in_step.get()
            token = task_approvals.saved_in_step.set(saved)
            refused_token = run_outcome.refused_in_run.set(refused)
            skills = step_skills(node, pin_skills)
            # Approved from chat as "no skill": the run must not work some out from the text.
            pinned = {"infer_skills": False} if not skills and node.data.get("skill_free") else {}
            try:
                collected = await collect_final_text(
                    bg_run_fn(
                        build_step_prompt(node, upstream, memory, pins_prefix),
                        skills=skills,
                        model=model,
                        **pinned,
                    ),
                    on_signal=lambda chunk: queue.put_nowait(("chunk", chunk)),
                )
            finally:
                task_approvals.saved_in_step.reset(token)
                run_outcome.refused_in_run.reset(refused_token)
                if run_refused is not None:
                    run_refused.update(refused)
                if run_saved is not None:
                    run_saved.extend(saved)
            stats[node.id] = collected
            if collected.exhausted is not None:
                raise RuntimeError(f"Stopped at the {collected.exhausted}-step limit before finishing.")
            if collected.failure:
                raise RuntimeError(collected.failure)
            question = run_outcome.question_in(collected.text)
            if question:
                questions.append(question)
            if saved:
                waiting[node.id] = run_outcome.APPROVAL_WAITING
                raise RuntimeError(APPROVAL_WAIT)
            if question:
                waiting[node.id] = question
                raise RuntimeError(collected.text.strip().splitlines()[0])
            return collected.text

        async def judge_fn(question: str, context: str, strict: bool = False) -> str:
            return await judge_call(question, context, strict=strict, model=model)

        def kinds_fn(node: PlanNode) -> frozenset[str]:
            kinds = set(exclusive_kinds(node))
            if node.type == "skill":
                skills = step_skills(node, pin_skills)
                if "browser" in skills:
                    kinds.add("browser")
                if OFFICE_SKILLS.intersection(skills):
                    kinds.add("office")
            return frozenset(kinds)

        def on_state(nid: str, state: str, detail: str | None) -> None:
            queue.put_nowait(("state", nid, state, detail))

        async def record(nid: str, state: str, detail: str | None, outputs: dict[str, str]) -> None:
            node = plan.nodes[nid]
            got = stats.get(nid)
            if state == "running":
                running.add(nid)
            else:
                running.discard(nid)
            result = None
            if state == "done":
                if node.type == "if":
                    result = f"Answer: {detail.title()}" if detail else None
                elif node.type == "skill" and outputs.get(nid):
                    result = outputs[nid][:RESULT_STORE_MAX]
            try:
                await sched.record_run_node(
                    task_id,
                    nid,
                    label=node_label(node),
                    status=state,
                    result=result,
                    error=detail if state in ("failed", "blocked") else None,
                    input_tokens=got.input_tokens if got else 0,
                    output_tokens=got.output_tokens if got else 0,
                )
            except Exception:
                _log.exception("[workflow] could not record node %s of run %s", nid, task_id)

        runner = asyncio.ensure_future(
            run_plan(
                plan,
                step_fn=step_fn,
                judge_fn=judge_fn,
                memory_fn=memory_fn,
                kinds_fn=kinds_fn,
                on_state=on_state,
            )
        )
        runner.add_done_callback(lambda _t: queue.put_nowait(("end",)))
        try:
            while True:
                item = await queue.get()
                if item[0] == "chunk":
                    yield item[1]
                elif item[0] == "state":
                    await record(item[1], item[2], item[3], texts)
                else:
                    break
            result = runner.result()
        finally:
            if not runner.done():
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                await asyncio.shield(_close_running(running, record))

        # Nodes that never reported (cancelled or swept at the end) get their final state.
        for nid, state in result.states.items():
            await record(nid, state, result.errors.get(nid), result.outputs)

        if result.status != "ok":
            message = failure_message(plan, result)
            if result.status == "timeout":
                raise run_outcome.RunFailed(message, "The workflow ran out of time.")
            failed = [nid for nid in result.errors if nid not in waiting and nid in plan.nodes]
            if failed:
                first = failed[0]
                raise run_outcome.RunFailed(
                    message, run_outcome.short(f'"{node_label(plan.nodes[first])}" failed: {result.errors[first]}')
                )
            if waiting:
                asks = list(waiting.values())
                approval = run_outcome.APPROVAL_WAITING if run_outcome.APPROVAL_WAITING in asks else None
                refused = (run_outcome.refused_in_run.get() or {}).values()
                other = next(iter(questions), None) or next(iter(refused), None)
                raise run_outcome.NeedsYou(message, approval or other, later=other if approval else None)
            raise RuntimeError(message)
        yield _sse({"phase": "final"})
        yield _sse({"token": result.text or "The workflow finished with nothing to report."})
        yield _sse(
            {
                "usage": {
                    "input_tokens": sum(c.input_tokens for c in stats.values()),
                    "output_tokens": sum(c.output_tokens for c in stats.values()),
                }
            }
        )

    return graph_run_fn
