"""Tests for workflow builder round-trip: graph persistence + create-or-update routes."""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock

GRAPH = {
    "nodes": [
        {"id": "n1", "type": "trigger", "position": {"x": 60, "y": 200}, "data": {"label": "WF", "type": "interval", "minutes": "30"}},
        {"id": "n2", "type": "skill", "position": {"x": 400, "y": 200}, "data": {"id": "jira", "instruction": "Check issues"}},
        {"id": "n3", "type": "memory", "position": {"x": 700, "y": 200}, "data": {"enabled": True}},
    ],
    "edges": [{"id": "e0", "source": "n1", "target": "n2"}, {"id": "e1", "source": "n2", "target": "n3"}],
}


import aiosqlite


async def _make_fake_db(tmp_path, monkeypatch, name="sched.db"):
    """Point scheduler.DB_PATH at a temp file with the job_meta schema created.

    Tables are created straight from the DDL constants (init_scheduler would
    start the real APScheduler and touch the real user DB path).
    """
    import scheduler as sched
    from scheduler import (
        _DDL_JOB_META,
        _DDL_JOB_HISTORY,
        _DDL_ADD_SKILLS_COL,
        _DDL_ADD_TAB_COL,
        _DDL_ADD_MEMORY_COL,
        _DDL_ADD_GRAPH_COL,
        _DDL_ADD_MODEL_COL,
    )

    db_file = tmp_path / name
    async with aiosqlite.connect(db_file) as db:
        await db.execute(_DDL_JOB_META)
        await db.execute(_DDL_JOB_HISTORY)
        for ddl in (_DDL_ADD_SKILLS_COL, _DDL_ADD_TAB_COL, _DDL_ADD_MEMORY_COL,
                    _DDL_ADD_GRAPH_COL, _DDL_ADD_MODEL_COL):
            try:
                await db.execute(ddl)
            except Exception:
                pass  # column already exists
        await db.commit()

    scheduler_mock = MagicMock()
    ap_job = MagicMock(next_run_time=None)
    # APScheduler's AsyncIOScheduler methods are sync — add_job/get_job/remove_job.
    scheduler_mock.add_job = MagicMock(return_value=ap_job)
    scheduler_mock.get_job = MagicMock(return_value=ap_job)
    scheduler_mock.remove_job = MagicMock()
    monkeypatch.setattr(sched, "_scheduler", scheduler_mock)
    monkeypatch.setattr(sched, "DB_PATH", db_file)
    return sched


class TestGraphPersistence:
    @pytest.mark.asyncio
    async def test_add_job_persists_graph_and_get_job_returns_it(self, tmp_path, monkeypatch):
        """add_job(graph=...) stores the graph; get_job parses it back to a dict."""
        sched = await _make_fake_db(tmp_path, monkeypatch)

        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, skills=["jira"], memory_enabled=True, graph=GRAPH,
        )
        saved = await sched.get_job(job["job_id"])
        assert saved["graph"] == GRAPH
        assert saved["memory_enabled"] == 1

    @pytest.mark.asyncio
    async def test_update_job_replaces_graph(self, tmp_path, monkeypatch):
        """update_job(graph=new) swaps the stored graph."""
        sched = await _make_fake_db(tmp_path, monkeypatch)

        new_graph = {"nodes": GRAPH["nodes"][:1], "edges": []}
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, graph=GRAPH,
        )
        await sched.update_job(job["job_id"], graph=new_graph)
        saved = await sched.get_job(job["job_id"])
        assert saved["graph"] == new_graph

    @pytest.mark.asyncio
    async def test_jobs_without_graph_stay_none(self, tmp_path, monkeypatch):
        """add_job without graph → get_job returns graph=None (not a JSON string)."""
        sched = await _make_fake_db(tmp_path, monkeypatch)

        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval", trigger_args={"minutes": 30},
        )
        saved = await sched.get_job(job["job_id"])
        assert saved["graph"] is None


class TestGraphSynthesis:
    """Chat-created jobs (no stored graph) reopen in the builder via synthesis."""

    def test_synthesizes_linear_graph(self):
        from workflow_compiler import workflow_graph_from_job

        job = {
            "name": "Email Digest", "prompt": "Read my inbox",
            "trigger_type": "interval", "trigger_args": {"minutes": 30},
            "skills": ["email"], "memory_enabled": 1, "graph": None,
        }
        graph = workflow_graph_from_job(job)
        types = [n["type"] for n in graph["nodes"]]
        assert types == ["trigger", "skill", "memory"]
        trig = graph["nodes"][0]["data"]
        assert trig["label"] == "Email Digest"
        assert trig["type"] == "interval" and trig["minutes"] == 30
        assert graph["nodes"][1]["data"] == {"id": "email", "instruction": "Read my inbox"}
        assert graph["edges"] == [
            {"id": "e0", "source": "n1", "target": "n2", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "e1", "source": "n2", "target": "n3", "sourceHandle": "out", "targetHandle": "in"},
        ]

    def test_no_skills_keeps_prompt_in_holder_node(self):
        from workflow_compiler import workflow_graph_from_job

        job = {
            "name": "Plain", "prompt": "Just do the thing",
            "trigger_type": "cron", "trigger_args": {"hour": 9, "minute": 0},
            "skills": [], "memory_enabled": 0,
        }
        graph = workflow_graph_from_job(job)
        types = [n["type"] for n in graph["nodes"]]
        assert types == ["trigger", "skill"]
        assert graph["nodes"][1]["data"] == {"id": "", "instruction": "Just do the thing"}

    def test_prompt_survives_compile_round_trip(self):
        """compile(synthesize(job)) keeps prompt text, skills, memory, trigger."""
        from workflow_compiler import compile_workflow, workflow_graph_from_job

        job = {
            "name": "Email Digest", "prompt": "Read my inbox and report",
            "trigger_type": "interval", "trigger_args": {"minutes": 30},
            "skills": ["email", "teams"], "memory_enabled": 1,
        }
        compiled = compile_workflow(workflow_graph_from_job(job))
        assert compiled["name"] == "Email Digest"
        assert compiled["trigger_type"] == "interval"
        assert compiled["trigger_args"]["minutes"] == 30
        assert compiled["skills"] == ["email", "teams"]
        assert compiled["memory_enabled"] is True
        assert "Read my inbox and report" in compiled["prompt"]

    def test_holder_prompt_compiles_verbatim(self):
        from workflow_compiler import compile_workflow, workflow_graph_from_job

        job = {
            "name": "Plain", "prompt": "Do the exact thing",
            "trigger_type": "interval", "trigger_args": {"minutes": 15},
            "skills": [], "memory_enabled": 0,
        }
        compiled = compile_workflow(workflow_graph_from_job(job))
        assert "Do the exact thing" in compiled["prompt"]
        assert compiled["prompt"].count("Do the exact thing") == 1
        assert compiled["skills"] == []

    def test_unknown_trigger_returns_none(self):
        from workflow_compiler import workflow_graph_from_job

        assert workflow_graph_from_job({"trigger_type": "webhook"}) is None

    @pytest.mark.asyncio
    async def test_graph_route_synthesizes_for_chat_job(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(  # chat path: no graph
            name="Email Digest", prompt="Read my inbox", trigger_type="interval",
            trigger_args={"minutes": 30}, skills=["email"], memory_enabled=True,
        )
        # The route imports scheduler by module object — patch through it.
        from routes.workflow import get_workflow_graph

        resp = await get_workflow_graph(job["job_id"])
        assert resp["synthesized"] is True
        assert resp["name"] == "Email Digest"
        assert [n["type"] for n in resp["graph"]["nodes"]] == ["trigger", "skill", "memory"]

    @pytest.mark.asyncio
    async def test_graph_route_reports_saved_graph_not_synthesized(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, graph=GRAPH,
        )
        from routes.workflow import get_workflow_graph

        resp = await get_workflow_graph(job["job_id"])
        assert resp["synthesized"] is False
        assert resp["graph"] == GRAPH


class TestMemoryFactsEndpoint:
    @pytest.mark.asyncio
    async def test_memory_off_reports_disabled(self, tmp_path, monkeypatch):
        """Job without memory → route says enabled=false and loads nothing."""
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="NoMem", prompt="p", trigger_type="interval", trigger_args={"minutes": 5},
        )

        def boom(*a, **k):
            raise AssertionError("engine must not be touched when memory is off")

        import graphiti_memory

        monkeypatch.setattr(graphiti_memory, "get_memory_engine", boom)

        from routes.workflow import get_workflow_memory

        resp = await get_workflow_memory(job["job_id"])
        assert resp == {"job_id": job["job_id"], "enabled": False, "facts": []}

    @pytest.mark.asyncio
    async def test_memory_on_returns_engine_facts(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="Mem", prompt="p", trigger_type="interval", trigger_args={"minutes": 5},
            memory_enabled=True,
        )

        class FakeEngine:
            toggled = []

            def toggle(self, on):
                self.toggled.append(on)

            async def list_facts(self, job_id, query=""):
                assert job_id == job["job_id"]  # scoped to this job only
                return ["codename is purple-otter"]

        import graphiti_memory

        monkeypatch.setattr(graphiti_memory, "get_memory_engine", lambda: FakeEngine())

        from routes.workflow import get_workflow_memory

        resp = await get_workflow_memory(job["job_id"])
        assert resp["enabled"] is True
        assert resp["facts"] == ["codename is purple-otter"]
        assert FakeEngine.toggled == [True]   # the route turns the engine on itself

    @pytest.mark.asyncio
    async def test_memory_route_enables_a_cold_engine(self, tmp_path, monkeypatch):
        """After a restart the engine is off until something toggles it; the facts
        panel must not read 'Nothing remembered yet' because of that."""
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="Mem", prompt="p", trigger_type="interval", trigger_args={"minutes": 5},
            memory_enabled=True,
        )
        import graphiti_memory
        from graphiti_memory import MemoryEngine

        engine = MemoryEngine(db_path=":memory:")
        engine._ready = True            # skip building the real graph; _enabled stays False (cold start)

        async def fake_search(query, num_results=8, group_ids=None):
            return [MagicMock(fact="codename is purple-otter")]

        engine._graphiti = MagicMock(search=fake_search)
        assert engine.enabled is False
        monkeypatch.setattr(graphiti_memory, "get_memory_engine", lambda: engine)

        from routes.workflow import get_workflow_memory

        resp = await get_workflow_memory(job["job_id"])
        assert resp["facts"] == ["codename is purple-otter"]

    @pytest.mark.asyncio
    async def test_memory_engine_failure_degrades_to_error_field(self, tmp_path, monkeypatch, caplog):
        """graphiti missing / DB locked → 200 with a fixed message, logged, never a 500."""
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="Mem", prompt="p", trigger_type="interval", trigger_args={"minutes": 5},
            memory_enabled=True,
        )

        class BrokenEngine:
            def toggle(self, on):
                pass

            async def list_facts(self, job_id, query=""):
                raise ModuleNotFoundError("No module named 'graphiti_core' at C:\\internal\\path")

        import graphiti_memory

        monkeypatch.setattr(graphiti_memory, "get_memory_engine", lambda: BrokenEngine())

        from routes.workflow import get_workflow_memory

        with caplog.at_level("ERROR"):
            resp = await get_workflow_memory(job["job_id"])
        assert resp["enabled"] is True
        assert resp["facts"] == []
        assert resp["error"] == "Memory service unavailable"   # never the raw exception text
        assert "internal" not in str(resp)
        assert "graphiti_core" in caplog.text                   # the detail goes to the log

    @pytest.mark.asyncio
    async def test_list_facts_propagates_search_failure(self, monkeypatch):
        """A failed search must surface (route shows an error), not read as 'no facts'."""
        from graphiti_memory import MemoryEngine

        engine = MemoryEngine(db_path=":memory:")
        engine.toggle(True)
        engine._ready = True

        async def failing_search(query, num_results=8, group_ids=None):
            raise RuntimeError("db locked")

        engine._graphiti = MagicMock(search=failing_search)
        with pytest.raises(RuntimeError, match="db locked"):
            await engine.list_facts("abc123")

    @pytest.mark.asyncio
    async def test_list_facts_scopes_group_and_dedupes(self, monkeypatch):
        """Engine.list_facts searches the job's group only and strips dupes/empties."""
        from graphiti_memory import MemoryEngine

        engine = MemoryEngine(db_path=":memory:")
        engine.toggle(True)
        engine._ready = True

        async def fake_search(query, num_results=8, group_ids=None):
            assert group_ids == ["job-abc123"]
            return [
                MagicMock(fact="  first fact  "),
                MagicMock(fact="first fact"),
                MagicMock(fact=""),
                MagicMock(fact="second fact"),
            ]

        engine._graphiti = MagicMock(search=fake_search)
        facts = await engine.list_facts("abc123")
        assert facts == ["first fact", "second fact"]


class TestPerJobModel:
    """Jobs can pin an LLM model; unpinned jobs follow the global active model."""

    @pytest.mark.asyncio
    async def test_add_and_get_job_round_trips_model(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, model="claude-opus-4-1",
        )
        saved = await sched.get_job(job["job_id"])
        assert saved["model"] == "claude-opus-4-1"

    @pytest.mark.asyncio
    async def test_no_model_defaults_to_null(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval", trigger_args={"minutes": 30},
        )
        saved = await sched.get_job(job["job_id"])
        assert saved["model"] is None

    @pytest.mark.asyncio
    async def test_update_none_keeps_empty_clears(self, tmp_path, monkeypatch):
        """update_job(model=None) leaves the pin alone; model="" clears it."""
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, model="claude-opus-4-1",
        )
        await sched.update_job(job["job_id"], name="Renamed")  # model untouched
        assert (await sched.get_job(job["job_id"]))["model"] == "claude-opus-4-1"

        await sched.update_job(job["job_id"], model="")  # builder: back to active
        assert (await sched.get_job(job["job_id"]))["model"] is None

    @pytest.mark.asyncio
    async def test_update_can_switch_model(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, model="claude-sonnet-5",
        )
        await sched.update_job(job["job_id"], model="claude-opus-4-1")
        assert (await sched.get_job(job["job_id"]))["model"] == "claude-opus-4-1"

    def test_compile_carries_model_and_defaults_to_empty(self):
        from workflow_compiler import compile_workflow

        import copy
        with_model = copy.deepcopy(GRAPH)
        with_model["nodes"][0]["data"]["model"] = "claude-opus-4-1"
        assert compile_workflow(with_model)["model"] == "claude-opus-4-1"
        # No pin on the trigger → "" which update_job reads as "clear the pin".
        assert compile_workflow(GRAPH)["model"] == ""

    def test_synthesis_round_trips_model(self):
        from workflow_compiler import compile_workflow, workflow_graph_from_job

        job = {
            "name": "Email Digest", "prompt": "Read my inbox",
            "trigger_type": "interval", "trigger_args": {"minutes": 30},
            "skills": ["email"], "memory_enabled": 0, "model": "claude-opus-4-1",
        }
        graph = workflow_graph_from_job(job)
        assert graph["nodes"][0]["data"]["model"] == "claude-opus-4-1"
        assert compile_workflow(graph)["model"] == "claude-opus-4-1"
        # Unpinned job synthesizes no model key at all.
        job.pop("model")
        assert "model" not in workflow_graph_from_job(job)["nodes"][0]["data"]

    @pytest.mark.asyncio
    async def test_enqueue_stores_model_and_run_fn_receives_it(self, tmp_path, monkeypatch):
        import task_queue as tq

        monkeypatch.setattr(tq, "DB_PATH", tmp_path / "tasks.db")
        await tq.init_db()

        task_id = await tq.enqueue("do the thing", model="claude-opus-4-1")
        assert (await tq.get_task(task_id))["model"] == "claude-opus-4-1"

        plain_id = await tq.enqueue("no pin")
        assert (await tq.get_task(plain_id))["model"] is None

        seen = {}

        async def run_fn(prompt, skills=None, model=None):
            seen["model"] = model
            yield "data: [DONE]\n\n"

        await tq._run_task(task_id, "do the thing", run_fn, model="claude-opus-4-1")
        assert seen["model"] == "claude-opus-4-1"


class TestSaveRoute:
    @pytest.mark.asyncio
    async def test_save_without_job_id_creates(self, monkeypatch):
        from routes.workflow import WorkflowSaveRequest, save_workflow

        captured = {}

        async def fake_add(**kw):
            captured.update(kw)
            return {"job_id": "new-1", "name": kw["name"], "next_run_time": None}

        import scheduler as sched
        monkeypatch.setattr(sched, "add_job", fake_add)

        resp = await save_workflow(WorkflowSaveRequest(graph=GRAPH))
        assert resp["ok"] is True
        assert captured["graph"] == GRAPH
        assert captured["memory_enabled"] is True

    @pytest.mark.asyncio
    async def test_save_with_job_id_updates(self, monkeypatch):
        from routes.workflow import WorkflowSaveRequest, save_workflow

        captured = {}

        async def fake_update(job_id, **kw):
            captured.update(kw)
            captured["job_id"] = job_id
            return {"job_id": job_id, "name": kw["name"], "next_run_time": None}

        import scheduler as sched
        monkeypatch.setattr(sched, "update_job", fake_update)

        resp = await save_workflow(WorkflowSaveRequest(graph=GRAPH, job_id="existing-9"))
        assert resp["ok"] is True
        assert resp["updated"] is True
        assert captured["job_id"] == "existing-9"
        assert captured["graph"] == GRAPH

    @pytest.mark.asyncio
    async def test_save_with_unknown_job_id_reports_not_found(self, monkeypatch):
        from routes.workflow import WorkflowSaveRequest, save_workflow

        async def fake_update(job_id, **kw):
            return None

        import scheduler as sched
        monkeypatch.setattr(sched, "update_job", fake_update)

        resp = await save_workflow(WorkflowSaveRequest(graph=GRAPH, job_id="ghost"))
        assert resp["ok"] is False
        assert resp.get("not_found") is True


PALETTE_IDS = {
    "browser", "calendar", "confluence", "contacts", "docx", "email", "excel",
    "github", "jira", "onedrive", "onenote", "people", "ppt", "sharepoint",
    "slack", "teams",
}


class TestPaletteRoute:
    @pytest.mark.asyncio
    async def test_palette_returns_the_sixteen_workflow_steps(self):
        from routes.workflow import get_workflow_palette
        resp = await get_workflow_palette()
        ids = [s["id"] for s in resp["skills"]]
        assert set(ids) == PALETTE_IDS
        assert len(ids) == 16
        import shared
        assert set(ids) <= set(shared._BUILTIN_SKILL_IDS)
        labels = [s["label"] for s in resp["skills"]]
        assert labels == sorted(labels, key=str.lower)
        for s in resp["skills"]:
            assert s["label"]
            assert isinstance(s["description"], str)

    def test_palette_excludes_internal_ids_and_m365_aliases(self):
        from routes.workflow import _palette_excluded
        for hidden in ("context", "skill_manager", "tabs", "pin", "webpin",
                       "fetch_image", "gator-demo-recorder", "code_agent",
                       "file_ops", "code_runner", "shell_runner",
                       "m365-email", "m365-teams", "opencode_agent"):
            assert _palette_excluded(hidden), hidden
        for shown in ("email", "teams", "docx", "jira"):
            assert not _palette_excluded(shown), shown


GRAPH_V4 = {
    "nodes": [
        {"id": "n1", "type": "trigger", "position": {"x": 0, "y": 0},
         "data": {"label": "WF", "type": "interval", "minutes": "30"}},
        {"id": "s2", "type": "skill", "position": {"x": 0, "y": 120},
         "data": {"id": "jira", "instruction": "Check issues"}},
        {"id": "m1", "type": "memory", "position": {"x": 0, "y": 240},
         "data": {"enabled": True}},
    ],
    "edges": [{"id": "e0", "source": "n1", "target": "s2"},
              {"id": "e1", "source": "s2", "target": "m1"}],
}


def test_v4_graph_shape_compiles_like_legacy():
    """v4 emits a vertical chain, no output node, hidden memory node —
    compile_workflow output must match the legacy free-position graph."""
    from workflow_compiler import compile_workflow

    legacy = compile_workflow(GRAPH)
    v4 = compile_workflow(GRAPH_V4)
    assert v4 == legacy  # same ids-irrelevant: identical name/prompt/trigger/skills/memory/model


def _branching_graph(question="Is it urgent?"):
    return {
        "nodes": [
            {"id": "t", "type": "trigger", "position": {"x": 0, "y": 0},
             "data": {"label": "Triage", "type": "interval", "minutes": "30"}},
            {"id": "c", "type": "if", "position": {"x": 0, "y": 100}, "data": {"question": question}},
            {"id": "y", "type": "skill", "position": {"x": -100, "y": 200},
             "data": {"id": "email", "instruction": "Reply now"}},
            {"id": "n", "type": "skill", "position": {"x": 100, "y": 200},
             "data": {"id": "jira", "instruction": "File a ticket"}},
        ],
        "edges": [
            {"id": "e0", "source": "t", "target": "c", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "e1", "source": "c", "target": "y", "sourceHandle": "yes", "targetHandle": "in"},
            {"id": "e2", "source": "c", "target": "n", "sourceHandle": "no", "targetHandle": "in"},
        ],
    }


class TestFlowFlagAndFormat:
    @pytest.mark.asyncio
    async def test_palette_reports_flow_flag(self, monkeypatch):
        import routes.workflow as rw

        monkeypatch.setattr(rw, "_flow_enabled", lambda: False)
        assert (await rw.get_workflow_palette())["flow_enabled"] is False
        monkeypatch.setattr(rw, "_flow_enabled", lambda: True)
        assert (await rw.get_workflow_palette())["flow_enabled"] is True

    @pytest.mark.asyncio
    async def test_save_refuses_flow_nodes_while_flag_is_off(self, monkeypatch):
        import routes.workflow as rw

        monkeypatch.setattr(rw, "_flow_enabled", lambda: False)
        resp = await rw.save_workflow(rw.WorkflowSaveRequest(graph=_branching_graph()))
        assert resp["ok"] is False
        assert resp["error_code"] == "flow_disabled"
        assert resp["issues"][0]["node_id"] == "c"

    @pytest.mark.asyncio
    async def test_save_stamps_branching_graph_as_v2(self, monkeypatch):
        import routes.workflow as rw
        import scheduler as sched

        captured = {}

        async def fake_add(**kw):
            captured.update(kw)
            return {"job_id": "j1", "name": kw["name"], "next_run_time": None}

        monkeypatch.setattr(rw, "_flow_enabled", lambda: True)
        monkeypatch.setattr(sched, "add_job", fake_add)
        resp = await rw.save_workflow(rw.WorkflowSaveRequest(graph=_branching_graph()))
        assert resp["ok"] is True
        assert captured["graph"]["version"] == 2 and captured["graph"]["min_reader"] == 2
        assert captured["name"] == "Triage"
        assert captured["skills"] == ["email", "jira"]
        assert "Reply now" in captured["prompt"]

    @pytest.mark.asyncio
    async def test_plain_linear_save_stays_unstamped(self, monkeypatch):
        import routes.workflow as rw
        import scheduler as sched

        captured = {}

        async def fake_add(**kw):
            captured.update(kw)
            return {"job_id": "j1", "name": kw["name"], "next_run_time": None}

        monkeypatch.setattr(sched, "add_job", fake_add)
        await rw.save_workflow(rw.WorkflowSaveRequest(graph=GRAPH))
        assert "min_reader" not in captured["graph"] and "version" not in captured["graph"]

    @pytest.mark.asyncio
    async def test_save_reports_the_first_structural_issue(self, monkeypatch):
        import routes.workflow as rw

        monkeypatch.setattr(rw, "_flow_enabled", lambda: True)
        resp = await rw.save_workflow(rw.WorkflowSaveRequest(graph=_branching_graph(question="  ")))
        assert resp["ok"] is False and resp["error_code"] == "empty_question"

    @pytest.mark.asyncio
    async def test_save_refuses_a_newer_format_graph(self):
        import routes.workflow as rw

        resp = await rw.save_workflow(rw.WorkflowSaveRequest(graph={**GRAPH, "min_reader": 3}))
        assert resp["ok"] is False and resp["error_code"] == "newer_format"

    @pytest.mark.asyncio
    async def test_route_turns_the_scheduler_guard_into_newer_format(self, monkeypatch):
        import routes.workflow as rw
        import scheduler as sched

        async def refusing_update(job_id, **kw):
            raise sched.NewerFormatError("This workflow was made in a newer version of AI Gator.")

        monkeypatch.setattr(sched, "update_job", refusing_update)
        resp = await rw.save_workflow(rw.WorkflowSaveRequest(graph=GRAPH, job_id="j9"))
        assert resp["ok"] is False and resp["error_code"] == "newer_format"

    @pytest.mark.asyncio
    async def test_update_job_will_not_overwrite_a_stored_newer_graph(self, tmp_path, monkeypatch):
        sched = await _make_fake_db(tmp_path, monkeypatch)
        foreign = {**GRAPH, "version": 3, "min_reader": 3}
        job = await sched.add_job(
            name="WF", prompt="p", trigger_type="interval",
            trigger_args={"minutes": 30}, graph=foreign,
        )
        with pytest.raises(sched.NewerFormatError):
            await sched.update_job(job["job_id"], graph=GRAPH)
        assert (await sched.get_job(job["job_id"]))["graph"] == foreign
        # Edits that carry no graph (rename, schedule) are still fine.
        await sched.update_job(job["job_id"], name="Renamed")
        assert (await sched.get_job(job["job_id"]))["name"] == "Renamed"

    @pytest.mark.asyncio
    async def test_graph_route_marks_foreign_and_flagged_off_graphs_readonly(self, monkeypatch):
        import routes.workflow as rw
        import scheduler as sched

        rows = {
            "plain": {"name": "P", "graph": GRAPH},
            "foreign": {"name": "F", "graph": {**GRAPH, "min_reader": 9}},
            "flow": {"name": "B", "graph": {**_branching_graph(), "version": 2, "min_reader": 2}},
        }

        async def fake_get(job_id):
            return rows[job_id]

        monkeypatch.setattr(sched, "get_job", fake_get)
        monkeypatch.setattr(rw, "_flow_enabled", lambda: False)
        assert (await rw.get_workflow_graph("plain"))["readonly"] is False
        assert (await rw.get_workflow_graph("foreign"))["readonly"] is True
        assert (await rw.get_workflow_graph("flow"))["readonly"] is True
        monkeypatch.setattr(rw, "_flow_enabled", lambda: True)
        assert (await rw.get_workflow_graph("flow"))["readonly"] is False
