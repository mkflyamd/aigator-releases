"""React Flow node graph → scheduler.add_job() kwargs.

Input shape (from @xyflow/react):
  {"nodes": [...], "edges": [...]}

Output shape:
  {"name": ..., "prompt": ..., "trigger_type": ..., "trigger_args": ...,
   "skills": [...], "memory_enabled": ...}
"""

from __future__ import annotations

import json

TRIGGER_TYPES = frozenset({"cron", "interval", "date"})


def compile_workflow(graph: dict | str) -> dict | None:
    """Compile a React Flow node graph into scheduler.add_job() kwargs.

    Returns None on invalid input, or a dict with keys:
      name, prompt, trigger_type, trigger_args, skills, memory_enabled, end_date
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
            if sid:
                skills.append(sid)
            instr = ndata.get("instruction", "")
            if instr:
                skill_prompts.append(f"Use {sid} to: {instr}")
            else:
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
    }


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
