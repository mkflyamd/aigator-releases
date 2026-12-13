"""React Flow node graph → scheduler.add_job() kwargs.

Input shape (from @xyflow/react):
  {"nodes": [...], "edges": [...]}

Output shape:
  {"name": ..., "prompt": ..., "trigger_type": ..., "trigger_args": ...,
   "skills": [...], "memory_enabled": ..., "end_date": ..., "model": ...}
"""

from __future__ import annotations

import json

TRIGGER_TYPES = frozenset({"cron", "interval", "date"})


def compile_workflow(graph: dict | str) -> dict | None:
    """Compile a React Flow node graph into scheduler.add_job() kwargs.

    Returns None on invalid input, or a dict with keys:
      name, prompt, trigger_type, trigger_args, skills, memory_enabled, end_date, model
    """
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError:
            return None

    nodes_raw: list[dict] = graph.get("nodes", [])
    edges_raw: list[dict] = graph.get("edges", [])

    if not nodes_raw:
        return None

    nodes: dict[str, dict] = {n["id"]: n for n in nodes_raw}
    edges: dict[str, str] = {}  # target → source

    for e in edges_raw:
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
            if instr:
                # A skill node with no id is a prompt holder (from chat-job
                # synthesis) — keep its text verbatim so the job's prompt
                # survives the first builder save.
                skill_prompts.append(instr if not sid else f"Use {sid} to: {instr}")
            elif sid:
                skill_prompts.append(f"Run the {sid} skill")
        elif ntype == "memory":
            memory_enabled = ndata.get("enabled", True)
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
    if not skill_ids:
        # No skill steps — one id-less node carries the whole prompt so
        # editing + save can't silently drop it.
        skill_ids = [""]
    for i, sid in enumerate(skill_ids):
        instruction = prompt if i == 0 else ""
        nodes.append({"id": f"n{seq}", "type": "skill",
                      "position": {"x": 80 + seq * 240, "y": 180},
                      "data": {"id": sid, "instruction": instruction}})
        edges.append({"id": f"e{len(edges)}", "source": f"n{seq - 1}", "target": f"n{seq}"})
        seq += 1

    if memory_enabled:
        nodes.append({"id": f"n{seq}", "type": "memory",
                      "position": {"x": 80 + seq * 240, "y": 180},
                      "data": {"enabled": True}})
        edges.append({"id": f"e{len(edges)}", "source": f"n{seq - 1}", "target": f"n{seq}"})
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
