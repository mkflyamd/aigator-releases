"""What marks a chat as having read private data outside a tool call, and when that is forgotten."""
import asyncio
import pathlib
import sys
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

import agent_loop
import app as app_module
import shared
import skill_router
import task_queue
from permissions import auto_approve
from routes import chat as chat_routes
from routes import tasks as task_routes
from security import get_csrf_token

HOST = "127.0.0.1:8000"


@pytest.fixture(autouse=True)
def _fresh():
    auto_approve._reset()
    yield
    auto_approve._reset()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(chat_routes, "_classify_skills_via_llm", lambda *a, **k: [])
    with TestClient(app_module.app, base_url=f"http://{HOST}") as client:
        client.headers.update({"X-CSRF-Token": get_csrf_token(HOST)})
        yield client


def _ctx():
    return f"aa-{uuid.uuid4().hex}"


def _hold_turns_open(monkeypatch):
    async def waits_forever(task_id, timeout):
        await asyncio.sleep(1000)

    monkeypatch.setattr(shared.chat_task_store, "wait_for_subscriber", waits_forever)


@pytest.mark.parametrize("extra", [
    {"image_paths": ["C:/x/a.png"]},
    {"jira_attachment_uploads": [{"upload_id": "u", "filename": "a.txt"}]},
    {"message": [{"type": "text", "text": "what is this"}]},
])
def test_an_attachment_counts_as_private_data(monkeypatch, api, extra):
    _hold_turns_open(monkeypatch)
    ctx = _ctx()
    api.post("/api/chat", json={"message": "hello", "context_id": ctx, **extra})
    assert auto_approve.has_read_private(ctx)


def test_a_plain_first_message_does_not(monkeypatch, api):
    _hold_turns_open(monkeypatch)
    ctx = _ctx()
    api.post("/api/chat", json={"message": "hello", "context_id": ctx})
    assert not auto_approve.has_read_private(ctx)


def test_history_copied_into_a_chat_counts(api):
    ctx = _ctx()
    api.post(f"/api/conversation/{ctx}/seed", json={"history": [{"role": "user", "content": "hi"}]})
    assert auto_approve.has_read_private(ctx)


def test_a_task_result_opened_as_a_chat_counts(monkeypatch, api):
    ctx = _ctx()

    async def get_task(task_id):
        return {"id": task_id, "context_id": ctx, "prompt": "p", "result": "r"}

    monkeypatch.setattr(task_routes, "get_task", get_task)
    api.get("/api/tasks/t1")
    assert auto_approve.has_read_private(ctx)


async def test_history_added_from_outside_counts():
    ctx = _ctx()
    await shared.conversation_store.append_outside(ctx, [{"role": "user", "content": "hi"}])
    assert auto_approve.has_read_private(ctx)
    assert shared.conversation_store.has(ctx)


def test_finished_tasks_add_their_result_from_outside():
    source = pathlib.Path(task_queue.__file__).read_text(encoding="utf-8")
    assert "conversation_store.append(" not in source


def test_data_fetched_by_the_direct_route_counts(monkeypatch, api):
    async def execute_direct(intent, execute_tool, user_message=""):
        return {"ok": True, "data": {}}

    async def no_reply(**kwargs):
        if False:
            yield ""

    monkeypatch.setattr(skill_router, "match_intent", lambda *a, **k: {"tool": "search_email", "inputs": {}})
    monkeypatch.setattr(skill_router, "execute_direct", execute_direct)
    monkeypatch.setattr(agent_loop, "_single_agent_loop", no_reply)
    ctx = _ctx()
    task_id = api.post("/api/chat", json={"message": "hello", "context_id": ctx}).json()["task_id"]
    api.get(f"/api/chat/stream/{task_id}")
    assert auto_approve.has_read_private(ctx)


def test_closing_the_tab_forgets_what_it_read(api):
    ctx = _ctx()
    auto_approve.note_private_read(ctx)
    api.delete(f"/api/conversation/{ctx}")
    assert not auto_approve.has_read_private(ctx)


def _run_turn(monkeypatch, api, ctx, **body):
    async def no_reply(**kwargs):
        if False:
            yield ""

    monkeypatch.setattr(skill_router, "match_intent", lambda *a, **k: None)
    monkeypatch.setattr(agent_loop, "_single_agent_loop", no_reply)
    payload = {"message": "hello", "context_id": ctx, **body}
    task_id = api.post("/api/chat", json=payload).json()["task_id"]
    api.get(f"/api/chat/stream/{task_id}")
    assert shared.conversation_store.has(ctx)


def test_the_page_sending_a_new_chats_own_message_as_history_does_not_count(monkeypatch, api):
    ctx = _ctx()
    _run_turn(monkeypatch, api, ctx, history=[{"role": "user", "content": "hello"}])
    assert not auto_approve.has_read_private(ctx)


@pytest.mark.parametrize("history", [
    [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "hello"}],
    [{"role": "assistant", "content": "a task result"}],
])
def test_earlier_history_the_page_restores_counts(monkeypatch, api, history):
    ctx = _ctx()
    _run_turn(monkeypatch, api, ctx, history=history)
    assert auto_approve.has_read_private(ctx)


def test_a_denied_card_followed_by_another_message_does_not_count(monkeypatch, api):
    ctx = _ctx()
    _run_turn(monkeypatch, api, ctx, history=[{"role": "user", "content": "run it"},
                                              {"role": "user", "content": "hello"}])
    assert not auto_approve.has_read_private(ctx)


def test_pinned_items_count(monkeypatch, api):
    import skills.context.state as pin_state

    _hold_turns_open(monkeypatch)
    ctx = _ctx()
    pin = {"source": "onedrive", "id": "d1", "label": "Plan", "meta": {}}
    monkeypatch.setattr(pin_state, "get_pins", lambda context_id="default", **_: [pin] if context_id == ctx else [])
    api.post("/api/chat", json={"message": "hello", "context_id": ctx})
    assert auto_approve.has_read_private(ctx)


def test_legacy_pinned_onenote_pages_count(monkeypatch, api):
    import skills.context.state as pin_state
    from skills.onenote import state as onenote_state

    _hold_turns_open(monkeypatch)
    monkeypatch.setattr(pin_state, "get_pins", lambda *a, **k: [])
    monkeypatch.setitem(onenote_state.pinned_onenote_pages, "p1", {"title": "t", "page_id": "p1"})
    api.post("/api/chat", json={"message": "hello"})
    assert auto_approve.has_read_private("default")


def test_text_the_page_adds_to_the_instructions_counts(monkeypatch, api):
    _hold_turns_open(monkeypatch)
    ctx = _ctx()
    api.post("/api/chat", json={"message": "hello", "context_id": ctx, "system_prompt_suffix": "<h1>my widget</h1>"})
    assert auto_approve.has_read_private(ctx)


def test_editing_a_schedule_counts(monkeypatch, api):
    import schedule_edit

    async def chat_context(job_id):
        return "the job"

    monkeypatch.setattr(schedule_edit, "chat_context", chat_context)
    _hold_turns_open(monkeypatch)
    ctx = _ctx()
    api.post("/api/chat", json={"message": "hello", "context_id": ctx, "editing_schedule": "j1"})
    assert auto_approve.has_read_private(ctx)
