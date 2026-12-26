"""A plan runs unattended work only after its owner allows background use."""

import asyncio

import aiosqlite
import pytest

import config
import scheduler
from app import app
from fastapi.testclient import TestClient
from llm import registry
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"


def _active(monkeypatch, profile):
    monkeypatch.setattr(registry, "get_active_profile", lambda: profile)


JOB = "job-1"


@pytest.fixture
def queued(monkeypatch, tmp_path):
    db = tmp_path / "scheduler.db"

    async def make_job():
        async with aiosqlite.connect(db) as conn:
            await conn.execute("CREATE TABLE job_meta (job_id TEXT PRIMARY KEY, prompt TEXT, skills TEXT, "
                               "tab_context_id TEXT, memory_enabled INTEGER, model TEXT, graph TEXT)")
            await conn.execute("INSERT INTO job_meta (job_id, prompt, skills, model, graph) "
                               "VALUES (?, 'do the thing', '[]', '', NULL)", (JOB,))
            await conn.commit()

    asyncio.run(make_job())
    seen = {"enqueued": [], "refused": [], "pending": []}

    async def enqueue(prompt, **kwargs):
        seen["enqueued"].append(prompt)
        return "task-1"

    async def refused(job_id, reason):
        seen["refused"].append(reason)

    async def pending(job_id, task_id):
        seen["pending"].append(task_id)

    monkeypatch.setattr(scheduler, "DB_PATH", str(db))
    monkeypatch.setattr(scheduler.task_queue, "enqueue", enqueue)
    monkeypatch.setattr(scheduler, "_record_refused_run", refused)
    monkeypatch.setattr(scheduler, "_record_pending_run", pending)
    monkeypatch.setattr(scheduler, "run_mode", lambda graph: ("graph", ""))
    return seen


def test_a_scheduled_run_on_a_plan_without_consent_is_refused_and_not_queued(monkeypatch, queued):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt"})

    asyncio.run(scheduler._execute_job(JOB))

    assert queued["enqueued"] == []
    assert queued["refused"] == [scheduler.BACKGROUND_CONSENT_REFUSAL]


def test_a_scheduled_run_on_a_plan_with_consent_is_queued(monkeypatch, queued):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt", "background_consent": True})

    asyncio.run(scheduler._execute_job(JOB))

    assert queued["enqueued"] == ["do the thing"]
    assert queued["refused"] == []


def test_run_now_on_a_plan_without_consent_is_refused_and_not_queued(monkeypatch, queued):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt"})

    with pytest.raises(ValueError, match="allow background use"):
        asyncio.run(scheduler.run_job_now(JOB))

    assert queued["enqueued"] == []


def test_run_now_on_a_plan_with_consent_is_queued(monkeypatch, queued):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt", "background_consent": True})

    assert asyncio.run(scheduler.run_job_now(JOB)) == "task-1"
    assert queued["enqueued"] == ["do the thing"]


def test_a_plan_without_background_consent_refuses_scheduled_runs(monkeypatch):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt"})

    assert scheduler._background_refusal() is not None


def test_a_plan_with_background_consent_runs_scheduled_work(monkeypatch):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt", "background_consent": True})

    assert scheduler._background_refusal() is None


def test_an_api_key_model_is_not_held_by_plan_consent(monkeypatch):
    _active(monkeypatch, {"id": "k1", "type": "openai", "api_key": "aigator-fake-api-key"})

    assert scheduler._background_refusal() is None


def test_the_owner_can_allow_background_use_for_a_plan(monkeypatch):
    cfg = {"llm_profiles": [], "subscription_profiles": [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": "acct-1"}],
           "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: cfg)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(cfg) or cfg)
    monkeypatch.setattr(routes, "load_profile", lambda profile: None)

    response = TestClient(app).post(f"{SUBS}/p1/background-consent", json={"allowed": True}, headers=HEADERS)

    assert response.status_code == 200
    assert cfg["subscription_profiles"][0]["background_consent"] is True
