"""The `steps` of a chat schedule: checked, turned into the builder's graph, and drawn for approval.

The graph then goes through the same validate / compile / stamp calls as the builder's Save.
Anything that cannot be built raises StepsError; nothing is dropped or flattened.
"""

from __future__ import annotations

import re

import workflow_compiler
from workflow_compiler import QUESTION_MAX, compile_workflow, stamp_graph, validate_graph
from workflow_exec import step_skills
from workflow_runner import PlanNode

MAX_DEPTH = 6
MAX_BRANCHES = 5
INSTRUCTION_MAX = 2000
SHOWN_MAX = 300
NODE_TEXT_MAX = 40

_KEYS = {
    "step": {"type", "skill", "instruction"},
    "if": {"type", "question", "yes", "no"},
    "parallel": {"type", "branches"},
}

# Only wording that asks for a branch outright; "if there is no mail, say so" is an ordinary instruction.
_ASKED = {
    # a bare "no branch" is ordinary English ("repos with no branch protection"), so "no" needs more around it
    "if": re.compile(r"\bif\s*:|\byes[\s-]+(?:path|branch)\b|\bif\s+(?:yes|no)\s*[,:]"
                     r"|\bno[\s-]+(?:path|branch)\s*:|\b(?:the|on)\s+no[\s-]+(?:path|branch)\b", re.I),
    "parallel": re.compile(r"\bin parallel\b|\bparallel\s+(?:path|branch|step)(?:es|s)?\b", re.I),
}


class StepsError(ValueError):
    pass


def asked_flow(text: str) -> set[str]:
    """The kinds of flow the text asks for in so many words: "if", "parallel"."""
    return {kind for kind, pattern in _ASKED.items() if pattern.search(text or "")}


def kinds_in(tree: list[dict]) -> set[str]:
    found: set[str] = set()
    for item in tree:
        if item["type"] == "if":
            found |= {"if"} | kinds_in(item["yes"]) | kinds_in(item["no"])
        elif item["type"] == "parallel":
            found.add("parallel")
            for branch in item["branches"]:
                found |= kinds_in(branch)
    return found


def parse(steps) -> list[dict]:
    """The steps as a checked tree, each item numbered in reading order."""
    count = 0

    def text(item: dict, key: str, limit: int) -> str:
        value = item.get(key)
        value = value.strip() if isinstance(value, str) else ""
        if not value:
            raise StepsError(f"A `{item['type']}` step needs a `{key}`.")
        if len(value) > limit:
            raise StepsError(f"A `{key}` can be up to {limit} characters.")
        return value

    def sequence(items, depth: int) -> list[dict]:
        nonlocal count
        if not isinstance(items, list):
            raise StepsError("`steps`, `yes`, `no` and each branch must be a list of steps.")
        if depth > MAX_DEPTH:
            raise StepsError(f"Steps can be nested up to {MAX_DEPTH} levels.")
        out = []
        for item in items:
            kind = item.get("type") if isinstance(item, dict) else None
            if kind not in _KEYS:
                raise StepsError("Each step must have type `step`, `if` or `parallel`. Nothing else "
                                 "(loops, waiting, retries) can be built from chat.")
            unknown = set(item) - _KEYS[kind]
            if unknown:
                raise StepsError(f"A `{kind}` step cannot have {', '.join(sorted(map(str, unknown)))}.")
            count += 1
            if count > 40:
                raise StepsError("A schedule can have up to 40 steps.")
            node = {"type": kind, "n": count}
            if kind == "step":
                node["instruction"] = text(item, "instruction", INSTRUCTION_MAX)
                skill = item.get("skill")
                if skill is not None and not isinstance(skill, str):
                    raise StepsError("A step has one `skill`, given as text.")
                node["skill"] = (skill or "").strip()
            elif kind == "if":
                node["question"] = text(item, "question", QUESTION_MAX)
                node["yes"] = sequence(item.get("yes") or [], depth + 1)
                node["no"] = sequence(item.get("no") or [], depth + 1)
                if not node["yes"] and not node["no"]:
                    raise StepsError("An `if` needs at least one step on the Yes or No path.")
            else:
                branches = item.get("branches")
                if not isinstance(branches, list) or not 2 <= len(branches) <= MAX_BRANCHES:
                    raise StepsError(f"`parallel` needs 2 to {MAX_BRANCHES} branches.")
                node["branches"] = [sequence(b, depth + 1) for b in branches]
                if not all(node["branches"]):
                    raise StepsError("Every parallel branch needs at least one step.")
            out.append(node)
        return out

    tree = sequence(steps, 1)
    if not tree:
        raise StepsError("`steps` is empty.")
    return tree


def skills_of(item: dict) -> list[str]:
    """The skills one step runs with; the same rule the run itself uses."""
    node = PlanNode(id="", type="skill", data={}, rank=0)
    node.skill_id, node.instruction = item["skill"], item["instruction"]
    return step_skills(node, [])


def _all_steps(tree: list[dict]):
    for item in tree:
        if item["type"] == "step":
            yield item
        elif item["type"] == "if":
            yield from _all_steps(item["yes"])
            yield from _all_steps(item["no"])
        else:
            for branch in item["branches"]:
                yield from _all_steps(branch)


def job_skills(tree: list[dict]) -> list[str]:
    return list(dict.fromkeys(sid for item in _all_steps(tree) for sid in skills_of(item)))


def all_text(tree: list[dict]) -> str:
    parts = []
    for item in tree:
        if item["type"] == "step":
            parts.append(item["instruction"])
        elif item["type"] == "if":
            parts += [item["question"], all_text(item["yes"]), all_text(item["no"])]
        else:
            parts += [all_text(branch) for branch in item["branches"]]
    return "\n".join(p for p in parts if p)


def _refuse_runner_dependencies(tree: list[dict]) -> None:
    import shared
    from routes.chat import _GATED_DEP_SKILLS

    for item in _all_steps(tree):
        have = skills_of(item)
        for sid in have:
            for dep in shared.SKILL_DEPENDENCIES_MAP.get(sid, []):
                if dep["id"] in _GATED_DEP_SKILLS and dep["id"] not in have:
                    raise StepsError(f"The {sid} skill needs {dep['id']}, which a schedule with steps cannot "
                                     "include. Schedule it as a single instruction, or build it in the builder.")


def check(steps) -> list[dict]:
    """The checked tree, or StepsError: everything about the steps that would stop them being saved."""
    tree = parse(steps)
    _refuse_runner_dependencies(tree)
    if not kinds_in(tree) and not job_skills(tree):
        # A plain chain runs as a flat job, which would work skills out from the text.
        raise StepsError("`steps` is for jobs with an `if` or `parallel`. Put these instructions in `prompt`.")
    graph = to_graph("check", {"type": "date"}, tree, False)
    issues = validate_graph(graph, flow_enabled=workflow_compiler.flow_enabled())
    if issues:
        raise StepsError(issues[0]["message"])
    return tree


def to_graph(name: str, trigger: dict, tree: list[dict], memory: bool) -> dict:
    """The builder's saved format. The builder arranges the nodes itself, so positions are placeholders."""
    nodes: list[dict] = []
    edges: list[dict] = []

    def add(kind: str, data: dict, ends) -> str:
        node_id = f"n{len(nodes) + 1}"
        nodes.append({"id": node_id, "type": kind, "position": {"x": 80 + 240 * len(nodes), "y": 180},
                      "data": data})
        for source, handle in ends:
            edges.append({"id": f"e{len(edges)}", "source": source, "target": node_id,
                          "sourceHandle": handle, "targetHandle": "in"})
        return node_id

    def chain(items, ends):
        for item in items:
            if len(ends) > 1:
                ends = [(add("merge", {"mode": "all"}, ends), "out")]
            if item["type"] == "step":
                data = {"id": item["skill"], "instruction": item["instruction"]}
                if not item["skill"]:
                    data["skill_free"] = True  # approved with no skill: the run must not infer one
                ends = [(add("skill", data, ends), "out")]
            elif item["type"] == "if":
                node_id = add("if", {"question": item["question"]}, ends)
                ends = chain(item["yes"], [(node_id, "yes")]) + chain(item["no"], [(node_id, "no")])
            else:
                node_id = add("parallel", {}, ends)
                ends = [end for branch in item["branches"] for end in chain(branch, [(node_id, "out")])]
        return ends

    ends = [(add("trigger", {"label": name, **trigger}, []), "out")]
    branching = bool(kinds_in(tree))
    if memory:
        # The builder drops wires to a memory node, so a branching graph keeps it unwired.
        memory_id = add("memory", {"enabled": True}, [] if branching else ends)
        if not branching:
            ends = [(memory_id, "out")]
    ends = chain(tree, ends)
    if branching:
        # As the builder saves it: every path ends at Output, or it shows them as not connected.
        add("output", {}, ends)
    return {"nodes": nodes, "edges": edges}


def build_job(name: str, trigger_type: str, trigger_args: dict, end_date: str | None, memory: bool,
              steps) -> tuple[dict, dict]:
    """(graph to save, add_job kwargs) for a schedule with steps."""
    tree = check(steps)
    trigger = {"type": trigger_type, **trigger_args}
    if trigger_type == "cron":
        hour = trigger.get("hour")
        # The compiler reads `hour or 9`: midnight goes in as text, and no hour means every hour.
        trigger["hour"] = "*" if hour is None else str(hour)
    if end_date:
        trigger["end_date"] = end_date
    graph = to_graph(name, trigger, tree, memory)
    kwargs = compile_workflow(graph, flow_enabled=workflow_compiler.flow_enabled())
    if kwargs is None:
        raise StepsError("These steps could not be turned into a schedule.")
    kwargs["skills"] = job_skills(tree)
    return stamp_graph(graph), kwargs


# ── Approval card ──────────────────────────────────────────────────────────
# `clean(value, limit)` strips control characters and newlines, so a step cannot fake another line.


def card_outline(tree: list[dict], *, clean, name_of) -> list[dict]:
    """Every step as {"text", "children"}; nothing is summarised away."""

    def shown(value: str) -> str:
        line = clean(value, INSTRUCTION_MAX)
        return line[:SHOWN_MAX] + "... (rest not shown)" if len(line) > SHOWN_MAX else line

    def walk(items):
        out = []
        after_parallel = False
        for item in items:
            tail = ", after all paths finish" if after_parallel else ""
            after_parallel = item["type"] == "parallel"
            if item["type"] == "step":
                skills = ", ".join(name_of(sid) for sid in skills_of(item)) or "no skill"
                out.append({"text": f"{item['n']}. {shown(item['instruction'])} ({skills}){tail}",
                            "children": []})
            elif item["type"] == "if":
                paths = []
                for label, key in (("Yes", "yes"), ("No", "no")):
                    paths.append({"text": f"{label}:", "children": walk(item[key])} if item[key]
                                 else {"text": f"{label}: skip", "children": []})
                out.append({"text": f"{item['n']}. If: {shown(item['question'])}{tail}", "children": paths})
            else:
                out.append({"text": f"{item['n']}. At the same time{tail}:", "children": [
                    {"text": f"Path {chr(65 + i)}:", "children": walk(branch)}
                    for i, branch in enumerate(item["branches"])
                ]})
        return out

    return walk(tree)


def outline_text(outline: list[dict], depth: int = 0) -> str:
    lines = []
    for item in outline:
        lines.append("   " * depth + item["text"])
        if item["children"]:
            lines.append(outline_text(item["children"], depth + 1))
    return "\n".join(lines)


def card_diagram(tree: list[dict], *, when: str, memory: bool, clean, name_of, known) -> str:
    """Mermaid text. Node ids are made here and labels keep only allow-listed characters."""

    def label(value, limit: int = NODE_TEXT_MAX) -> str:
        line = re.sub(r"[^\w .:,()/+?-]", "", clean(value, INSTRUCTION_MAX)).strip()
        return (line[:limit] + "..." if len(line) > limit else line) or "?"

    lines = ["flowchart TD"]

    def node(kind: str, node_id: str, title: str, sub: str = "") -> None:
        text = f"<b>{title}</b>" + (f"<br/><small>{sub}</small>" if sub else "")
        lines.append(f'  {node_id}("{text}"):::{kind}')

    def link(ends, target: str) -> None:
        for source, text in ends:
            lines.append(f'  {source} -->|"{text}"| {target}' if text else f"  {source} --> {target}")

    def walk(items, ends):
        for item in items:
            node_id = f"N{item['n']}"
            if item["type"] == "step":
                skills = skills_of(item)
                missing = [sid for sid in skills if not known(sid)]
                if missing:
                    node("missing", node_id, f"{item['n']}. {label(item['instruction'])}",
                         f"{label(name_of(missing[0]))} is not installed")
                else:
                    node("skill", node_id, f"{item['n']}. {label(item['instruction'])}",
                         label(", ".join(name_of(s) for s in skills), 60) if skills else "No skill")
                link(ends, node_id)
                ends = [(node_id, "")]
            elif item["type"] == "if":
                node("skill", node_id, f"{item['n']}. {label(item['question'])}", "If step")
                link(ends, node_id)
                ends = []
                for text, key in (("Yes", "yes"), ("No", "no")):
                    ends += walk(item[key], [(node_id, text)]) if item[key] else [(node_id, f"{text}: skip")]
            else:
                node("skill", node_id, f"{item['n']}. At the same time")
                link(ends, node_id)
                ends = [end for branch in item["branches"] for end in walk(branch, [(node_id, "")])]
                join = f"J{item['n']}"
                node("skill", join, "When all are done")
                link(ends, join)
                ends = [(join, "")]
        return ends

    node("trigger", "T", when, "Starts the job")
    start = [("T", "")]
    if memory:
        node("memory", "M", "\U0001f9e0 Memory", "Facts saved &amp; recalled across runs")
        link(start, "M")
        start = [("M", "")]
    last = walk(tree, start)
    node("result", "R", "Report back", "Nothing is sent without approval")
    link(last, "R")
    return "\n".join(lines)
