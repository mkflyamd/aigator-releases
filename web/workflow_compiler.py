"""React Flow node graph → scheduler.add_job() kwargs.

Input shape (from @xyflow/react):
  {"nodes": [...], "edges": [...]}

Output shape:
  {"name": ..., "prompt": ..., "trigger_type": ..., "trigger_args": ...,
   "skills": [...], "memory_enabled": ..., "end_date": ..., "model": ...}
"""

from __future__ import annotations

import copy
import json

TRIGGER_TYPES = frozenset({"cron", "interval", "date"})

# Saved-format version. A graph says which reader it needs with `min_reader`;
# a build that reads less than that treats the graph as foreign (never edits,
# never runs it). Plain linear graphs write min_reader 1 so a rollback build
# still opens them.
MAX_READER = 2
WRITE_VERSION = 2
MAX_NODES = 40
QUESTION_MAX = 500

FLOW_TYPES = frozenset({"if", "parallel", "merge"})
# `skill` is the stored name of a step; `step` is read as the same thing.
KNOWN_TYPES = frozenset({"trigger", "skill", "step", "memory", "output", "note"}) | FLOW_TYPES
# Not part of the run graph: notes are comments, memory is a graph-level flag.
SIDE_TYPES = frozenset({"note", "memory"})


def graph_min_reader(graph: dict) -> int:
    try:
        return int(graph.get("min_reader") or 1)
    except (TypeError, ValueError):
        return 1


def flow_enabled() -> bool:
    """If / Parallel / Merge are on; config.json `workflow_flow_nodes: false` switches them off."""
    from config import _read_config_file

    return _read_config_file().get("workflow_flow_nodes") is not False


def is_foreign(graph: dict | None) -> bool:
    """True when the graph needs a newer reader than this build."""
    return isinstance(graph, dict) and graph_min_reader(graph) > MAX_READER


def needs_executor(graph: dict | None) -> bool:
    """True when the graph branches, so it cannot run as one flat prompt."""
    if not isinstance(graph, dict):
        return False
    nodes = graph.get("nodes")
    return isinstance(nodes, list) and any(
        isinstance(n, dict) and n.get("type") in FLOW_TYPES for n in nodes
    )


def _uses_v2_wiring(graph: dict) -> bool:
    if needs_executor(graph):
        return True
    edges = graph.get("edges")
    return isinstance(edges, list) and any(
        isinstance(e, dict)
        and (e.get("sourceHandle") not in (None, "out") or e.get("targetHandle") not in (None, "in"))
        for e in edges
    )


def stamp_graph(graph: dict) -> dict:
    """Write the format markers a graph needs. A plain linear graph is returned as is."""
    if _uses_v2_wiring(graph):
        return {**graph, "version": WRITE_VERSION, "min_reader": 2}
    return graph


def migrate_v1(graph: dict) -> dict:
    """Return a copy of a v1 graph with real edge objects (ids and handles) and version markers.

    Positions and every unknown key are kept. A graph already at version 2 or
    higher comes back as an unchanged copy.
    """
    out = copy.deepcopy(graph)
    try:
        version = int(out.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version >= 2:
        return out
    edges = out.get("edges")
    if isinstance(edges, list):
        for i, e in enumerate(edges):
            if isinstance(e, dict):
                e.setdefault("id", f"e{i}")
                e.setdefault("sourceHandle", "out")
                e.setdefault("targetHandle", "in")
    out["version"] = WRITE_VERSION
    out["min_reader"] = graph_min_reader(out)
    return out


def run_edges(by_id: dict[str, dict], edges_raw: list[dict]) -> list[dict]:
    """Edges of the run graph: notes and the memory node are contracted out.

    A chain that passes through memory (a -> memory -> b) becomes a -> b, which is
    how the flat compiler has always walked it.
    """
    edges = [dict(e) for e in edges_raw]
    for mid in [nid for nid, n in by_id.items() if isinstance(n.get("type"), str) and n["type"] in SIDE_TYPES]:
        ins = [e for e in edges if e["target"] == mid]
        outs = [e for e in edges if e["source"] == mid]
        edges = [e for e in edges if e["target"] != mid and e["source"] != mid]
        for i in ins:
            for o in outs:
                if i["source"] != o["target"]:
                    edges.append({
                        "source": i["source"], "target": o["target"],
                        "sourceHandle": i.get("sourceHandle"), "targetHandle": o.get("targetHandle"),
                    })
    return edges


def _issue(code: str, message: str, node_id: str | None = None) -> dict:
    return {"code": code, "node_id": node_id, "message": message}


def validate_graph(graph: dict | str, *, flow_enabled: bool = True) -> list[dict]:
    """Structural problems in a saved graph, as [{code, node_id, message}]. Empty means runnable.

    Pure: no I/O. Notes and the memory node are not part of the run graph (see run_edges).
    """
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError:
            return [_issue("malformed", "The workflow could not be read.")]
    if not isinstance(graph, dict):
        return [_issue("malformed", "The workflow could not be read.")]
    if is_foreign(graph):
        return [_issue("newer_format", "Made in a newer version of AI Gator.")]

    nodes_raw = graph.get("nodes")
    edges_raw = graph.get("edges", [])
    if not isinstance(nodes_raw, list) or not nodes_raw or not isinstance(edges_raw, list):
        return [_issue("malformed", "The workflow has no steps.")]
    by_id: dict[str, dict] = {}
    for n in nodes_raw:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str) or not n["id"] or n["id"] in by_id:
            return [_issue("malformed", "A step in the workflow could not be read.")]
        by_id[n["id"]] = n
    for e in edges_raw:
        if (
            not isinstance(e, dict)
            or not isinstance(e.get("source"), str)
            or not isinstance(e.get("target"), str)
            or e["source"] not in by_id
            or e["target"] not in by_id
        ):
            return [_issue("malformed", "A connection in the workflow could not be read.")]

    issues: list[dict] = []
    seen: set[tuple[str, str | None]] = set()

    def add(code: str, message: str, node_id: str | None = None) -> None:
        if (code, node_id) not in seen:
            seen.add((code, node_id))
            issues.append(_issue(code, message, node_id))

    def ntype(nid: str) -> str:
        t = by_id[nid].get("type")
        return t if isinstance(t, str) else ""

    run_ids = [nid for nid in by_id if ntype(nid) not in SIDE_TYPES]
    run_set = set(run_ids)
    if len(run_ids) > MAX_NODES:
        add("too_many_nodes", f"A workflow can have up to {MAX_NODES} steps.")

    for nid in run_ids:
        t = ntype(nid)
        data = by_id[nid].get("data")
        data = data if isinstance(data, dict) else {}
        if t not in KNOWN_TYPES:
            add("unsupported_step", "This step type is not supported.", nid)
        if t in FLOW_TYPES and not flow_enabled:
            add("flow_disabled", "If, Parallel and Merge are not available yet.", nid)
        if t == "if":
            q = data.get("question")
            q = q.strip() if isinstance(q, str) else ""
            if not q:
                add("empty_question", "Ask a question for this If step.", nid)
            elif len(q) > QUESTION_MAX:
                add("question_too_long", f"The question can be up to {QUESTION_MAX} characters.", nid)
        if t == "merge" and data.get("mode") not in (None, "all"):
            add("unsupported_step", "This Merge mode is not supported.", nid)

    triggers = [nid for nid in run_ids if ntype(nid) == "trigger"]
    if not triggers:
        add("no_trigger", "The workflow needs a trigger.")
    elif len(triggers) > 1:
        add("multiple_triggers", "A workflow has one trigger.", triggers[1])

    incoming: dict[str, list[dict]] = {nid: [] for nid in run_ids}
    outgoing: dict[str, list[dict]] = {nid: [] for nid in run_ids}
    for e in run_edges(by_id, edges_raw):
        src, dst = e["source"], e["target"]
        if src not in run_set or dst not in run_set:
            continue
        sh = e.get("sourceHandle") or ("" if ntype(src) == "if" else "out")
        th = e.get("targetHandle") or "in"
        if ntype(src) == "output":
            add("second_exit", "Output is the last step.", src)
        elif sh not in ({"yes", "no"} if ntype(src) == "if" else {"out"}):
            add("unsupported_step", "This connection is not supported.", src)
        if th != "in":
            add("unsupported_step", "This connection is not supported.", dst)
        incoming[dst].append({"source": src, "handle": sh})
        outgoing[src].append({"target": dst, "handle": sh})

    for nid in run_ids:
        t = ntype(nid)
        ins, outs = incoming[nid], outgoing[nid]
        if t == "trigger":
            if ins:
                add("second_entry", "The trigger has nothing before it.", nid)
        elif t not in ("merge", "output") and len(ins) > 1:
            add("second_entry", "A step can follow one step. Add a Merge step to join paths.", nid)
        if t == "if":
            for h in ("yes", "no"):
                n_h = sum(1 for o in outs if o["handle"] == h)
                if n_h == 0:
                    add("if_missing_branch", "Connect both Yes and No.", nid)
                elif n_h > 1:
                    add("second_exit", "A branch can lead to one next step. Add a Parallel step to split.", nid)
        elif t not in ("parallel", "output") and len(outs) > 1:
            add("second_exit", "A step can lead to one next step. Add a Parallel step to split.", nid)

    # Cycle check (Kahn): whatever cannot be peeled off sits on or behind a cycle.
    indeg = {nid: len(incoming[nid]) for nid in run_ids}
    queue = [nid for nid in run_ids if indeg[nid] == 0]
    peeled = 0
    while queue:
        cur = queue.pop()
        peeled += 1
        for o in outgoing[cur]:
            indeg[o["target"]] -= 1
            if indeg[o["target"]] == 0:
                queue.append(o["target"])
    if peeled < len(run_ids):
        stuck = next(nid for nid in run_ids if indeg[nid] > 0)
        add("loop", "That would loop back to an earlier step.", stuck)

    if len(triggers) == 1:
        reached = {triggers[0]}
        stack = [triggers[0]]
        while stack:
            for o in outgoing[stack.pop()]:
                if o["target"] not in reached:
                    reached.add(o["target"])
                    stack.append(o["target"])
        for nid in run_ids:
            if nid not in reached:
                add("not_connected", "Not connected.", nid)

    outputs = [nid for nid in run_ids if ntype(nid) == "output"]
    if outputs:
        reaches = set(outputs)
        stack = list(outputs)
        while stack:
            for i in incoming[stack.pop()]:
                if i["source"] not in reaches:
                    reaches.add(i["source"])
                    stack.append(i["source"])
        for nid in run_ids:
            if nid not in reaches and ntype(nid) != "trigger":
                add("no_exit", "Does not lead anywhere.", nid)
    else:
        for nid in run_ids:
            if ntype(nid) in ("if", "parallel") and not outgoing[nid]:
                add("no_exit", "Does not lead anywhere.", nid)

    return issues


def _job_kwargs(name: str, prompt: str, trigger: dict, skills: list[str], memory_enabled: bool) -> dict:
    trigger_type = trigger.get("type") or "interval"
    if trigger_type not in TRIGGER_TYPES:
        trigger_type = "interval"

    trigger_args = _build_trigger_args(trigger, trigger_type)
    end_date = trigger.get("end_date") or None

    return {
        "name": name,
        "prompt": prompt,
        "trigger_type": trigger_type,
        "trigger_args": trigger_args,
        "skills": skills,
        "memory_enabled": memory_enabled,
        "end_date": end_date,
        # Per-job model pin lives on the trigger node (empty → active model).
        # "" is meaningful for update_job: it clears a previous pin.
        "model": (trigger.get("model") or "").strip(),
    }


def node_tool_skills(data: dict) -> list[str]:
    """Tools a step carries without being one skill's step (a chat job with several skills)."""
    extra = data.get("skills")
    return [s for s in extra if isinstance(s, str) and s] if isinstance(extra, list) else []


def _compile_branching(graph: dict) -> dict:
    """Job kwargs for a graph that needs the runner.

    The prompt is only a flat, safe-to-read description (the task title, and what an
    older build would show); the runner executes the graph itself.
    """
    from workflow_runner import build_plan, topo_order

    plan = build_plan(graph)
    trigger = plan.nodes[plan.trigger_id].data
    name = trigger.get("label", "Workflow")
    skills: list[str] = []
    lines = [f"Execute this workflow: {name}", "", "Steps:"]
    n = 0
    for nid in topo_order(plan):
        node = plan.nodes[nid]
        if node.type != "skill":
            continue
        sid, instr = node.skill_id, node.instruction
        for tool in (sid, *node_tool_skills(node.data)):
            if tool and tool not in skills:
                skills.append(tool)
        text = instr if not sid else f"Use {sid} to: {instr}" if instr else f"Run the {sid} skill"
        if text:
            n += 1
            lines.append(f"{n}. {text}")
    return _job_kwargs(name, "\n".join(lines), trigger, skills, plan.memory_enabled)


def compile_workflow(graph: dict | str, *, flow_enabled: bool = True) -> dict | None:
    """Compile a React Flow node graph into scheduler.add_job() kwargs.

    Returns None on invalid input, or a dict with keys:
      name, prompt, trigger_type, trigger_args, skills, memory_enabled, end_date, model
    """
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError:
            return None
    if not isinstance(graph, dict) or validate_graph(graph, flow_enabled=flow_enabled):
        return None
    if needs_executor(graph):
        return _compile_branching(graph)

    nodes_raw: list[dict] = graph.get("nodes", [])
    edges_raw: list[dict] = graph.get("edges", [])

    if not nodes_raw:
        return None

    nodes: dict[str, dict] = {n["id"]: n for n in nodes_raw}
    edges: dict[str, str] = {}  # target → source, on the run graph (notes and memory contracted out)

    for e in run_edges(nodes, edges_raw):
        edges[e["target"]] = e["source"]

    # Find the trigger node — must have no incoming edge AND type "trigger"
    trigger_id = None
    for nid in nodes:
        if nid not in edges and nodes[nid].get("type") == "trigger":
            trigger_id = nid
            break

    if trigger_id is None:
        return None

    trigger = nodes[trigger_id].get("data", {})

    # Walk the DAG from trigger, following edges
    path: list[str] = []
    skills: list[str] = []
    skill_prompts: list[str] = []
    memory_enabled = False
    for n in nodes_raw:
        if n.get("type") == "memory":
            d = n.get("data")
            memory_enabled = bool(d.get("enabled", True)) if isinstance(d, dict) else True
    name = trigger.get("label", "Workflow")
    output_format = "motlab"

    current = trigger_id
    while current:
        node = nodes[current]
        ntype = node.get("type", "")
        ndata = node.get("data", {})

        if ntype == "trigger":
            pass  # already captured
        elif ntype == "skill":
            sid = ndata.get("id", "")
            instr = ndata.get("instruction", "")
            if sid:
                skills.append(sid)
            skills.extend(s for s in node_tool_skills(ndata) if s not in skills)
            if instr:
                # A skill node with no id is a prompt holder (from chat-job
                # synthesis) — keep its text verbatim so the job's prompt
                # survives the first builder save.
                skill_prompts.append(instr if not sid else f"Use {sid} to: {instr}")
            elif sid:
                skill_prompts.append(f"Run the {sid} skill")
        elif ntype == "output":
            output_format = ndata.get("format", "motlab")
            skill_prompts.append(
                f"Render all results using the {output_format} output format"
            )

        # Find next node (target whose source is `current`)
        next_node = None
        for tgt, src in edges.items():
            if src == current:
                next_node = tgt
                break
        current = next_node

    # Build prompt from linearized steps
    lines = [f"Execute this workflow: {name}", "", "Steps:"]
    for i, sp in enumerate(skill_prompts, 1):
        lines.append(f"{i}. {sp}")

    prompt = "\n".join(lines)

    return _job_kwargs(name, prompt, trigger, skills, memory_enabled)


def workflow_graph_from_job(job: dict) -> dict | None:
    """Reconstruct a builder graph from a job row that has no saved graph.

    Chat-created schedules (schedule_task) and jobs predating graph
    persistence store only text — name, prompt, trigger, skills, memory.
    This synthesizes the equivalent linear graph (trigger → skills → memory)
    so every workflow can be opened and edited in the builder; the first
    save turns the synthesis into a real persisted graph. The job's full
    prompt becomes the first skill node's instruction so nothing is lost.

    Expects a get_job()-style dict (trigger_args parsed to a dict; graph
    and skills may be raw values — handled defensively).
    """
    import json as _json

    trigger_type = job.get("trigger_type") or "interval"
    if trigger_type not in TRIGGER_TYPES:
        return None

    trigger_args = job.get("trigger_args") or {}
    if isinstance(trigger_args, str):
        try:
            trigger_args = _json.loads(trigger_args)
        except _json.JSONDecodeError:
            trigger_args = {}

    skills = job.get("skills") or []
    if isinstance(skills, str):
        try:
            skills = _json.loads(skills)
        except _json.JSONDecodeError:
            skills = []

    memory_enabled = bool(job.get("memory_enabled"))

    nodes: list[dict] = []
    edges: list[dict] = []
    prompt = job.get("prompt") or ""

    trigger_data = {"label": job.get("name") or "Workflow", "type": trigger_type}
    trigger_data.update(trigger_args)
    if job.get("model"):
        trigger_data["model"] = job["model"]
    nodes.append({"id": "n1", "type": "trigger", "position": {"x": 80, "y": 180},
                  "data": trigger_data})

    seq = 2
    skill_ids = [s for s in skills if s]
    # A job is one instruction and the tools it may use, not one step per tool.
    if len(skill_ids) == 1:
        step = {"id": skill_ids[0], "instruction": prompt}
    else:
        step = {"id": "", "instruction": prompt, **({"skills": skill_ids} if skill_ids else {})}
    nodes.append({"id": f"n{seq}", "type": "skill",
                  "position": {"x": 80 + seq * 240, "y": 180}, "data": step})
    edges.append({"id": "e0", "source": f"n{seq - 1}", "target": f"n{seq}",
                  "sourceHandle": "out", "targetHandle": "in"})
    seq += 1

    if memory_enabled:
        nodes.append({"id": f"n{seq}", "type": "memory",
                      "position": {"x": 80 + seq * 240, "y": 180},
                      "data": {"enabled": True}})
        edges.append({"id": f"e{len(edges)}", "source": f"n{seq - 1}", "target": f"n{seq}",
                      "sourceHandle": "out", "targetHandle": "in"})
        seq += 1

    return {"nodes": nodes, "edges": edges}


def _build_trigger_args(trigger: dict, trigger_type: str) -> dict:
    """Extract trigger args from the trigger node's data."""
    if trigger_type == "cron":
        return {
            "day_of_week": trigger.get("day_of_week", "*"),
            "hour": trigger.get("hour") or trigger.get("cron_hour") or 9,
            "minute": trigger.get("minute", 0),
            "timezone": trigger.get("timezone") or None,
        }
    elif trigger_type == "interval":
        return {"minutes": int(trigger.get("minutes", 60))}
    elif trigger_type == "date":
        return {"run_date": trigger.get("run_date", "")}
    return {}
