import ast
import asyncio
import json
import pathlib
import sys
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest

import app  # noqa: F401  (builds the tool registry)
import data_sources as ds
from agent_loop import _failover_allowed, _make_tool_runner, _open_failover_consent, _tool_event_sse
from browser_agent import resolve_browser_confirm
from permissions import auto_approve
from routes.chat import ChatRequest, _ungranted_gated_deps
from sandbox.policy import Policy
from skills._files.local_access import require_local_read
from skills.code_runner import tools as cr_tools
from skills.code_runner.tools import _approval_gate
from skills.shell_runner.tools import _shell_gate

TAB = "tab-a"
LIST_SAYS_ASK = "Still asking: your auto-approve list says Ask for this."


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ds._reset()
    auto_approve._reset()
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: True)
    yield
    ds._reset()
    auto_approve._reset()


@pytest.fixture
def on():
    auto_approve.turn_on(TAB)


def _runner(calls, *, context_id=TAB, offered=None, execute_tool=None):
    async def record_call(name, inputs):
        calls.append(name)
        return {"ok": True}

    run, _, _ = _make_tool_runner(
        execute_tool or record_call, frozenset(), {}, lambda n, r: None, "safe",
        context_id=context_id, offered_names=offered,
    )
    return run


async def _call(name, inputs=None, *, calls=None, allow=False, execute_tool=None):
    """(result, events) for one tool call; any card is answered with `allow`."""
    queue, events = asyncio.Queue(), []
    run = _runner(calls if calls is not None else [], execute_tool=execute_tool)
    task = asyncio.ensure_future(run(SimpleNamespace(id="c1", name=name, inputs=inputs or {}), queue))
    while not (task.done() and queue.empty()):
        try:
            event = await asyncio.wait_for(queue.get(), 0.05)
        except asyncio.TimeoutError:
            continue
        events.append(event)
        if event["kind"] == "browser_confirm":
            resolve_browser_confirm(event["confirm_id"], allow)
    return await task, events


def _cards(events):
    return [e for e in events if e["kind"] == "browser_confirm"]


async def test_off_still_asks():
    _, events = await _call("search_email")
    assert len(_cards(events)) == 1
    assert "auto_note" not in _cards(events)[0]


async def test_on_reads_without_a_card_and_saves_nothing(on):
    calls = []
    result, events = await _call("search_email", calls=calls)
    assert calls == ["search_email"] and _cards(events) == []
    assert not ds.is_allowed(TAB, "data:Outlook mail:read")
    assert result["_permission_telemetry"] == {"approval": "auto", "categories": ["Outlook mail (read)"]}
    assert {"kind": "auto_approved", "call_id": "c1", "labels": ["Outlook mail (read)"]} in events
    auto_approve.turn_off(TAB)
    _, events = await _call("search_email")
    assert len(_cards(events)) == 1


async def test_a_shared_change_asks_while_the_list_says_ask(on):
    calls = []
    _, events = await _call("update_onenote_page", {"page_id": "p"}, calls=calls)
    assert [c["auto_note"] for c in _cards(events)] == [LIST_SAYS_ASK]
    assert calls == []


async def test_a_shared_change_runs_once_the_user_allows_it(on):
    auto_approve.set_setting("shared", "allow")
    calls = []
    _, events = await _call("update_onenote_page", {"page_id": "p"}, calls=calls)
    assert calls == ["update_onenote_page"] and _cards(events) == []


@pytest.mark.parametrize("tool,inputs", [
    ("delete_calendar_event", {"event_id": "e"}),
    ("connect_mcp_server", {"url": "https://example.com/mcp"}),
    ("browser_navigate", {"url": "https://example.com"}),
])
async def test_locked_cards_still_ask(on, tool, inputs):
    calls = []
    _, events = await _call(tool, inputs, calls=calls)
    assert len(_cards(events)) == 1 and calls == []
    assert "auto_note" not in _cards(events)[0]


async def test_a_refused_source_stays_refused_when_turned_on():
    calls = []
    await _call("jira_search", calls=calls)
    auto_approve.turn_on(TAB)
    result, events = await _call("jira_search", calls=calls)
    assert result["error"] == "data_source_denied" and calls == [] and _cards(events) == []


async def test_websites_ask_after_the_chat_read_private_data(on):
    calls = []
    page = {"url": "https://example.com/a"}
    _, events = await _call("fetch_webpage", page, calls=calls)
    assert _cards(events) == []
    await _call("search_email", calls=calls)
    _, events = await _call("fetch_webpage", page)
    assert "read your private data" in _cards(events)[0]["auto_note"]


async def test_a_read_made_before_turning_on_counts_too():
    await _call("search_email", allow=True)
    auto_approve.turn_on(TAB)
    _, events = await _call("fetch_webpage", {"url": "https://example.com/a"})
    assert len(_cards(events)) == 1


async def test_scheduling_asks_unless_the_list_allows_it(on):
    inputs = {"name": "n", "prompt": "say hello", "trigger_type": "interval", "interval_minutes": 60}
    _, events = await _call("schedule_task", dict(inputs))
    assert len(_cards(events)) == 1
    auto_approve.set_setting("schedule", "allow")
    calls = []
    _, events = await _call("schedule_task", dict(inputs), calls=calls)
    assert _cards(events) == [] and calls == ["schedule_task"]


async def test_scheduling_a_job_that_runs_code_needs_both_entries(on):
    auto_approve.set_setting("schedule", "allow")
    auto_approve.set_setting("python", "ask")
    inputs = {"name": "n", "prompt": "say hello", "trigger_type": "interval", "interval_minutes": 60,
              "skills": ["code_runner"]}
    _, events = await _call("schedule_task", inputs)
    assert len(_cards(events)) == 1


async def test_a_requested_runner_is_granted_without_a_card(on):
    result, events = await _call("request_skill", {"skill": "code_runner", "reason": "maths"})
    assert result["granted"] is True and _cards(events) == []
    assert not ds.is_allowed(TAB, "capability:code_runner")


async def test_a_requested_runner_asks_while_the_sandbox_is_off(on, monkeypatch):
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: False)
    _, events = await _call("request_skill", {"skill": "code_runner", "reason": "maths"})
    assert "sandbox is off" in _cards(events)[0]["auto_note"]


def test_every_confirm_card_names_its_list_entry():
    """A new card must say which entry of the list answers it, or None for always ask."""
    source = (pathlib.Path(__file__).parent.parent / "web" / "agent_loop.py").read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(source))
             if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_request_browser_confirm"]
    assert calls
    assert [c.lineno for c in calls if "auto_kind" not in {k.arg for k in c.keywords}] == []


def test_failover_switches_without_a_card_when_the_list_allows_it(on):
    assert _failover_allowed(TAB)
    assert not _failover_allowed("tab-b")
    assert not _failover_allowed(None)


def test_failover_card_says_why_it_still_asks(on):
    auto_approve.set_setting("failover", "ask")
    assert not _failover_allowed(TAB)
    _, payload = _open_failover_consent(TAB, "fallback-model")
    assert payload["auto_note"] == LIST_SAYS_ASK


def _payload(sse):
    return json.loads(sse[len("data: "):])


def test_the_browser_is_told_what_ran_without_asking():
    sse = _tool_event_sse({"kind": "auto_approved", "call_id": "c1", "labels": ["Python"]})
    assert _payload(sse) == {"auto_approved": {"call_id": "c1", "labels": ["Python"]}}


def test_the_browser_gets_the_reason_on_a_card():
    sse = _tool_event_sse({"kind": "browser_confirm", "confirm_id": "bc-1", "action": "x", "auto_note": LIST_SAYS_ASK})
    assert _payload(sse)["browser_confirm"]["auto_note"] == LIST_SAYS_ASK


def test_a_covered_runner_does_not_hold_the_message_for_a_card():
    req = ChatRequest(message="hi", context_id=TAB)
    assert _ungranted_gated_deps(req) == ["code_runner", "shell_runner"]
    auto_approve.turn_on(TAB)
    assert _ungranted_gated_deps(req) == []
    assert not ds.is_allowed(TAB, "capability:code_runner")
    auto_approve.set_setting("shell", "ask")
    assert _ungranted_gated_deps(req) == ["shell_runner"]


async def test_a_runner_used_without_a_grant_is_named(on):
    result, events = await _call("run_python", {"code": "1"})
    assert {"kind": "auto_approved", "call_id": "c1", "labels": ["Python"]} in events


async def test_a_runner_the_user_granted_is_not_named(on):
    ds.allow(TAB, "capability:code_runner")
    _, events = await _call("run_python", {"code": "1"})
    assert [e for e in events if e["kind"] == "auto_approved"] == []


def _access(shell, *, read=(), hosts=(), context_id=TAB):
    """The sandbox access gate of run_python or run_shell: its card, or how the access was approved."""
    if shell:
        out = _shell_gate(cr_tools, "curl x", list(read), [], list(hosts), context_id, Policy())
        return out["_sandbox_approval"] if isinstance(out, dict) else out
    out = _approval_gate(list(read), [], list(hosts), context_id, "code_runner")
    return out["_sandbox_approval"] if isinstance(out, dict) else out[3]


@pytest.mark.parametrize("shell", [False, True])
def test_extra_access_asks_while_the_list_says_ask(on, tmp_path, shell):
    assert _access(shell, read=[tmp_path])["auto_note"] == LIST_SAYS_ASK


@pytest.mark.parametrize("shell", [False, True])
def test_extra_access_runs_when_the_list_allows_it(on, tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    with auto_approve.collecting() as used:
        assert _access(shell, read=[tmp_path]) == "auto"
    assert used == ["Extra folders or network"]


@pytest.mark.parametrize("shell", [False, True])
def test_a_scheduled_run_gets_no_extra_access(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    assert "request_id" in _access(shell, read=[tmp_path], context_id=None)


@pytest.mark.parametrize("shell", [False, True])
def test_network_access_asks_after_private_data_was_read(on, shell):
    auto_approve.set_setting("access", "allow")
    assert _access(shell, hosts=["example.com"]) == "auto"
    auto_approve.note_private_read(TAB)
    assert "read your private data" in _access(shell, hosts=["example.com"])["auto_note"]


@pytest.mark.parametrize("shell", [False, True])
def test_local_files_and_network_together_still_ask(on, tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    card = _access(shell, read=[tmp_path], hosts=["example.com"])
    assert "read your private data" in card["auto_note"]


def test_uploading_a_local_file_follows_the_shared_entry(on, tmp_path):
    source = tmp_path / "a.txt"
    source.write_text("x", encoding="utf-8")
    upload = lambda: require_local_read(TAB, str(source), "file_upload", "d/f", lambda: "Team folder")
    assert upload()[1]["_sandbox_approval"]["auto_note"] == LIST_SAYS_ASK
    auto_approve.set_setting("shared", "allow")
    with auto_approve.collecting() as used:
        assert upload()[1] is None
    assert used == ["File upload (change)"]


async def test_what_a_tool_answers_itself_is_reported(on):
    async def execute_tool(name, inputs):
        await asyncio.to_thread(auto_approve.record, "Extra folders or network")
        return {"ok": True}

    auto_approve.set_setting("shared", "allow")
    result, events = await _call("update_onenote_page", {"page_id": "p"}, execute_tool=execute_tool)
    assert {"kind": "auto_approved", "call_id": "c1",
            "labels": ["OneNote (change)", "Extra folders or network"]} in events
