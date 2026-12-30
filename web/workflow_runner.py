"""Graph executor for branching workflows (If / Parallel / Merge).

Pure asyncio: the caller supplies the functions that talk to the LLM, so this
module has no I/O of its own and is tested with fakes.

A node runs when every connection into it has been settled and at least one is
live. A connection is live when its source finished (and, for If, when the answer
matches its Yes/No handle), dead when the source was skipped or the other branch
was taken, and failed when the source failed or was blocked by a failure. A failed
connection stops everything downstream; siblings already running finish.
"""

from __future__ import annotations

import asyncio
import heapq
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from workflow_compiler import run_edges

DEFAULT_MAX_PARALLEL = 3
DEFAULT_NODE_TIMEOUT = 600.0
DEFAULT_RUN_TIMEOUT = 1800.0
JUDGE_CONTEXT_MAX = 8000

# Skills that drive Office through COM (same set as shared._COM_SKILL_IDS).
OFFICE_SKILLS = frozenset({"excel", "docx", "ppt"})


@dataclass
class PlanNode:
    id: str
    type: str  # trigger | skill | if | parallel | merge | output
    data: dict
    rank: int
    skill_id: str = ""
    instruction: str = ""
    question: str = ""


@dataclass
class Edge:
    src: str
    dst: str
    handle: str  # out | yes | no
    status: str | None = None  # None (open) | live | dead | failed


@dataclass
class Plan:
    nodes: dict[str, PlanNode]
    trigger_id: str
    in_edges: dict[str, list[Edge]]
    out_edges: dict[str, list[Edge]]
    memory_enabled: bool = False


@dataclass
class RunResult:
    status: str  # ok | failed | cancelled | timeout
    text: str = ""
    outputs: dict[str, str] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


StepFn = Callable[[PlanNode, str, str], Awaitable[str]]
JudgeFn = Callable[..., Awaitable[str]]
MemoryFn = Callable[[PlanNode, str], Awaitable[str]]


def build_plan(graph: dict) -> Plan:
    """Turn a validated graph into a Plan. Notes and memory are not part of it."""
    nodes_raw = [n for n in graph["nodes"] if isinstance(n, dict)]
    by_id = {n["id"]: n for n in nodes_raw}
    nodes: dict[str, PlanNode] = {}
    memory_enabled = False
    trigger_id = ""
    for rank, n in enumerate(nodes_raw):
        t = n.get("type") or ""
        data = n.get("data") if isinstance(n.get("data"), dict) else {}
        if t == "memory":
            memory_enabled = bool(data.get("enabled", True))
            continue
        if t == "note":
            continue
        if t == "step":
            t = "skill"
        pn = PlanNode(id=n["id"], type=t, data=data, rank=rank)
        if t == "skill":
            pn.skill_id = data.get("id", "") or ""
            pn.instruction = data.get("instruction", "") or ""
        elif t == "if":
            pn.question = (data.get("question") or "").strip()
        elif t == "trigger" and not trigger_id:
            trigger_id = n["id"]
        nodes[n["id"]] = pn

    in_edges: dict[str, list[Edge]] = {nid: [] for nid in nodes}
    out_edges: dict[str, list[Edge]] = {nid: [] for nid in nodes}
    for e in run_edges(by_id, graph.get("edges") or []):
        if e["source"] not in nodes or e["target"] not in nodes:
            continue
        src_type = nodes[e["source"]].type
        handle = e.get("sourceHandle") or ("" if src_type == "if" else "out")
        edge = Edge(e["source"], e["target"], handle)
        in_edges[edge.dst].append(edge)
        out_edges[edge.src].append(edge)
    return Plan(nodes, trigger_id, in_edges, out_edges, memory_enabled)


def topo_order(plan: Plan) -> list[str]:
    """Node ids in dependency order; ties broken by position in the saved node list."""
    indeg = {nid: len(plan.in_edges[nid]) for nid in plan.nodes}
    heap = [(plan.nodes[nid].rank, nid) for nid, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        _, nid = heapq.heappop(heap)
        order.append(nid)
        for e in plan.out_edges[nid]:
            indeg[e.dst] -= 1
            if indeg[e.dst] == 0:
                heapq.heappush(heap, (plan.nodes[e.dst].rank, e.dst))
    return order


def exclusive_kinds(node: PlanNode) -> frozenset[str]:
    """Process-wide resources a step needs alone: the shared browser and Office COM.

    A step with no skill picked may use any tool, so it holds both.
    """
    if node.type != "skill":
        return frozenset()
    if not node.skill_id:
        return frozenset({"browser", "office"})
    if node.skill_id == "browser":
        return frozenset({"browser"})
    if node.skill_id in OFFICE_SKILLS:
        return frozenset({"office"})
    return frozenset()


_WORD = re.compile(r"[a-z]+")


def parse_yes_no(text: str) -> str | None:
    """'yes' or 'no' from a judge's reply, or None when it is not clear."""
    first_line = (text or "").strip().lower().splitlines()[0:1]
    if not first_line:
        return None
    words = _WORD.findall(first_line[0])
    if not words or words[0] not in ("yes", "no"):
        return None
    other = "no" if words[0] == "yes" else "yes"
    return None if other in words else words[0]


async def run_plan(
    plan: Plan,
    *,
    step_fn: StepFn,
    judge_fn: JudgeFn,
    memory_fn: MemoryFn | None = None,
    max_parallel: int = DEFAULT_MAX_PARALLEL,
    node_timeout: float = DEFAULT_NODE_TIMEOUT,
    run_timeout: float = DEFAULT_RUN_TIMEOUT,
    cancel_event: asyncio.Event | None = None,
    kinds_fn: Callable[[PlanNode], frozenset[str]] = exclusive_kinds,
    on_state: Callable[[str, str, str | None], None] | None = None,
) -> RunResult:
    """Execute the plan. Never raises for a node failure; see RunResult.status.

    on_state(node_id, state, detail) is called as a node starts running and when it
    settles (done | failed | blocked | skipped). detail is the If answer for a done
    If node and the error text for a failed one. A callback error never stops the run.
    """
    for edges in plan.out_edges.values():
        for e in edges:
            e.status = None
    order = topo_order(plan)
    rank = {nid: i for i, nid in enumerate(order)}
    states: dict[str, str] = {nid: "pending" for nid in plan.nodes}
    outputs: dict[str, str] = {}
    errors: dict[str, str] = {}
    slots = asyncio.Semaphore(max(1, max_parallel))
    locks = {"browser": asyncio.Lock(), "office": asyncio.Lock()}
    running: dict[asyncio.Task, str] = {}
    cancelled = False

    def gather_inputs(nid: str) -> str:
        live = sorted((e for e in plan.in_edges[nid] if e.status == "live"), key=lambda e: rank[e.src])
        parts = [outputs.get(e.src, "") for e in live]
        return "\n\n".join(p for p in parts if p)

    def emit(nid: str, state: str, detail: str | None = None) -> None:
        if on_state is None:
            return
        try:
            on_state(nid, state, detail)
        except Exception:
            pass

    def settle(nid: str, status: str, answer: str | None = None) -> None:
        """Mark a node's final state and resolve every connection leaving it."""
        states[nid] = status
        emit(nid, status, answer if answer is not None else errors.get(nid))
        for e in plan.out_edges[nid]:
            if status == "done":
                e.status = "live" if answer is None or e.handle == answer else "dead"
            elif status == "failed" or status == "blocked":
                e.status = "failed"
            else:
                e.status = "dead"

    async def execute(nid: str) -> None:
        node = plan.nodes[nid]
        text = gather_inputs(nid)
        if node.type == "skill":
            kinds = sorted(kinds_fn(node))
            for k in kinds:
                await locks[k].acquire()
            try:
                async with slots:
                    memory = ""
                    if plan.memory_enabled and memory_fn is not None:
                        try:
                            memory = await memory_fn(node, text) or ""
                        except Exception:
                            memory = ""
                    outputs[nid] = await asyncio.wait_for(step_fn(node, text, memory), node_timeout)
            finally:
                for k in reversed(kinds):
                    locks[k].release()
            settle(nid, "done")
        elif node.type == "if":
            async with slots:
                context = text[:JUDGE_CONTEXT_MAX]
                answer = parse_yes_no(await asyncio.wait_for(judge_fn(node.question, context), node_timeout))
                if answer is None:
                    answer = parse_yes_no(
                        await asyncio.wait_for(judge_fn(node.question, context, strict=True), node_timeout)
                    )
            if answer is None:
                raise ValueError("The If question did not get a clear Yes or No answer.")
            outputs[nid] = text
            settle(nid, "done", answer)
        else:  # trigger, parallel, merge, output
            outputs[nid] = text
            settle(nid, "done")

    async def guarded(nid: str) -> None:
        try:
            await execute(nid)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            errors[nid] = "Timed out."
            settle(nid, "failed")
        except Exception as exc:  # a failed step must not take siblings down
            errors[nid] = str(exc) or exc.__class__.__name__
            settle(nid, "failed")

    def launch_ready() -> None:
        progressed = True
        while progressed:
            progressed = False
            for nid in order:
                if states[nid] != "pending":
                    continue
                ins = plan.in_edges[nid]
                if any(e.status is None for e in ins):
                    continue
                if ins and any(e.status == "failed" for e in ins):
                    settle(nid, "blocked")
                    progressed = True
                elif ins and not any(e.status == "live" for e in ins):
                    settle(nid, "skipped")
                    progressed = True
                else:
                    states[nid] = "running"
                    emit(nid, "running")
                    running[asyncio.ensure_future(guarded(nid))] = nid

    async def drive() -> None:
        nonlocal cancelled
        cancel_task = asyncio.ensure_future(cancel_event.wait()) if cancel_event else None
        try:
            while True:
                launch_ready()
                if not running:
                    return
                waiting = set(running) | ({cancel_task} if cancel_task else set())
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if cancel_task is not None and cancel_task in done:
                    cancelled = True
                    return
                for t in done:
                    running.pop(t, None)
        finally:
            if cancel_task is not None:
                cancel_task.cancel()
            pending = list(running)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    timed_out = False
    try:
        await asyncio.wait_for(drive(), run_timeout)
    except asyncio.TimeoutError:
        timed_out = True

    for nid, st in states.items():
        if st in ("pending", "running"):
            states[nid] = "cancelled" if (cancelled or timed_out) and st == "running" else "skipped"

    if timed_out:
        status = "timeout"
    elif cancelled:
        status = "cancelled"
    elif errors:
        status = "failed"
    else:
        status = "ok"

    def consumed(nid: str) -> bool:
        return any(e.status == "live" and states.get(e.dst) == "done" for e in plan.out_edges[nid])

    contributors = [
        nid for nid in order
        if states[nid] == "done" and plan.nodes[nid].type != "trigger" and not consumed(nid) and outputs.get(nid)
    ]
    text = "\n\n".join(outputs[nid] for nid in contributors)
    return RunResult(status=status, text=text, outputs=outputs, states=states, errors=errors)
