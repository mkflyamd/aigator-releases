"""What the AI Gator window shows beside the Remote control switch: held messages, lanes that failed, the last
few things done, and the Send anyway / Drop buttons that run the same code as the chat commands."""

import inspect

from fastapi import FastAPI
from fastapi.testclient import TestClient

from remote import loop as loop_module
from remote import runner as runner_module
from routes import remote_control
from tests.test_remote_arm import client, rc_config  # noqa: F401
from tests.test_remote_presence_queue import desk_for, eventually, idle_session, pump, w  # noqa: F401
from tests.test_remote_chat_window import say


async def held(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "a long message " + "x" * 80)
    await pump()
    return desk


async def test_a_held_message_shows_a_short_preview_only(w):
    await held(w)
    [item] = (await w.runner.overview())["held"]
    assert item["session_id"] == "pty:pty-1"
    assert item["preview"].startswith("a long message") and item["preview"].endswith("...")
    assert len(item["preview"]) <= runner_module.PREVIEW_CHARS


async def test_nothing_is_held_when_the_message_went_through(w):
    await idle_session(w)
    await say(w, "next")
    assert (await w.runner.overview())["held"] == []


async def test_send_anyway_from_the_window_is_the_same_as_the_chat_command(w):
    desk = await held(w)
    w.channel.posted.clear()
    assert await w.runner.resolve_held("send-anyway", "pty:pty-1") is True
    await pump()
    await w.settle()
    assert [text for _, text in w.host.delivered] == ["a long message " + "x" * 80]
    assert desk.forced == [True]
    assert (await w.runner.overview())["held"] == []
    assert w.channel.posted and w.channel.posted[0].endswith("Sent after the draft.")


async def test_drop_from_the_window_is_the_same_as_cancel(w):
    await held(w)
    w.channel.posted.clear()
    assert await w.runner.resolve_held("cancel", "pty:pty-1") is True
    await pump()
    await w.settle()
    assert w.host.delivered == []
    assert w.runner._outbox == {}
    assert (await w.runner.overview())["held"] == []
    assert w.channel.posted and "Dropped. Nothing was sent." in w.channel.posted[0]


async def test_resolving_with_nothing_held_does_nothing(w):
    await idle_session(w)
    assert await w.runner.resolve_held("send-anyway", "pty:pty-1") is False
    assert await w.runner.resolve_held("cancel", "nope") is False
    assert w.host.delivered == []


async def test_the_activity_keeps_the_last_three_newest_first(w):
    await idle_session(w)
    for text in ("one", "two", "three", "four"):
        await say(w, text)
    texts = [item["text"] for item in (await w.runner.overview())["activity"]]
    assert len(texts) == 3
    assert texts[0].startswith("Sent 'four'") and texts[2].startswith("Sent 'two'")


async def test_the_overview_merges_both_channels(w):
    class Stub:
        def __init__(self, over):
            self.over = over
            self.runner = self

        async def overview(self):
            return self.over

    one = {"needs_you": [], "failed": [], "held": [{"session_id": "a"}], "activity": [{"at": 1.0, "text": "a"}]}
    two = {"needs_you": [], "failed": [{"id": "f"}], "held": [], "activity": [{"at": 2.0, "text": "b"}]}
    loop_module._running[:] = [Stub(one), Stub(two)]
    try:
        merged = await loop_module.overview()
    finally:
        loop_module._running[:] = []
    assert merged["held"] == [{"session_id": "a"}] and merged["failed"] == [{"id": "f"}]
    assert [item["text"] for item in merged["activity"]] == ["b", "a"]


def test_the_status_route_carries_the_overview(client):
    c, _, _ = client
    body = c.get("/api/remote/status").json()
    assert {"state", "channels", "needs_you", "failed", "held", "activity"} <= set(body)


def test_the_status_route_runs_on_the_event_loop():
    # The overview reads state the loop mutates, so a threadpool route could see it change mid-read.
    assert inspect.iscoroutinefunction(remote_control.remote_status)


def test_the_held_route_is_refused_when_nothing_is_held(client):
    c, _, _ = client
    assert c.post("/api/remote/held/cancel", json={"session_id": "pty-1"}).status_code == 409


def test_the_held_route_only_takes_the_two_actions(client):
    c, _, _ = client
    assert c.post("/api/remote/held/explode", json={"session_id": "pty-1"}).status_code == 422


def test_the_held_route_needs_the_csrf_token(rc_config):
    app = FastAPI()
    app.include_router(remote_control.router)
    response = TestClient(app).post("/api/remote/held/cancel", json={"session_id": "pty-1"})
    assert response.status_code in (401, 403)
