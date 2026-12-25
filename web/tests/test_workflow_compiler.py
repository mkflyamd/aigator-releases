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
