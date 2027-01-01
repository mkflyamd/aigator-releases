"""Tests for web/workflow_compiler.py — React Flow graph → scheduler params."""

from __future__ import annotations

import pytest


class TestCompileWorkflow:
    def test_interval_trigger_with_skill(self):
        from workflow_compiler import compile_workflow

        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "type": "trigger",
                    "position": {"x": 50, "y": 200},
                    "data": {"label": "My Workflow", "type": "interval", "minutes": "30"},
                },
                {
                    "id": "n2",
                    "type": "skill",
                    "position": {"x": 300, "y": 200},
                    "data": {"id": "email", "instruction": "Summarize emails from today"},
                },
            ],
            "edges": [{"source": "n1", "target": "n2"}],
        }

        result = compile_workflow(graph)
        assert result is not None
        assert result["name"] == "My Workflow"
        assert result["trigger_type"] == "interval"
        assert result["trigger_args"] == {"minutes": 30}
        assert result["skills"] == ["email"]
        assert result["memory_enabled"] is False
        assert "Summarize emails from today" in result["prompt"]

    def test_cron_trigger_with_memory_and_skill(self):
        from workflow_compiler import compile_workflow

        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "type": "trigger",
                    "position": {"x": 50, "y": 100},
                    "data": {
                        "label": "Daily Report",
                        "type": "cron",
                        "day_of_week": "*",
                        "hour": "9",
                        "minute": "30",
                    },
                },
                {
                    "id": "n2",
                    "type": "memory",
                    "position": {"x": 300, "y": 50},
                    "data": {"enabled": True},
                },
                {
                    "id": "n3",
                    "type": "skill",
                    "position": {"x": 300, "y": 150},
                    "data": {"id": "jira", "instruction": "Check my open tasks"},
                },
                {
                    "id": "n4",
                    "type": "output",
                    "position": {"x": 550, "y": 150},
                    "data": {"format": "motlab"},
                },
            ],
            "edges": [
                {"source": "n1", "target": "n2"},
                {"source": "n2", "target": "n3"},
                {"source": "n3", "target": "n4"},
            ],
        }

        result = compile_workflow(graph)
        assert result is not None
        assert result["trigger_type"] == "cron"
        assert result["trigger_args"]["day_of_week"] == "*"
        assert result["trigger_args"]["hour"] == "9"
        assert result["trigger_args"]["minute"] == "30"
        assert result["skills"] == ["jira"]
        assert result["memory_enabled"] is True
        assert "motlab" in result["prompt"]

    def test_empty_graph_returns_none(self):
        from workflow_compiler import compile_workflow

        assert compile_workflow({"nodes": [], "edges": []}) is None

    def test_json_string_input(self):
        from workflow_compiler import compile_workflow

        result = compile_workflow(
            '{"nodes": [{"id":"n1","type":"trigger","data":{"label":"T","type":"date","run_date":"2026-12-25T09:00:00"}}],"edges":[]}'
        )
        assert result is not None
        assert result["trigger_type"] == "date"
        assert result["trigger_args"]["run_date"] == "2026-12-25T09:00:00"

    def test_invalid_json_returns_none(self):
        from workflow_compiler import compile_workflow

        assert compile_workflow("not json") is None

    def test_no_trigger_returns_none(self):
        from workflow_compiler import compile_workflow

        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "type": "skill",
                    "position": {"x": 50, "y": 50},
                    "data": {"id": "email"},
                }
            ],
            "edges": [],
        }
        assert compile_workflow(graph) is None

    def test_multiple_skills_in_order(self):
        from workflow_compiler import compile_workflow

        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "type": "trigger",
                    "position": {"x": 50, "y": 200},
                    "data": {"label": "Chain", "type": "interval", "minutes": "10"},
                },
                {
                    "id": "n2",
                    "type": "skill",
                    "position": {"x": 300, "y": 100},
                    "data": {"id": "email", "instruction": "Fetch emails"},
                },
                {
                    "id": "n3",
                    "type": "skill",
                    "position": {"x": 550, "y": 100},
                    "data": {"id": "teams", "instruction": "Check messages"},
                },
            ],
            "edges": [
                {"source": "n1", "target": "n2"},
                {"source": "n2", "target": "n3"},
            ],
        }

        result = compile_workflow(graph)
        assert result is not None
        assert result["skills"] == ["email", "teams"]
        # Prompt should list skills in order
        prompt = result["prompt"]
        assert prompt.index("Fetch emails") < prompt.index("Check messages")

    def test_default_values_when_data_missing(self):
        from workflow_compiler import compile_workflow

        graph = {
            "nodes": [
                {
                    "id": "n1",
                    "type": "trigger",
                    "position": {"x": 50, "y": 200},
                    "data": {},
                },
            ],
            "edges": [],
        }

        result = compile_workflow(graph)
        assert result is not None
        assert result["name"] == "Workflow"
        assert result["trigger_type"] == "interval"
        assert result["trigger_args"] == {"minutes": 60}
        assert result["skills"] == []
        assert result["memory_enabled"] is False


def _n(nid, ntype, **data):
    return {"id": nid, "type": ntype, "position": {"x": 0, "y": 0}, "data": data}


def _e(src, dst, sh="out"):
    return {"id": f"{src}>{dst}:{sh}", "source": src, "target": dst, "sourceHandle": sh, "targetHandle": "in"}


def _codes(graph, **kw):
    from workflow_compiler import validate_graph

    return {(i["code"], i["node_id"]) for i in validate_graph(graph, **kw)}


def _diamond():
    return {
        "nodes": [_n("t", "trigger", label="WF"), _n("c", "if", question="Big?"),
                  _n("y", "skill", id="email", instruction="A"), _n("n", "skill", id="jira", instruction="B"),
                  _n("m", "merge")],
        "edges": [_e("t", "c"), _e("c", "y", "yes"), _e("c", "n", "no"), _e("y", "m"), _e("n", "m")],
    }


class TestValidateGraph:
    def test_valid_branching_graph_has_no_issues(self):
        assert _codes(_diamond()) == set()

    def test_linear_legacy_graph_with_memory_in_the_middle_is_valid(self):
        g = {"nodes": [_n("t", "trigger"), _n("m", "memory"), _n("s", "skill", id="email")],
             "edges": [{"id": "a", "source": "t", "target": "m"}, {"id": "b", "source": "m", "target": "s"}]}
        assert _codes(g) == set()

    def test_flow_nodes_rejected_when_flag_off(self):
        assert _codes(_diamond(), flow_enabled=False) == {
            ("flow_disabled", "c"), ("flow_disabled", "m")}

    def test_newer_format_is_foreign(self):
        from workflow_compiler import compile_workflow, is_foreign

        g = {**_diamond(), "min_reader": 3}
        assert is_foreign(g) and _codes(g) == {("newer_format", None)}
        assert compile_workflow(g) is None
        assert not is_foreign({**_diamond(), "min_reader": 2})

    @pytest.mark.parametrize("bad", [None, "x", [], {}, {"nodes": []}, {"nodes": [1], "edges": []},
                                     {"nodes": [{"id": "a"}, {"id": "a"}], "edges": []}])
    def test_malformed(self, bad):
        from workflow_compiler import validate_graph

        assert [i["code"] for i in validate_graph(bad)] == ["malformed"]

    def test_edge_to_unknown_node_is_malformed(self):
        g = {"nodes": [_n("t", "trigger")], "edges": [_e("t", "ghost")]}
        assert _codes(g) == {("malformed", None)}

    def test_cycle(self):
        g = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x"), _n("b", "skill", id="y")],
             "edges": [_e("t", "a"), _e("a", "b"), _e("b", "a")]}
        assert {c for c, _ in _codes(g)} >= {"loop", "second_entry"}

    def test_second_exit_and_second_entry(self):
        g = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x"), _n("b", "skill", id="y"),
                       _n("c", "skill", id="z")],
             "edges": [_e("t", "a"), _e("t", "b"), _e("a", "c"), _e("b", "c")]}
        found = _codes(g)
        assert ("second_exit", "t") in found and ("second_entry", "c") in found

    def test_orphan_is_not_connected(self):
        g = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x"), _n("o", "skill", id="y")],
             "edges": [_e("t", "a")]}
        assert ("not_connected", "o") in _codes(g)

    def test_if_needs_both_branches_and_a_question(self):
        g = _diamond()
        g["edges"] = [e for e in g["edges"] if e["sourceHandle"] != "no" and e["source"] != "n"]
        assert ("if_missing_branch", "c") in _codes(g)
        g = _diamond()
        g["nodes"][1]["data"]["question"] = "x" * 501
        assert ("question_too_long", "c") in _codes(g)

    def test_dangling_flow_node_has_no_exit(self):
        g = {"nodes": [_n("t", "trigger"), _n("p", "parallel")], "edges": [_e("t", "p")]}
        assert ("no_exit", "p") in _codes(g)

    def test_second_exit_node(self):
        g = {"nodes": [_n("t", "trigger"), _n("o", "output"), _n("a", "skill", id="x")],
             "edges": [_e("t", "o"), _e("o", "a")]}
        assert ("second_exit", "o") in _codes(g)

    def test_trigger_count(self):
        assert ("no_trigger", None) in _codes({"nodes": [_n("a", "skill", id="x")], "edges": []})
        g = {"nodes": [_n("t", "trigger"), _n("u", "trigger")], "edges": []}
        assert ("multiple_triggers", "u") in _codes(g)

    def test_unknown_node_type_and_node_cap(self):
        g = {"nodes": [_n("t", "trigger"), _n("w", "wormhole")], "edges": [_e("t", "w")]}
        assert ("unsupported_step", "w") in _codes(g)
        many = [_n("t", "trigger")] + [_n(f"s{i}", "skill", id="x") for i in range(40)]
        edges = [_e("t", "s0")] + [_e(f"s{i}", f"s{i + 1}") for i in range(39)]
        assert ("too_many_nodes", None) in _codes({"nodes": many, "edges": edges})

    def test_notes_are_ignored(self):
        g = _diamond()
        g["nodes"].append(_n("note", "note", text="hi"))
        assert _codes(g) == set()


class TestSideNodesNeverHideAStep:
    """A memory or note node hanging off a step is not a second exit: the flat compile must keep every step."""

    @pytest.mark.parametrize("side", ["memory", "note"])
    def test_straight_line_with_a_side_node_off_a_step_keeps_the_next_step(self, side):
        from workflow_compiler import compile_workflow

        g = {"nodes": [_n("t", "trigger", label="WF"), _n("a", "skill", id="excel", instruction="A"),
                       _n("m", side), _n("b", "skill", id="docx", instruction="B")],
             "edges": [_e("t", "a"), _e("a", "m"), _e("a", "b")]}
        assert _codes(g) == set()
        kw = compile_workflow(g)
        assert kw["skills"] == ["excel", "docx"]
        assert kw["prompt"].index("Use excel to: A") < kw["prompt"].index("Use docx to: B")

    def test_edge_order_does_not_change_the_compiled_steps(self):
        from workflow_compiler import compile_workflow

        g = {"nodes": [_n("t", "trigger", label="WF"), _n("a", "skill", id="excel", instruction="A"),
                       _n("m", "memory", enabled=True), _n("b", "skill", id="docx", instruction="B")],
             "edges": [_e("a", "b"), _e("a", "m"), _e("t", "a")]}
        kw = compile_workflow(g)
        assert kw["skills"] == ["excel", "docx"] and kw["memory_enabled"] is True

    def test_memory_in_the_middle_of_the_chain_still_compiles_through(self):
        from workflow_compiler import compile_workflow

        g = {"nodes": [_n("t", "trigger"), _n("m", "memory", enabled=True), _n("s", "skill", id="email")],
             "edges": [{"id": "a", "source": "t", "target": "m"}, {"id": "b", "source": "m", "target": "s"}]}
        kw = compile_workflow(g)
        assert kw["skills"] == ["email"] and kw["memory_enabled"] is True


class TestCompileBranching:
    def test_branching_graph_compiles_to_job_kwargs_with_a_flat_fallback_prompt(self):
        from workflow_compiler import compile_workflow

        kw = compile_workflow(_diamond())
        assert kw["name"] == "WF" and kw["trigger_type"] == "interval"
        assert kw["skills"] == ["email", "jira"]
        assert "1. Use email to: A" in kw["prompt"] and "2. Use jira to: B" in kw["prompt"]
        assert kw["memory_enabled"] is False

    def test_memory_node_enables_memory_for_branching_graphs(self):
        from workflow_compiler import compile_workflow

        g = _diamond()
        g["nodes"].append(_n("mem", "memory", enabled=True))
        assert compile_workflow(g)["memory_enabled"] is True

    def test_flag_off_refuses_to_compile_flow_nodes(self):
        from workflow_compiler import compile_workflow

        assert compile_workflow(_diamond(), flow_enabled=False) is None

    def test_needs_executor(self):
        from workflow_compiler import needs_executor

        assert needs_executor(_diamond())
        assert not needs_executor({"nodes": [_n("t", "trigger")], "edges": []})
        assert not needs_executor(None)

    def test_plain_linear_graph_with_a_dangling_step_no_longer_compiles(self):
        from workflow_compiler import compile_workflow

        g = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x"), _n("o", "skill", id="y")],
             "edges": [_e("t", "a")]}
        assert compile_workflow(g) is None


class TestFormatMarkers:
    def test_stamp_only_branching_or_handled_graphs(self):
        from workflow_compiler import stamp_graph

        plain = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x")],
                 "edges": [{"id": "e0", "source": "t", "target": "a"}]}
        assert stamp_graph(plain) is plain
        out = stamp_graph(_diamond())
        assert out["version"] == 2 and out["min_reader"] == 2
        assert "version" not in _diamond()  # input is not mutated

    def test_migrate_v1_adds_ids_handles_and_keeps_unknown_keys(self):
        from workflow_compiler import migrate_v1

        v1 = {"nodes": [_n("t", "trigger"), _n("a", "skill", id="x")], "placement": "free",
              "edges": [{"source": "t", "target": "a"}], "future": {"k": 1}}
        out = migrate_v1(v1)
        assert out["edges"] == [{"source": "t", "target": "a", "id": "e0",
                                 "sourceHandle": "out", "targetHandle": "in"}]
        assert out["version"] == 2 and out["min_reader"] == 1
        assert out["future"] == {"k": 1} and out["placement"] == "free"
        assert "id" not in v1["edges"][0]
        assert migrate_v1(out) == out

    def test_plain_synthesized_graph_round_trips_through_the_flat_compiler(self):
        from workflow_compiler import compile_workflow, workflow_graph_from_job

        job = {"name": "J", "prompt": "do it", "trigger_type": "interval",
               "trigger_args": {"minutes": 5}, "skills": ["email"], "memory_enabled": 1}
        assert compile_workflow(workflow_graph_from_job(job))["skills"] == ["email"]


_MANY = {"name": "Counter", "prompt": "Add the next count to the last slide", "trigger_type": "interval",
         "trigger_args": {"minutes": 2}, "skills": ["onedrive", "docx", "ppt"], "memory_enabled": 0}


def test_a_chat_job_with_several_skills_opens_as_one_step():
    from workflow_compiler import workflow_graph_from_job

    steps = [n["data"] for n in workflow_graph_from_job(_MANY)["nodes"] if n["type"] == "skill"]
    assert steps == [{"id": "", "instruction": _MANY["prompt"], "skills": ["onedrive", "docx", "ppt"]}]


def test_saving_that_step_keeps_every_skill_and_adds_no_empty_instructions():
    from workflow_compiler import compile_workflow, workflow_graph_from_job

    saved = compile_workflow(workflow_graph_from_job(_MANY))
    assert saved["skills"] == ["onedrive", "docx", "ppt"]
    assert "Run the" not in saved["prompt"]


def test_the_tools_of_a_step_survive_a_graph_that_needs_the_runner():
    from workflow_compiler import _compile_branching

    graph = {"nodes": [
        {"id": "n1", "type": "trigger", "data": {"label": "Counter", "type": "interval", "minutes": 2}},
        {"id": "n2", "type": "skill", "data": {"id": "", "instruction": "Count", "skills": ["onedrive", "ppt"]}},
        {"id": "n3", "type": "skill", "data": {"id": "email", "instruction": "Tell me"}},
    ], "edges": [{"source": "n1", "target": "n2"}, {"source": "n1", "target": "n3"}]}
    assert _compile_branching(graph)["skills"] == ["onedrive", "ppt", "email"]
