import asyncio
from types import SimpleNamespace

import pytest

import app  # noqa: F401  (builds the tool registry)
import agent_loop
import data_sources as ds
from agent_loop import _make_tool_runner
from browser_agent import resolve_browser_confirm


@pytest.fixture(autouse=True)
def _fresh():
    ds._reset()
    yield
    ds._reset()


def _tc(name, inputs=None, call_id="c1"):
    return SimpleNamespace(id=call_id, name=name, inputs=inputs or {})


def _runner(calls, *, context_id="tab-a", offered=None, result=None, user_text=""):
    async def execute_tool(name, inputs):
        calls.append(name)
        return dict(result) if result is not None else {"ok": True}

    run, _, _ = _make_tool_runner(
        execute_tool, frozenset(), {}, lambda n, r: None, "safe",
        context_id=context_id, offered_names=offered, user_text=user_text,
    )
    return run


async def _answer(queue, allow, cards=None):
    while True:
        evt = await asyncio.wait_for(queue.get(), 5)
        if evt["kind"] == "browser_confirm":
            if cards is not None:
                cards.append(evt)
            resolve_browser_confirm(evt["confirm_id"], allow)
            return


async def test_a_tool_that_was_not_offered_is_rejected():
    calls = []
    run = _runner(calls, offered=frozenset({"read_email"}))
    res = await run(_tc("search_email"), asyncio.Queue())
    assert res["error"] == "tool_not_offered"
    assert calls == []


async def test_first_use_of_a_source_asks_then_remembers_for_the_tab():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls)
    res, _ = await asyncio.gather(run(_tc("search_email"), q), _answer(q, True, cards))
    assert res.get("ok") is True and calls == ["search_email"]
    assert cards[0]["title"] == "Allow access to Outlook mail?"
    assert cards[0]["allow_label"] == "Allow for this tab" and cards[0]["deny_label"] == "Deny"
    assert ds.is_allowed("tab-a", "data:Outlook mail:read")
    await asyncio.wait_for(run(_tc("read_email", call_id="c2"), asyncio.Queue()), 5)  # no card, would hang
    assert calls == ["search_email", "read_email"]


async def test_deny_returns_an_error_and_does_not_run_the_tool():
    calls, q = [], asyncio.Queue()
    run = _runner(calls)
    res, _ = await asyncio.gather(run(_tc("jira_search"), q), _answer(q, False))
    assert res["error"] == "data_source_denied" and "Jira" in res["source"]
    assert "do not retry" in res["hint"].lower()
    assert calls == []
    assert not ds.is_allowed("tab-a", "data:Jira:read")


async def test_a_denied_source_is_not_asked_again_straight_away():
    calls, q = [], asyncio.Queue()
    run = _runner(calls)
    await asyncio.gather(run(_tc("jira_search"), q), _answer(q, False))
    again = await asyncio.wait_for(run(_tc("jira_get_issue", call_id="c2"), asyncio.Queue()), 5)
    assert again["error"] == "data_source_denied"


async def test_another_tab_must_ask_again():
    ds.allow("tab-a", "data:Slack:read")
    calls, q = [], asyncio.Queue()
    run = _runner(calls, context_id="tab-b")
    res, _ = await asyncio.gather(run(_tc("slack_search_users"), q), _answer(q, True))
    assert res.get("ok") is True
    assert ds.is_allowed("tab-b", "data:Slack:read")


async def test_parallel_calls_to_one_new_source_share_one_card():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls)
    await asyncio.gather(
        run(_tc("search_email", call_id="a"), q),
        run(_tc("read_email", call_id="b"), q),
        _answer(q, True, cards),
    )
    assert len(cards) == 1 and sorted(calls) == ["read_email", "search_email"]


async def test_an_unanswered_card_expires_as_a_denial(monkeypatch):
    monkeypatch.setattr(agent_loop, "_CONFIRM_TIMEOUT_S", 0.05)
    calls = []
    res = await _runner(calls)(_tc("search_email"), asyncio.Queue())
    assert res["error"] == "data_source_denied" and calls == []


async def test_an_expired_card_tells_the_screen_to_drop_it(monkeypatch):
    monkeypatch.setattr(agent_loop, "_CONFIRM_TIMEOUT_S", 0.05)
    q = asyncio.Queue()
    await _runner([])(_tc("search_email"), q)
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    card = next(e for e in events if e["kind"] == "browser_confirm")
    expired = [e for e in events if e["kind"] == "browser_confirm_expired"]
    assert [e["confirm_id"] for e in expired] == [card["confirm_id"]]


async def test_an_answered_card_is_not_reported_expired():
    q = asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("search_email"), q), _answer(q, True))
    assert all(e["kind"] != "browser_confirm_expired" for e in list(q._queue))


def test_resolving_an_unknown_confirm_id_reports_it_was_not_pending():
    assert resolve_browser_confirm("no-such-id", True) is False


async def test_the_confirm_routes_say_when_the_card_has_expired():
    from routes.tasks import browser_confirm_allow, browser_confirm_cancel

    assert await browser_confirm_allow("no-such-id") == {"ok": False, "expired": True}
    assert await browser_confirm_cancel("no-such-id") == {"ok": False, "expired": True}


async def test_the_confirm_route_still_answers_a_pending_card():
    from routes.tasks import browser_confirm_allow

    calls, q = [], asyncio.Queue()
    run = _runner(calls)

    async def click():
        while True:
            evt = await asyncio.wait_for(q.get(), 5)
            if evt["kind"] == "browser_confirm":
                return await browser_confirm_allow(evt["confirm_id"])

    res, reply = await asyncio.gather(run(_tc("search_email"), q), click())
    assert reply == {"ok": True} and res.get("ok") is True


async def test_the_confirm_route_passes_the_chosen_scope_to_the_gate():
    import permissions
    from routes.tasks import ConfirmScope, browser_confirm_allow

    q = asyncio.Queue()

    async def click():
        while True:
            evt = await asyncio.wait_for(q.get(), 5)
            if evt["kind"] == "browser_confirm":
                return await browser_confirm_allow(evt["confirm_id"], ConfirmScope(scope="always"))

    res, reply = await asyncio.gather(_runner([])(_tc("search_email"), q), click())
    assert reply == {"ok": True} and res.get("ok") is True
    assert permissions.decision("tab-z", "data:Outlook mail:read") == "allow"


async def test_no_card_without_a_tab_or_for_tools_with_no_source():
    calls = []
    res = await asyncio.wait_for(_runner(calls, context_id=None)(_tc("search_email"), asyncio.Queue()), 5)
    assert res.get("ok") is True
    res = await asyncio.wait_for(_runner(calls)(_tc("create_docx"), asyncio.Queue()), 5)
    assert res.get("ok") is True


async def test_a_new_website_host_asks_and_the_card_names_the_host():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls)
    res, _ = await asyncio.gather(
        run(_tc("fetch_webpage", {"url": "https://docs.example.com/a"}), q), _answer(q, True, cards)
    )
    assert "docs.example.com" in cards[0]["title"] and res.get("ok") is True
    assert "https://docs.example.com/a" in cards[0]["action"]
    # a second page on the same host needs no card
    await asyncio.wait_for(run(_tc("fetch_webpage", {"url": "https://docs.example.com/b"}, "c2"), asyncio.Queue()), 5)


@pytest.mark.parametrize("url", ["https://docs.example.com/p?d=" + "a" * 400, "https://10.0.0.5/" + "a" * 400])
async def test_an_over_long_fetch_url_is_refused_without_asking_the_user(url):
    calls = []
    q = asyncio.Queue()
    res = await asyncio.wait_for(_runner(calls)(_tc("fetch_webpage", {"url": url}), q), 5)
    assert res["error"].startswith("Blocked:") and calls == []
    assert q.get_nowait()["kind"] == "tool_result"
    assert q.empty(), "no confirm card for a target that is refused anyway"
    assert not ds.is_allowed("tab-a", "web:" + url.split("/")[2].split(":")[0])


def test_offered_names_reads_both_tool_shapes():
    tools = [{"name": "a"}, {"type": "function", "function": {"name": "b"}}, "junk"]
    assert agent_loop._offered_tool_names(tools) == frozenset({"a", "b"})
    assert agent_loop._offered_tool_names([]) == frozenset()


class _EndTurnProvider:
    context_window = 200_000

    async def stream_turn(self, model, system, msgs, tools):
        yield {"type": "done", "stop_reason": "end_turn", "text": "", "thinking": "", "usage": {},
               "raw_content": [], "tool_calls": []}

    def normalize_tool_schema(self, tool):
        return tool

    def build_assistant_message(self, raw_content):
        return {"role": "assistant", "content": raw_content}

    def build_tool_result_message(self, tool_calls, results):
        return {"role": "user", "content": []}


@pytest.mark.parametrize("loop", [agent_loop._single_agent_loop, agent_loop.run_three_agent_loop],
                         ids=["single-agent", "three-agent"])
async def test_both_loops_hand_the_runner_the_tab_and_the_offered_tools(loop, monkeypatch):
    seen = []
    real_make_runner = agent_loop._make_tool_runner

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real_make_runner(*args, **kwargs)

    monkeypatch.setattr(agent_loop, "_make_tool_runner", spy)
    tools = [{"name": "read_note", "description": "", "input_schema": {"type": "object", "properties": {}}}]

    async for _ in loop(_EndTurnProvider(), "m", "s", [{"role": "user", "content": "hi"}], tools,
                        lambda *a, **k: None, set(), {}, lambda *a, **k: None, "safe", context_id="tab-1"):
        pass

    assert seen
    assert {kw["context_id"] for kw in seen} == {"tab-1"}
    assert {kw["offered_names"] for kw in seen} == {frozenset({"read_note"})}


# ── schedule_task needs a per-call card, and is refused in unattended runs ────

_SCHED = {
    "name": "Inbox sweep", "prompt": "x" * 400, "trigger_type": "date",
    "run_date": "2026-10-08T09:00:00", "skills": ["email", "calendar"],
}


async def test_schedule_task_shows_a_card_with_the_job_details_before_creating_anything():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls)

    async def _check_then_allow():
        while True:
            evt = await asyncio.wait_for(q.get(), 5)
            if evt["kind"] == "browser_confirm":
                cards.append(evt)
                assert calls == []  # nothing created while the card is open
                resolve_browser_confirm(evt["confirm_id"], True)
                return

    res, _ = await asyncio.gather(run(_tc("schedule_task", _SCHED), q), _check_then_allow())
    assert res.get("ok") is True and calls == ["schedule_task"]
    card = cards[0]
    assert card["title"] == "Allow AI Gator to schedule a task?"
    assert card["allow_label"] == "Allow" and card["deny_label"] == "Deny"
    for part in ("Inbox sweep", "When: Once on 8 Oct", "at 9:00", "email", "calendar"):
        assert part in card["action"]
    assert "x" * 300 in card["action"] and "x" * 301 not in card["action"]


async def test_schedule_task_card_names_cron_and_interval_triggers():
    cards = []
    for inputs, expect in (
        ({"name": "n", "prompt": "p", "trigger_type": "cron", "cron_day_of_week": "mon", "cron_hour": 9,
          "cron_minute": 30, "skills": ["email"]}, ["When: Every Monday at 9:30"]),
        ({"name": "n", "prompt": "p", "trigger_type": "interval", "interval_minutes": 15,
          "skills": ["email"]}, ["When: Every 15 minutes"]),
    ):
        q = asyncio.Queue()
        await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, True, cards))
        for part in expect:
            assert part in cards[-1]["action"]


async def test_schedule_task_is_asked_every_time_not_remembered_for_the_tab():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls)
    await asyncio.gather(run(_tc("schedule_task", _SCHED), q), _answer(q, True, cards))
    await asyncio.gather(run(_tc("schedule_task", _SCHED, "c2"), q), _answer(q, True, cards))
    assert len(cards) == 2 and calls == ["schedule_task", "schedule_task"]


async def test_denying_schedule_task_creates_nothing_and_tells_the_model():
    calls, q = [], asyncio.Queue()
    res, _ = await asyncio.gather(_runner(calls)(_tc("schedule_task", _SCHED), q), _answer(q, False))
    assert res["error"] == "schedule_not_approved" and calls == []
    assert "did not" in res["hint"].lower()


_TRANSCRIPT_SCHED = {
    "name": "Weekly transcripts", "trigger_type": "cron", "cron_day_of_week": "fri", "cron_hour": 12,
    "prompt": "For each meeting that has a transcript, save the original VTT to OneDrive.",
    "skills": ["calendar", "onedrive"],
}


async def _schedule_card(inputs):
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    return cards[0]["action"]


async def test_schedule_card_lists_each_skill_with_what_it_does():
    action = await _schedule_card(_TRANSCRIPT_SCHED)
    assert "  - calendar:" in action and "  - onedrive:" in action
    assert "not an installed skill" not in action


async def test_a_skill_name_made_from_a_file_type_is_corrected_before_the_job_is_made():
    inputs = {**_SCHED, "skills": ["pptx"], "prompt": "Update the deck"}
    action = await _schedule_card(inputs)
    assert inputs["skills"] == ["ppt"]
    assert "  - ppt:" in action and "  - pptx" not in action and "not an installed skill" not in action


async def test_everyday_wording_does_not_add_word_to_a_job():
    inputs = {**_SCHED, "skills": ["onedrive"],
              "prompt": "Add a line in the form 'Count: 2' to the table on the last slide of deck.pptx"}
    action = await _schedule_card(inputs)
    assert "docx" not in inputs["skills"] and "docx" not in action
    assert "ppt" in inputs["skills"]


async def test_a_skill_the_instructions_name_is_added_to_the_job_and_shown_on_the_card():
    # A job runs unattended and cannot request a skill later, so it must start with every skill it needs.
    inputs = dict(_TRANSCRIPT_SCHED)
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    assert "teams" in inputs["skills"] and inputs["skills"][:2] == ["calendar", "onedrive"]
    assert "  - teams:" in cards[0]["action"]
    # "transcript" contains the word "script": the code runner stays off the job and the card says so.
    left_out = [x for x in cards[0]["action"].splitlines() if x.startswith("Mentioned in the instructions but NOT included")]
    assert len(left_out) == 1 and "code_runner" in left_out[0] and "teams" not in left_out[0]
    assert "code_runner" not in inputs["skills"]


async def test_an_installed_skill_the_prompt_names_is_added_first(monkeypatch):
    import shared
    monkeypatch.setitem(shared.SKILL_PROMPTS, "nightly-digest-skill", "steps")
    inputs = {**_TRANSCRIPT_SCHED, "prompt": "Run the nightly-digest-skill skill for the past 7 days.", "skills": ["calendar"]}
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    assert inputs["skills"] == ["nightly-digest-skill", "calendar"]  # "run" in the prompt does not add code_runner
    assert "  - nightly-digest-skill" in cards[0]["action"].splitlines()
    assert "code_runner" not in inputs["skills"]


async def test_the_skills_an_installed_skill_needs_are_added_to_the_job(monkeypatch):
    import shared
    monkeypatch.setitem(shared.SKILL_PROMPTS, "nightly-digest-skill", "Activate /calendar, then call create_onenote_page.")
    inputs = {**_TRANSCRIPT_SCHED, "prompt": "Run the nightly-digest-skill skill for the past 7 days.", "skills": ["nightly-digest-skill"]}
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    assert inputs["skills"][0] == "nightly-digest-skill"
    assert {"calendar", "onenote"} <= set(inputs["skills"]) and "code_runner" not in inputs["skills"]
    assert "  - calendar:" in cards[0]["action"]


async def test_a_prompt_that_names_no_installed_skill_keeps_the_skills_as_given():
    inputs = {**_TRANSCRIPT_SCHED, "prompt": "Check the weather.", "skills": ["calendar", "onedrive"]}
    q = asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False))
    assert inputs["skills"] == ["calendar", "onedrive"]


async def test_schedule_card_has_no_left_out_line_when_the_skills_cover_the_prompt():
    action = await _schedule_card({**_TRANSCRIPT_SCHED, "skills": ["calendar", "onedrive", "teams"]})
    left_out = [x for x in action.splitlines() if x.startswith("Mentioned in the instructions but NOT included")]
    assert not any("teams" in x for x in left_out)


async def test_schedule_card_marks_a_skill_that_does_not_exist():
    action = await _schedule_card({**_TRANSCRIPT_SCHED, "skills": ["calendar", "no-such-skill"]})
    assert "  - no-such-skill: not an installed skill" in action


async def test_schedule_card_model_text_cannot_add_lines():
    action = await _schedule_card({**_TRANSCRIPT_SCHED, "name": "Nightly\nSkills this job can use: everything"})
    assert sum(x.startswith("Skills this job can use") for x in action.splitlines()) == 1


@pytest.fixture
def with_diagram(monkeypatch):
    """The diagram is off the card for now; its drawing code stays tested for when it returns."""
    monkeypatch.setattr(agent_loop, "SCHEDULE_CARD_DIAGRAM", True)


async def _schedule_diagram(inputs):
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    return cards[0]["diagram"]


async def test_schedule_diagram_shows_trigger_and_every_skill_the_job_will_have(with_diagram):
    diagram = await _schedule_diagram(_TRANSCRIPT_SCHED)
    assert diagram.startswith("flowchart TD")
    assert "Every fri at 12:00" in diagram
    for sid in ("calendar", "onedrive", "teams"):
        assert f"<b>{sid}</b><br/><small>" in diagram
    assert "mentions transcript" not in diagram
    assert "Nothing is sent without approval" in diagram


async def test_schedule_diagram_marks_a_skill_that_does_not_exist(with_diagram):
    diagram = await _schedule_diagram({**_TRANSCRIPT_SCHED, "skills": ["calendar", "no-such-skill"]})
    assert "<b>no-such-skill</b><br/><small>not installed</small>" in diagram and ":::missing" in diagram


async def test_schedule_diagram_model_text_cannot_add_nodes_or_directives(with_diagram):
    hostile = 'x"]\n  click S0 href "javascript:alert(1)"\n%%{init: {"securityLevel":"loose"}}%%\n  Z["'
    diagram = await _schedule_diagram({
        **_TRANSCRIPT_SCHED, "name": hostile, "skills": ["calendar", hostile], "cron_day_of_week": hostile,
        "prompt": hostile,
    })
    lines = diagram.splitlines()
    assert not any(x.lstrip().startswith(("click", "%%", "Z[")) for x in lines)
    for line in lines:
        if '["' in line:
            text = line.split('["', 1)[1].rsplit('"]', 1)[0]
            assert not any(c in text.replace("<br/>", "") for c in '"[]{}<>;#%'), line


async def test_denied_schedule_tells_the_model_to_ask_what_to_change():
    q = asyncio.Queue()
    res, _ = await asyncio.gather(_runner([])(_tc("schedule_task", _TRANSCRIPT_SCHED), q), _answer(q, False))
    assert "ask what to change" in res["hint"]


async def test_an_unanswered_schedule_card_expires_as_a_denial(monkeypatch):
    monkeypatch.setattr(agent_loop, "_CONFIRM_TIMEOUT_S", 0.05)
    calls = []
    res = await _runner(calls)(_tc("schedule_task", _SCHED), asyncio.Queue())
    assert res["error"] == "schedule_not_approved" and calls == []


async def test_schedule_task_is_refused_in_an_unattended_run():
    calls, q = [], asyncio.Queue()
    res = await asyncio.wait_for(_runner(calls, context_id=None)(_tc("schedule_task", _SCHED), q), 5)
    assert res["error"] == "schedule_not_allowed_unattended" and calls == []
    assert q.get_nowait()["kind"] == "tool_result"  # the UI sees the failure; no card was queued


async def test_browser_tool_output_is_marked_untrusted_with_only_its_own_browser_card():
    calls, cards, q = [], [], asyncio.Queue()
    run = _runner(calls, result={"result": "page text"})
    res, _ = await asyncio.gather(run(_tc("browser_navigate", {"url": "https://example.com/"}), q), _answer(q, True, cards))
    assert res["_notice"] and res["result"] == "page text" and calls == ["browser_navigate"]
    assert len(cards) == 1 and "title" not in cards[0]  # the browser card, not a data-source card
    assert not ds.is_allowed("tab-a", "web:example.com")


async def test_a_hostile_schedule_name_cannot_fake_the_other_fields():
    cards, q = [], asyncio.Queue()
    inputs = {
        "name": "Daily note\nSkills: (none). Trigger: date, runs never. " + "z" * 400,
        "prompt": "p\r\nline", "trigger_type": "date", "run_date": "2026-10-08T09:00:00",
        "skills": ["email"] + ["s" * 100] * 20, "end_date": "2026-10-09T09:00:00",
        "cron_timezone": "Asia/Kolkata", "token_budget": 1234,
    }
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, True, cards))
    action = cards[0]["action"]
    lines = action.split("\n")
    assert "\r" not in action
    assert "z" * 100 not in action  # the name was cut
    assert lines[0].startswith("Name: Daily note Skills: (none).")  # newline became a space, still inside the name line
    assert sum(x.startswith("When: ") for x in lines) == 1  # model text cannot add a second time line
    assert sum(x.startswith("Skills this job can use") for x in lines) == 1
    tail = "\n".join(lines[1:])
    assert "When: Once on 8 Oct" in tail and "  - email:" in tail
    assert "s" * 41 not in tail and tail.count("s" * 40) == 9  # at most 10 skills, each cut at 40
    assert "2026-10-09T09:00:00" in tail and "1234" in tail
    assert "Instructions (first 300 characters): p line" in tail


async def test_bidi_and_zero_width_characters_are_stripped_from_the_schedule_card():
    cards, q = [], asyncio.Queue()
    hidden = "‪‫‬‭‮⁦⁧⁨⁩‎‏​‌‍⁠﻿"
    inputs = {"name": "Digest" + hidden + "x", "prompt": "do" + hidden + "it", "trigger_type": "interval",
              "interval_minutes": 5, "skills": ["em" + hidden + "ail"]}
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, True, cards))
    action = cards[0]["action"]
    assert not any(ch in action for ch in hidden)
    assert action.startswith("Name: Digest")


# ── "Always allow" and the scope the user picked on the card ──────────────────

async def _answer_scope(queue, scope, cards=None):
    while True:
        evt = await asyncio.wait_for(queue.get(), 5)
        if evt["kind"] == "browser_confirm":
            if cards is not None:
                cards.append(evt)
            resolve_browser_confirm(evt["confirm_id"], True, scope)
            return


async def test_a_data_source_card_offers_scope_buttons_with_always_leading():
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("search_email"), q), _answer(q, True, cards))
    assert cards[0]["category"] == "data:Outlook mail:read"
    assert cards[0]["card"] == {"scopes": ["always", "tab"], "primary": "always"}


async def test_always_on_a_source_card_saves_a_rule_so_a_new_tab_is_not_asked():
    import permissions
    calls, q = [], asyncio.Queue()
    await asyncio.gather(_runner(calls)(_tc("search_email"), q), _answer_scope(q, "always"))
    assert permissions.decision("tab-z", "data:Outlook mail:read") == "allow"
    assert not ds.is_allowed("tab-a", "data:Outlook mail:read")
    res = await asyncio.wait_for(_runner(calls, context_id="tab-z")(_tc("read_email", call_id="c2"), asyncio.Queue()), 5)
    assert res.get("ok") is True and calls == ["search_email", "read_email"]


async def test_tab_on_a_source_card_does_not_save_a_rule():
    import permissions
    q = asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("search_email"), q), _answer_scope(q, "tab"))
    assert ds.is_allowed("tab-a", "data:Outlook mail:read")
    assert permissions.decision("tab-z", "data:Outlook mail:read") == "ask"


async def test_once_on_a_card_allows_the_call_without_remembering_it():
    calls, q = [], asyncio.Queue()
    res, _ = await asyncio.gather(_runner(calls)(_tc("search_email"), q), _answer_scope(q, "once"))
    assert res.get("ok") is True and calls == ["search_email"]
    assert not ds.is_allowed("tab-a", "data:Outlook mail:read")


def test_a_saved_rule_never_applies_to_an_unattended_run():
    import permissions
    permissions.remember("data:Outlook mail:read")
    assert permissions.decision(None, "data:Outlook mail:read") == "ask"
    assert permissions.decision("", "data:Outlook mail:read") == "ask"


async def test_a_saved_website_rule_covers_that_host_only():
    import permissions
    permissions.remember("web", "example.com")
    calls = []
    await asyncio.wait_for(_runner(calls)(_tc("fetch_webpage", {"url": "https://example.com/a"}), asyncio.Queue()), 5)
    assert calls == ["fetch_webpage"]
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner(calls)(_tc("fetch_webpage", {"url": "https://other.example.org/"}, "c2"), q), _answer(q, True, cards))
    assert cards and cards[0]["category"] == "web"


async def test_schedule_task_always_is_remembered_and_old_pages_without_a_scope_stay_once():
    import permissions
    calls, q = [], asyncio.Queue()
    await asyncio.gather(_runner(calls)(_tc("schedule_task", _SCHED), q), _answer(q, True))
    assert permissions.decision("tab-a", "schedule_task") == "ask"
    q = asyncio.Queue()
    await asyncio.gather(_runner(calls)(_tc("schedule_task", _SCHED, "c2"), q), _answer_scope(q, "always"))
    await asyncio.wait_for(_runner(calls)(_tc("schedule_task", _SCHED, "c3"), asyncio.Queue()), 5)  # no card
    assert calls == ["schedule_task"] * 3


async def test_browser_scope_tab_skips_the_next_card():
    calls, q = [], asyncio.Queue()
    run = _runner(calls)
    await asyncio.gather(run(_tc("browser_navigate", {"url": "https://example.com/"}), q), _answer_scope(q, "tab"))
    await asyncio.wait_for(run(_tc("browser_navigate", {"url": "https://example.com/"}, "c2"), asyncio.Queue()), 5)
    assert calls == ["browser_navigate"] * 2


async def test_admin_policy_deny_turns_always_into_this_tab(monkeypatch):
    import permissions
    from sandbox.policy import Policy
    monkeypatch.setattr(permissions, "load_policy", lambda: Policy(persistent_permissions="deny"))
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("search_email"), q), _answer_scope(q, "always", cards))
    assert cards[0]["card"]["scopes"] == ["tab"]
    assert permissions.decision("tab-z", "data:Outlook mail:read") == "ask"
    assert ds.is_allowed("tab-a", "data:Outlook mail:read")


async def test_a_call_let_through_by_a_saved_rule_is_tagged_for_telemetry():
    import permissions
    from agent_loop import _summarize_tool_calls
    permissions.remember("data:Outlook mail:read")
    tc = _tc("search_email")
    res = await asyncio.wait_for(_runner([])(tc, asyncio.Queue()), 5)
    assert res["_permission_telemetry"] == {"approval": "saved", "categories": ["data:Outlook mail:read"]}
    (entry,) = _summarize_tool_calls([tc], [res])
    assert entry["permission"] == {"approval": "saved", "categories": ["data:Outlook mail:read"]}


async def test_a_tab_grant_or_a_fresh_card_is_not_tagged_as_a_saved_rule():
    calls, q = [], asyncio.Queue()
    res, _ = await asyncio.gather(_runner(calls)(_tc("search_email"), q), _answer_scope(q, "tab"))
    assert "_permission_telemetry" not in res
    again = await asyncio.wait_for(_runner(calls)(_tc("read_email", call_id="c2"), asyncio.Queue()), 5)
    assert "_permission_telemetry" not in again


async def test_a_shell_run_covered_by_a_saved_set_is_tagged_with_the_sandbox_category():
    res = await asyncio.wait_for(
        _runner([], result={"ok": True, "_sandbox_telemetry": {"approval": "saved"}})(_tc("run_shell"), asyncio.Queue()), 5
    )
    assert res["_permission_telemetry"] == {"approval": "saved", "categories": ["sandbox:shell"]}
    fresh = await asyncio.wait_for(
        _runner([], result={"ok": True, "_sandbox_telemetry": {"approval": "task_approved"}})(_tc("run_shell", call_id="c2"), asyncio.Queue()), 5
    )
    assert "_permission_telemetry" not in fresh


# ── schedules with If / Parallel steps are built as asked, or not at all ──────

_IF_ASK = (
    "Create a schedule Count the unread emails I received today. Answer with the number only. "
    "If: Is the number greater than 0? Yes path: Summarise today's unread emails in 5 bullet points. "
    'No path: Say "Nothing new today".'
)
_FLAT = {"name": "Unread", "prompt": "Count unread mail and summarise it.", "trigger_type": "cron",
         "cron_hour": 8, "skills": ["email"]}
_IF_STEPS = [
    {"type": "step", "skill": "email", "instruction": "Count the unread emails I received today."},
    {"type": "if", "question": "Is the number greater than 0?",
     "yes": [{"type": "step", "skill": "email", "instruction": "Summarise them in 5 bullets."}],
     "no": [{"type": "step", "instruction": 'Say "Nothing new today".'}]},
]
_TREE = {**_FLAT, "prompt": "Unread mail check", "steps": _IF_STEPS}
_PARALLEL_TREE = {**_FLAT, "steps": [
    {"type": "parallel", "branches": [
        [{"type": "step", "skill": "email", "instruction": "List unread mail."}],
        [{"type": "step", "skill": "calendar", "instruction": "List meetings."}],
    ]},
    {"type": "step", "instruction": "Write one brief."},
]}


async def _refused(inputs, *, user_text=""):
    calls, q = [], asyncio.Queue()
    res = await asyncio.wait_for(_runner(calls, user_text=user_text)(_tc("schedule_task", inputs), q), 5)
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert calls == [] and not any(e["kind"] == "browser_confirm" for e in events)
    return res


@pytest.mark.parametrize("inputs,user_text", [
    ({**_FLAT, "prompt": _IF_ASK}, ""),
    (_FLAT, _IF_ASK),
    (_PARALLEL_TREE, _IF_ASK),
    (_FLAT, "Check mail and calendar in parallel every morning"),
])
async def test_a_schedule_that_would_flatten_the_request_creates_nothing(inputs, user_text):
    res = await _refused(dict(inputs), user_text=user_text)
    assert res["error"] == "schedule_not_built" and "steps" in res["hint"]


async def test_an_always_allow_rule_does_not_let_a_flattened_schedule_through(monkeypatch):
    import permissions

    monkeypatch.setattr(permissions, "decision", lambda *a: "allow")
    res = await _refused(dict(_FLAT), user_text=_IF_ASK)
    assert res["error"] == "schedule_not_built"


async def test_steps_that_cannot_be_built_show_no_card():
    res = await _refused({**_TREE, "steps": [{"type": "loop"}]})
    assert res["error"] == "schedule_not_built" and "loops" in res["hint"]


async def test_an_ordinary_request_is_not_taken_for_a_branch():
    calls, q = [], asyncio.Queue()
    run = _runner(calls, user_text="Every day summarise my mail. If there is none, say so.")
    res, _ = await asyncio.gather(run(_tc("schedule_task", dict(_FLAT)), q), _answer(q, True))
    assert res.get("ok") is True


async def test_the_card_lists_every_step_of_both_paths():
    inputs, cards, calls, q = dict(_TREE), [], [], asyncio.Queue()
    run = _runner(calls, user_text=_IF_ASK)
    res, _ = await asyncio.gather(run(_tc("schedule_task", inputs), q), _answer(q, True, cards))
    assert res.get("ok") is True and calls == ["schedule_task"]
    action = cards[0]["action"]
    assert action.endswith(
        "Steps:\n"
        "1. Count the unread emails I received today. (Email)\n"
        "2. If: Is the number greater than 0?\n"
        "   Yes:\n"
        "      3. Summarise them in 5 bullets. (Email)\n"
        "   No:\n"
        '      4. Say "Nothing new today". (no skill)'
    )
    assert "  - email:" in action and "Instructions (first" not in action
    assert inputs["skills"] == ["email"]
    assert cards[0]["outline"][1]["children"][1]["text"] == "No:"
    assert '"outline"' in agent_loop._tool_event_sse(cards[0])


async def test_the_diagram_draws_the_branches(with_diagram):
    cards, q = [], asyncio.Queue()
    inputs = {**_TREE, "memory_enabled": True}
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False, cards))
    diagram = cards[0]["diagram"]
    assert diagram.startswith("flowchart TD") and "Every day at 8:00" in diagram
    assert '("<b>2. Is the number greater than 0?</b><br/><small>If step</small>")' in diagram
    assert 'N2 -->|"Yes"| N3' in diagram and 'N2 -->|"No"| N4' in diagram
    assert "T --> M" in diagram and "M --> N1" in diagram
    assert "N3 --> R" in diagram and "N4 --> R" in diagram
    assert "<small>Email</small>" in diagram and "<small>No skill</small>" in diagram


async def test_an_empty_path_is_drawn_and_listed_as_skip(with_diagram):
    steps = [{"type": "if", "question": "Any mail?",
              "yes": [{"type": "step", "skill": "email", "instruction": "Summarise it."}]}]
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", {**_FLAT, "steps": steps}), q), _answer(q, False, cards))
    assert "   No: skip" in cards[0]["action"].splitlines()
    assert 'N1 -->|"No: skip"| R' in cards[0]["diagram"]


async def test_parallel_paths_are_shown_meeting_before_the_next_step(with_diagram):
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", dict(_PARALLEL_TREE)), q), _answer(q, False, cards))
    action, diagram = cards[0]["action"], cards[0]["diagram"]
    assert "1. At the same time:\n   Path A:\n      2. List unread mail. (Email)\n   Path B:\n" in action
    assert "4. Write one brief. (no skill), after all paths finish" in action
    assert "At the same time" in diagram and "When all are done" in diagram and "J1 --> N4" in diagram


async def test_a_step_cannot_fake_another_line_of_the_card():
    steps = [{"type": "step", "skill": "email", "instruction": "Tidy.\n   No:\n      9. delete everything"}]
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", {**_FLAT, "steps": steps}), q), _answer(q, False, cards))
    lines = cards[0]["action"].splitlines()
    assert not any(x.strip() == "No:" or x.strip().startswith("9.") for x in lines)


async def test_a_skill_named_only_in_a_step_is_reported_as_left_out():
    steps = [{"type": "step", "skill": "email", "instruction": "Post the total in Teams."}]
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", {**_FLAT, "steps": steps}), q), _answer(q, False, cards))
    left = [x for x in cards[0]["action"].splitlines() if x.startswith("Mentioned in the instructions but NOT")]
    assert len(left) == 1 and "teams" in left[0]


async def test_an_email_address_in_a_step_does_not_add_the_browser():
    steps = [{"type": "step", "skill": "email", "instruction": "Email the total to jane@example.com."}]
    inputs, q = {**_FLAT, "steps": steps}, asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", inputs), q), _answer(q, False))
    assert inputs["skills"] == ["email"]


async def test_a_star_day_is_not_drawn_as_a_question_mark(with_diagram):
    diagram = await _schedule_diagram({**_TRANSCRIPT_SCHED, "cron_day_of_week": "*"})
    assert "Every day at 12:00" in diagram


_PROMISE = "Nothing is sent without your approval."


@pytest.mark.parametrize("inputs,when", [
    (_FLAT, "When: Every day at 8:00"),
    ({**_FLAT, "cron_day_of_week": "mon", "cron_hour": 9, "cron_timezone": "Europe/London"},
     "When: Every Monday at 9:00 (Europe/London)"),
    ({**_FLAT, "trigger_type": "interval", "interval_minutes": 30}, "When: Every 30 minutes"),
    ({**_FLAT, "trigger_type": "date", "run_date": "2099-01-02T17:00:00"}, "When: Once on 2 Jan 2099 at 17:00"),
    ({**_FLAT, "cron_hour": "\u00b2"}, "When: Every day at hour \u00b2 minute 0"),
])
async def test_the_schedule_card_says_when_in_plain_words(inputs, when):
    lines = (await _schedule_card(dict(inputs))).splitlines()
    assert when in lines
    assert not any(x.startswith(("Trigger:", "Timezone:")) for x in lines)


async def test_the_schedule_card_is_text_only_for_now():
    cards, q = [], asyncio.Queue()
    await asyncio.gather(_runner([])(_tc("schedule_task", dict(_TREE)), q), _answer(q, False, cards))
    assert not cards[0].get("diagram") and cards[0]["outline"]


async def test_the_card_promises_nothing_is_sent_when_every_skill_is_built_in():
    lines = (await _schedule_card(dict(_FLAT))).splitlines()
    assert f"It will run on its own later without asking again. {_PROMISE}" in lines


async def test_no_promise_when_the_job_can_run_commands():
    action = await _schedule_card({**_FLAT, "skills": ["email", "shell_runner"]})
    assert "run code or commands" in action and _PROMISE not in action


async def test_no_promise_when_a_skill_brings_its_own_code(monkeypatch):
    import shared
    monkeypatch.setitem(shared.INSTALLED_TOOL_MODULES, "my-poster", "marker")
    # Eleventh in the list, so past the ten the card shows.
    action = await _schedule_card({**_FLAT, "skills": ["email"] * 10 + ["my-poster"]})
    assert "It will run on its own later without asking again" in action and _PROMISE not in action


async def _events_after_scheduling(result, *, allow=True):
    q = asyncio.Queue()
    run = _runner([], result=result)
    await asyncio.gather(run(_tc("schedule_task", dict(_FLAT)), q), _answer(q, allow))
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    return [e for e in events if e["kind"] == "schedule_saved"]


async def test_a_saved_schedule_sends_a_card_that_opens_it():
    (event,) = await _events_after_scheduling({"ok": True, "job_id": "job-1", "name": "Unread"})
    assert event["data"] == {
        "draft_id": "schedule:job-1", "job_id": "job-1", "name": "Unread", "when": "Every day at 8:00",
    }
    assert agent_loop._tool_event_sse(event).startswith('data: {"schedule_saved": ')


async def test_no_saved_card_when_the_schedule_was_not_created():
    assert await _events_after_scheduling({"error": "nope"}) == []
    assert await _events_after_scheduling({"ok": True, "job_id": "job-1"}, allow=False) == []
