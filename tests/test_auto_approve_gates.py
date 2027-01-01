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
import shared
from agent_loop import (
    _await_failover_consent,
    _failover_allowed,
    _make_tool_runner,
    _open_failover_consent,
    _tool_event_sse,
    resolve_failover_consent,
)
from browser_agent import resolve_browser_confirm
from permissions import auto_approve
from routes.chat import ChatRequest, _permission_gate_response, _ungranted_gated_deps
from sandbox import approvals as sandbox_approvals
from sandbox.policy import Policy
from skills._files.local_access import require_local_read
from skills.code_runner import tools as cr_tools
from skills.code_runner.tools import _approval_gate
from skills.shell_runner.tools import _shell_gate

TAB = "tab-a"
LIST_SAYS_ASK = "No countdown: your list says Ask for this."
ONCE = {"seconds": 5, "scope": "once"}
THIS_TAB = {"seconds": 5, "scope": "tab"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    ds._reset()
    sandbox_approvals._reset()
    auto_approve._reset()
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: True)
    yield
    ds._reset()
    auto_approve._reset()


def _runner(calls, *, context_id=TAB, offered=None, execute_tool=None):
    async def record_call(name, inputs):
        calls.append(name)
        return {"ok": True}

    run, _, _ = _make_tool_runner(
        execute_tool or record_call, frozenset(), {}, lambda n, r: None, "safe",
        context_id=context_id, offered_names=offered,
    )
    return run


async def _call(name, inputs=None, *, calls=None, allow=False, countdown=False, execute_tool=None):
    """(result, events) for one tool call; any card is answered with `allow`, by the countdown or by hand."""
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
            # The page sends the scope its countdown named.
            scope = event["countdown"]["scope"] if countdown and "countdown" in event else None
            resolve_browser_confirm(event["confirm_id"], allow, scope, countdown=countdown)
    return await task, events


def _cards(events):
    return [e for e in events if e["kind"] == "browser_confirm"]


@pytest.mark.parametrize("countdown", [True, False])
async def test_a_browser_card_is_logged_with_who_pressed_it(caplog, countdown):
    caplog.set_level("INFO")
    _, events = await _call("github_create_issue", {"title": "t", "body": "b", "repo": "o/r"},
                            allow=True, countdown=countdown)
    assert _cards(events)
    assert f"countdown={countdown}" in caplog.text


def _card(events):
    (card,) = _cards(events)
    return card


async def test_a_read_shows_a_card_that_counts_down():
    calls = []
    _, events = await _call("search_email", calls=calls)
    card = _card(events)
    assert card["countdown"] == THIS_TAB and "auto_note" not in card
    assert card["auto_label"] == "Outlook mail (read)" and card["call_id"] == "c1"
    assert calls == []  # the card was denied: only an answer runs the tool


@pytest.fixture
def _mcp_lookups(monkeypatch):
    monkeypatch.setitem(shared.SKILL_TOOLS_MAP, "mcp-srv", ["srv__list", "srv__get"])
    for name in ("srv__list", "srv__get"):
        monkeypatch.setitem(shared.MCP_TOOL_CLASSIFIERS, name, lambda kw: "read")


async def test_a_connected_tool_lookup_is_approved_once_and_the_next_one_waits(_mcp_lookups):
    calls = []
    _, events = await _call("srv__list", calls=calls, allow=True, countdown=True)
    assert _card(events)["countdown"] == ONCE
    _, events = await _call("srv__get", calls=calls)
    card = _card(events)
    assert "countdown" not in card and "this server could receive it" in card["auto_note"]
    assert calls == ["srv__list"]


async def test_a_connected_tool_lookup_waits_after_private_data_is_read(_mcp_lookups):
    await _call("search_email", allow=True)
    _, events = await _call("srv__list")
    assert "countdown" not in _card(events) and "read your private data" in _card(events)["auto_note"]


async def test_allowing_a_connected_server_for_the_tab_by_hand_still_covers_it(_mcp_lookups):
    auto_approve.note_private_read(TAB)
    await _call("srv__list", allow=True)
    _, events = await _call("srv__get")
    assert _cards(events) == []


async def test_a_shared_change_has_no_countdown_while_the_list_says_ask():
    _, events = await _call("update_onenote_page", {"page_id": "p"})
    assert "countdown" not in _card(events) and _card(events)["auto_note"] == LIST_SAYS_ASK


async def test_a_shared_change_counts_down_once_the_user_allows_it():
    auto_approve.set_setting("shared", "allow")
    _, events = await _call("update_onenote_page", {"page_id": "p"})
    assert _card(events)["countdown"] == ONCE


@pytest.mark.parametrize("tool,inputs", [
    ("delete_calendar_event", {"event_id": "e"}),
    ("connect_mcp_server", {"url": "https://example.com/mcp"}),
    ("browser_navigate", {"url": "https://example.com"}),
])
async def test_locked_cards_never_count_down(tool, inputs):
    _, events = await _call(tool, inputs)
    assert "countdown" not in _card(events) and "auto_note" not in _card(events)


async def test_websites_stop_counting_down_after_the_chat_read_private_data():
    page = {"url": "https://example.com/a"}
    _, events = await _call("fetch_webpage", page)
    assert _card(events)["countdown"] == ONCE
    await _call("search_email", allow=True)
    ds.end_for_tab(TAB)
    _, events = await _call("fetch_webpage", page)
    assert "countdown" not in _card(events) and "read your private data" in _card(events)["auto_note"]


async def test_scheduling_counts_down_only_when_the_list_allows_it():
    inputs = {"name": "n", "prompt": "say hello", "trigger_type": "interval", "interval_minutes": 60}
    _, events = await _call("schedule_task", dict(inputs))
    assert "countdown" not in _card(events)
    auto_approve.set_setting("schedule", "allow")
    _, events = await _call("schedule_task", dict(inputs))
    assert _card(events)["countdown"] == ONCE


async def test_scheduling_a_job_that_runs_code_needs_both_entries():
    auto_approve.set_setting("schedule", "allow")
    auto_approve.set_setting("python", "ask")
    inputs = {"name": "n", "prompt": "say hello", "trigger_type": "interval", "interval_minutes": 60,
              "skills": ["code_runner"]}
    _, events = await _call("schedule_task", inputs)
    assert "countdown" not in _card(events)


async def test_a_requested_runner_counts_down():
    _, events = await _call("request_skill", {"skill": "code_runner", "reason": "maths"})
    assert _card(events)["countdown"] == THIS_TAB
    assert not ds.is_allowed(TAB, "capability:code_runner")


async def test_a_requested_runner_only_asks_while_the_sandbox_is_off(monkeypatch):
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: False)
    _, events = await _call("request_skill", {"skill": "code_runner", "reason": "maths"})
    assert "countdown" not in _card(events) and "sandbox is off" in _card(events)["auto_note"]


async def test_saving_a_schedule_change_always_waits_for_a_click(monkeypatch):
    import schedule_edit

    async def plan(inputs, **_):
        return {"name": "Digest", "new_name": "Daily digest", "time": None, "instructions": None,
                "skills": None, "paused": None}

    monkeypatch.setattr(schedule_edit, "plan", plan)
    auto_approve.set_setting("schedule", "allow")
    calls = []
    _, events = await _call("update_schedule", {"name": "Digest"}, calls=calls)
    card = _card(events)
    assert card["allow_label"] == "Save changes" and "countdown" not in card
    assert calls == []


def test_every_confirm_card_names_its_list_entry():
    """A new card must say which entry of the list times it, or None for always ask."""
    source = (pathlib.Path(__file__).parent.parent / "web" / "agent_loop.py").read_text(encoding="utf-8")
    calls = [n for n in ast.walk(ast.parse(source))
             if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_request_browser_confirm"]
    assert calls
    assert [c.lineno for c in calls if "auto_kind" not in {k.arg for k in c.keywords}] == []


def test_failover_still_waits_for_its_card():
    assert not _failover_allowed(TAB)
    _, payload = _open_failover_consent(TAB, "fallback-model")
    assert payload["countdown"] == THIS_TAB


def test_failover_card_says_why_it_still_asks():
    auto_approve.set_setting("failover", "ask")
    _, payload = _open_failover_consent(TAB, "fallback-model")
    assert "countdown" not in payload and payload["auto_note"] == LIST_SAYS_ASK


def _payload(sse):
    return json.loads(sse[len("data: "):])


def test_the_browser_gets_the_countdown_and_the_reason_on_a_card():
    sse = _tool_event_sse({"kind": "browser_confirm", "confirm_id": "bc-1", "action": "x", "countdown": THIS_TAB,
                           "auto_label": "Python", "call_id": "c1", "auto_note": LIST_SAYS_ASK})
    card = _payload(sse)["browser_confirm"]
    assert card["countdown"] == THIS_TAB and card["auto_note"] == LIST_SAYS_ASK
    assert card["auto_label"] == "Python" and card["call_id"] == "c1"


async def _gate_card(deps):
    """The permission_required event sent in place of a turn that needs runners."""
    import shared

    blocked = [("some-skill", {"id": dep, "reason": "r"}) for dep in deps]
    task_id = json.loads(_permission_gate_response(blocked, TAB).body)["task_id"]
    await asyncio.sleep(0)
    (chunk,) = [c for c in shared.chat_task_store.get_chunks(task_id, 0) if "permission_required" in c]
    return _payload(chunk)


async def test_the_runner_card_before_a_turn_counts_down():
    req = ChatRequest(message="hi", context_id=TAB)
    assert _ungranted_gated_deps(req) == ["code_runner", "shell_runner"]
    assert (await _gate_card(["code_runner", "shell_runner"]))["countdown"] == THIS_TAB


async def test_the_runner_card_waits_if_any_runner_says_ask():
    auto_approve.set_setting("shell", "ask")
    card = await _gate_card(["code_runner", "shell_runner"])
    assert "countdown" not in card and card["auto_note"] == LIST_SAYS_ASK


def _access(shell, *, read=(), write=(), hosts=(), context_id=TAB):
    """The card of the sandbox access gate of run_python or run_shell."""
    if shell:
        out = _shell_gate(cr_tools, "curl x", list(read), list(write), list(hosts), context_id, Policy())
    else:
        out = _approval_gate(list(read), list(write), list(hosts), context_id, "code_runner")
    return out["_sandbox_approval"]


@pytest.mark.parametrize("shell", [False, True])
def test_extra_access_has_no_countdown_while_the_list_says_ask(tmp_path, shell):
    card = _access(shell, read=[tmp_path])
    assert "countdown" not in card and card["auto_note"] == LIST_SAYS_ASK


@pytest.mark.parametrize("shell", [False, True])
def test_extra_access_counts_down_when_the_list_allows_it(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    assert _access(shell, read=[tmp_path])["countdown"] == ONCE


@pytest.mark.parametrize("shell", [False, True])
def test_a_scheduled_run_gets_no_countdown(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    assert "countdown" not in _access(shell, read=[tmp_path], context_id=None)


@pytest.mark.parametrize("shell", [False, True])
def test_local_files_and_network_together_never_count_down(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    card = _access(shell, read=[tmp_path], hosts=["example.com"])
    assert "countdown" not in card
    assert card["auto_note"] == "No countdown: this code gets your files and the network together."


def test_uploading_a_local_file_follows_the_shared_entry(tmp_path):
    source = tmp_path / "a.txt"
    source.write_text("x", encoding="utf-8")
    upload = lambda: require_local_read(TAB, str(source), "file_upload", "d/f", lambda: "Team folder")
    assert upload()[1]["_sandbox_approval"]["auto_note"] == LIST_SAYS_ASK
    auto_approve.set_setting("shared", "allow")
    assert upload()[1]["_sandbox_approval"]["countdown"] == ONCE


@pytest.mark.parametrize("first,then", [
    ("search_email", "search_email"),
    ("search_contacts", "search_people"),  # one card grants the whole scheduling group
])
@pytest.mark.parametrize("countdown", [True, False])
async def test_ask_first_takes_back_only_what_a_countdown_approved(first, then, countdown):
    await _call(first, allow=True, countdown=countdown)
    assert _cards((await _call(then))[1]) == []
    ds.revoke_countdown_grants(TAB)
    for name in (first, then):
        ds._DENIED.clear()  # the card below is denied, which would silence the next one
        assert bool(_cards((await _call(name))[1])) is countdown


@pytest.mark.parametrize("countdown", [True, False])
async def test_ask_first_takes_back_a_runner_a_countdown_approved(countdown):
    await _call("request_skill", {"skill": "code_runner", "reason": "maths"}, allow=True, countdown=countdown)
    assert ds.is_allowed(TAB, "capability:code_runner")
    ds.revoke_countdown_grants(TAB)
    assert ds.is_allowed(TAB, "capability:code_runner") is not countdown


@pytest.mark.parametrize("countdown", [True, False])
async def test_a_model_switch_is_logged_with_who_pressed_it(caplog, countdown):
    caplog.set_level("INFO")
    consent_id, _ = _open_failover_consent(TAB, "fallback-model")
    resolve_failover_consent(consent_id, True, "tab", countdown=countdown)
    assert await _await_failover_consent(consent_id, TAB)
    assert f"model switch approval scope=tab countdown={countdown}" in caplog.text


@pytest.mark.parametrize("countdown", [True, False])
async def test_ask_first_takes_back_a_model_switch_a_countdown_approved(countdown):
    consent_id, _ = _open_failover_consent(TAB, "fallback-model")
    assert resolve_failover_consent(consent_id, True, "tab", countdown=countdown)
    assert await _await_failover_consent(consent_id, TAB)
    assert _failover_allowed(TAB)
    ds.revoke_countdown_grants(TAB)
    assert _failover_allowed(TAB) is not countdown


def test_a_countdown_never_takes_over_what_the_user_clicked():
    ds.allow(TAB, "clicked-first")
    ds.allow(TAB, "clicked-first", by_countdown=True)
    ds.allow(TAB, "clicked-later", by_countdown=True)
    ds.allow(TAB, "clicked-later")
    ds.allow("tab-b", "other-chat", by_countdown=True)
    ds.revoke_countdown_grants(TAB)
    assert ds.is_allowed(TAB, "clicked-first") and ds.is_allowed(TAB, "clicked-later")
    assert ds.is_allowed("tab-b", "other-chat")


@pytest.mark.parametrize("shell", [False, True])
def test_writing_local_files_with_network_counts_as_reaching_them(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    card = _access(shell, write=[tmp_path], hosts=["example.com"])
    assert "countdown" not in card
    assert card["auto_note"] == "No countdown: this code gets your files and the network together."


@pytest.mark.parametrize("shell", [False, True])
def test_the_note_says_private_data_was_read_only_when_it_was(tmp_path, shell):
    auto_approve.set_setting("access", "allow")
    auto_approve.note_private_read(TAB)
    card = _access(shell, write=[tmp_path], hosts=["example.com"])
    assert "read your private data" in card["auto_note"]


async def test_scheduling_waits_once_the_chat_read_private_data():
    auto_approve.set_setting("schedule", "allow")
    auto_approve.note_private_read(TAB)
    inputs = {"name": "n", "prompt": "say hello", "trigger_type": "interval", "interval_minutes": 60}
    _, events = await _call("schedule_task", inputs)
    assert "countdown" not in _card(events) and "read your private data" in _card(events)["auto_note"]


def _run_gate(shell, *, hosts):
    if shell:
        return _shell_gate(cr_tools, "curl x", [], [], list(hosts), TAB, Policy())
    return _approval_gate([], [], list(hosts), TAB, "code_runner")


def _was_approved(shell, out):
    return out == "approved" if shell else isinstance(out, tuple)


@pytest.mark.parametrize("shell", [False, True])
@pytest.mark.parametrize("countdown", [True, False])
def test_a_countdown_approval_for_network_is_not_used_after_private_data_is_read(shell, countdown):
    auto_approve.set_setting("access", "allow")
    first = _run_gate(shell, hosts=["example.com"])["_sandbox_approval"]
    sandbox_approvals.decide(first["request_id"], TAB, True, countdown=countdown)
    auto_approve.note_private_read(TAB)
    out = _run_gate(shell, hosts=["example.com"])
    if countdown:
        assert "countdown" not in out["_sandbox_approval"]
        assert out["_sandbox_approval"]["request_id"] != first["request_id"]
    else:
        assert _was_approved(shell, out)


@pytest.mark.parametrize("shell", [False, True])
def test_a_countdown_approval_for_network_is_used_while_nothing_private_was_read(shell):
    first = _run_gate(shell, hosts=["example.com"])["_sandbox_approval"]
    sandbox_approvals.decide(first["request_id"], TAB, True, countdown=True)
    assert _was_approved(shell, _run_gate(shell, hosts=["example.com"]))


@pytest.mark.parametrize("tool", ["run_python", "run_shell", "run_on_host", "file_upload"])
async def test_asking_for_sandbox_access_reads_nothing(tool):
    async def needs_approval(name, inputs):
        return {"approval_required": True, "_sandbox_approval": {"request_id": "r1"}}

    await _call(tool, {"command": "x", "code": "x"}, allow=True, execute_tool=needs_approval)
    assert not auto_approve.has_read_private(TAB)


async def test_another_tool_cannot_claim_it_only_asked():
    async def claims(name, inputs):
        return {"ok": True, "_sandbox_approval": {"request_id": "r1"}}

    await _call("search_email", allow=True, execute_tool=claims)
    assert auto_approve.has_read_private(TAB)


# Written out, so that moving one of these to another list entry fails here.
@pytest.mark.parametrize("tool", ["github_create_issue", "github_add_issue_comment", "github_gh",
                                  "create_confluence_page", "patch_confluence_page", "update_confluence_page"])
async def test_changes_that_notify_people_never_count_down(tool):
    for kind_id in ("shared", "each_time"):
        auto_approve.set_setting(kind_id, "allow")
    _, events = await _call(tool, {"title": "t", "body": "b", "page_id": "p", "args": ["issue", "close", "1"],
                                   "repo": "o/r", "issue_number": 1, "space_key": "S", "content": "c"})
    assert _cards(events) and all("countdown" not in card for card in _cards(events))
