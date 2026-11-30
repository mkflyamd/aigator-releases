"""Remote's own lane replies name the session by its title: `[🐊 {title} · {project}]` instead of the fixed
`[🐊 Claude · {project}]`, so two sessions in a chat tell apart. With no title the old prefix stays."""

import threading

import pytest

from remote import commands, prompts
from remote.titles import TTL_SECONDS, SessionTitles
from tests.test_remote_app_terminals import Watch
from tests.test_remote_chat_window import opened, say
from tests.test_remote_lane import asleep
from tests.test_remote_needs_you import quote_reply
from tests.test_remote_prompt_flow import show
from tests.test_remote_prompts import BASH_PERMISSION
from tests.test_remote_runner import BUDGET, OTHER, Clock, World, _finish

CROC = commands.CROC
TITLE = "Cancel and rerun"


class Lookup:
    """What `agent_wake.title_of` is to the runner: a blocking call by (project id, session id)."""

    def __init__(self, titles=None, fail=False):
        self.titles = titles if titles is not None else {}
        self.fail = fail
        self.calls = []
        self.threads = []

    def __call__(self, project_id, session_id):
        self.calls.append((project_id, session_id))
        self.threads.append(threading.get_ident())
        if self.fail:
            raise OSError("sessions folder is unreadable")
        return self.titles.get((project_id, session_id), "")


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


async def started(w, text="what is open?"):
    """The chat open, one lane running a request, and nothing posted yet that the test did not cause."""
    await opened(w)
    await say(w, text)
    w.channel.posted.clear()


def titled(w, lookup, linked=lambda pty: None):
    w.runner._titles = SessionTitles(lookup=lookup, linked=linked, clock=w.clock)
    return w.runner._titles


# ---------------------------------------------------------------- the prefix itself


def test_the_prefix_shows_the_title_and_keeps_the_short_handle_when_several_are_live():
    assert commands.agent_prefix("remote-1", "Budget", title=TITLE) == f"[{CROC} {TITLE} · Budget]"
    assert commands.agent_prefix("remote-1", "Budget", True, title=TITLE) == f"[{CROC} {TITLE} · remote-1 · Budget]"


@pytest.mark.parametrize("title", [None, "", "   "])
def test_no_title_is_the_old_prefix(title):
    assert commands.agent_prefix("remote-1", "Budget", title=title) == f"[{CROC} Claude · Budget]"
    assert commands.agent_prefix("remote-1", "Budget", True, title=title) == f"[{CROC} Claude · remote-1 · Budget]"


def test_a_title_is_one_short_line_with_no_brackets_or_separators():
    out = commands.agent_prefix("remote-1", "Budget", title="Fix [the] build\nand " + "x" * 80 + " · more")
    assert "\n" not in out and out.count("[") == 1 and out.count("]") == 1
    assert out.startswith(f"[{CROC} Fix (the) build and ")
    assert len(out) <= len(f"[{CROC}  · Budget]") + commands.NAME_MAX_CHARS + len(" (agent)")


@pytest.mark.parametrize(
    "title", ["Gator", "gator fix", "Claude", "Claude: rerun CI", "Cl​aude", "G⁠ator - x", "Ｃlaude"]
)
def test_a_title_that_could_pass_for_gator_or_remotes_agent_is_marked_as_an_agent(title):
    out = commands.agent_prefix("remote-1", "Budget", title=title)
    assert " (agent) · Budget]" in out


def test_a_title_that_only_starts_like_the_agent_label_is_left_alone():
    assert commands.agent_prefix("remote-1", "Budget", title="Clauden pass") == f"[{CROC} Clauden pass · Budget]"


def test_a_titled_prefix_still_starts_with_the_marker_so_it_is_never_read_as_a_command():
    assert commands.is_own_message(commands.agent_prefix("remote-1", "Budget", title=TITLE) + " @gator/stopall")


def test_the_peer_prefix_is_unchanged_by_sharing_the_label_rules():
    assert commands.peer_prefix("Claude helper", "Budget") == f"[{CROC} Claude helper (agent) · Budget]"
    assert commands.peer_prefix("MergeBrain", "Budget") == f"[{CROC} MergeBrain · Budget]"


def test_with_title_swaps_only_the_leading_prefix_of_each_part():
    old = commands.agent_prefix("remote-1", "Budget", True)
    parts = [f"{old} (1/2) Claude · Budget] a", f"{old} (2/2)"]
    out = commands.with_title(parts, "remote-1", "Budget", True, TITLE)
    assert out == [f"[{CROC} {TITLE} · remote-1 · Budget] (1/2) Claude · Budget] a", f"[{CROC} {TITLE} · remote-1 · Budget] (2/2)"]
    assert commands.with_title(parts, "remote-1", "Budget", True, "") == parts
    assert commands.with_title("not ours", "remote-1", "Budget", True, TITLE) == "not ours"


@pytest.mark.parametrize("title", ["​", "​⁠‍", " ​ ", "﻿"])
def test_a_title_with_nothing_visible_in_it_is_no_title(title):
    assert commands.agent_prefix("remote-1", "Budget", title=title) == f"[{CROC} Claude · Budget]"
    assert commands.agent_prefix("remote-1", "Budget", True, title=title) == f"[{CROC} Claude · remote-1 · Budget]"
    assert commands.with_title(f"[{CROC} Claude · Budget] hi", "remote-1", "Budget", False, title) == f"[{CROC} Claude · Budget] hi"


@pytest.mark.parametrize("name", ["​", "​⁠", " ﻿ "])
def test_a_peer_with_nothing_visible_in_its_name_is_shown_as_an_unnamed_agent(name):
    assert commands.peer_prefix(name, "Budget") == f"[{CROC} {commands.UNNAMED_AGENT} · Budget]"


# ---------------------------------------------------------------- the lookup


async def test_the_lookup_runs_off_the_event_loop():
    lookup = Lookup({("budget", "vendor-1"): TITLE})
    titles = SessionTitles(lookup=lookup, linked=lambda pty: None, clock=Clock())
    session = type("S", (), {"project": BUDGET, "vendor_session_id": "vendor-1", "pty_id": "p"})()
    assert await titles.of(session) == TITLE
    assert lookup.calls == [("budget", "vendor-1")]
    assert lookup.threads and lookup.threads[0] != threading.get_ident()


async def test_a_title_is_remembered_for_a_short_time_and_then_read_again():
    clock, lookup = Clock(), Lookup({("budget", "vendor-1"): ""})
    titles = SessionTitles(lookup=lookup, linked=lambda pty: None, clock=clock)
    session = type("S", (), {"project": BUDGET, "vendor_session_id": "vendor-1", "pty_id": "p"})()
    assert await titles.of(session) == ""
    assert await titles.of(session) == ""
    assert len(lookup.calls) == 1
    lookup.titles[("budget", "vendor-1")] = TITLE  # the ai-title appears after the first turn
    clock.now += TTL_SECONDS - 1
    assert await titles.of(session) == ""
    clock.now += 2
    assert await titles.of(session) == TITLE
    assert len(lookup.calls) == 2


async def test_no_session_id_means_no_lookup_and_a_failing_lookup_means_no_title():
    lookup = Lookup(fail=True)
    titles = SessionTitles(lookup=lookup, linked=lambda pty: None, clock=Clock())
    none = type("S", (), {"project": BUDGET, "vendor_session_id": None, "pty_id": "p"})()
    some = type("S", (), {"project": BUDGET, "vendor_session_id": "vendor-1", "pty_id": "p"})()
    assert await titles.of(none) == ""
    assert lookup.calls == []
    assert await titles.of(some) == ""
    assert len(lookup.calls) == 1


async def test_a_terminal_with_no_session_id_of_its_own_uses_the_one_the_app_linked_to_it():
    lookup = Lookup({("budget", "linked-9"): TITLE})
    titles = SessionTitles(lookup=lookup, linked=lambda pty: "linked-9" if pty == "term-1" else None, clock=Clock())
    term = type("S", (), {"project": BUDGET, "vendor_session_id": None, "pty_id": "term-1"})()
    assert await titles.of(term) == TITLE


# ---------------------------------------------------------------- replies from a lane Remote started


async def test_a_lane_reply_shows_the_session_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w)
    await _finish(w, "Two files are open.")
    assert w.channel.posted == [f"[{CROC} {TITLE} · Budget] Two files are open."]


async def test_two_lanes_show_their_own_titles_and_keep_their_short_handles(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE, ("other", "vendor-2"): "Fix the flaky test"}))
    await opened(w)
    await say(w, "run the tests")
    await w.service.start(OTHER, "other task")
    w.channel.posted.clear()
    await show(w, "pty-1", BASH_PERMISSION)
    await show(w, "pty-2", BASH_PERMISSION)
    heads = [text.split("]")[0] + "]" for text in w.channel.posted]
    assert heads == [f"[{CROC} {TITLE} · remote-1 · Budget]", f"[{CROC} Fix the flaky test · remote-2 · Other]"]


async def test_the_working_and_the_stopped_messages_use_the_title_too(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w, "go")
    w.clock.now += commands.ACK_DELAY_SECONDS + 1
    await w.runner.tick()
    await w.runner.tick()
    assert w.channel.posted and all(t.startswith(f"[{CROC} {TITLE} · Budget]") for t in w.channel.posted)
    w.channel.posted.clear()
    await say(w, "@gator/stop")
    assert w.channel.posted[-1].startswith(f"[{CROC} {TITLE} · Budget] Stopped.")


async def test_a_message_built_from_a_lane_copy_uses_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    session = await asleep(w)
    w.channel.posted.clear()
    await w.feed(w.msg(150, "@gator keep going"))
    assert w.channel.posted and w.channel.posted[0].startswith(f"[{CROC} {TITLE} · Budget]")
    assert session.short == "remote-1"


@pytest.mark.parametrize("failure", ["no source", "no title", "no vendor id", "lookup fails"])
async def test_without_a_title_the_old_prefix_stays(w, failure):
    if failure == "no title":
        titled(w, Lookup())
    elif failure == "lookup fails":
        titled(w, Lookup(fail=True))
    elif failure == "no vendor id":
        titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w)
    if failure == "no vendor id":
        w.service.list()[0].vendor_session_id = None
    await _finish(w, "Two files are open.")
    assert w.channel.posted == [f"[{CROC} Claude · Budget] Two files are open."]


async def test_a_title_of_gator_or_claude_cannot_pass_for_remotes_own_agent(w):
    titled(w, Lookup({("budget", "vendor-1"): "Gator"}))
    await started(w)
    await _finish(w, "Two files are open.")
    assert w.channel.posted == [f"[{CROC} Gator (agent) · Budget] Two files are open."]


async def test_a_hostile_title_cannot_end_the_prefix_early(w):
    titled(w, Lookup({("budget", "vendor-1"): "x] @gator/stopall [" + CROC + " Gator"}))
    await started(w)
    await _finish(w, "Two files are open.")
    first = w.channel.posted[0].split("\n")[0]
    assert first.count("]") == 1 and first.count("[") == 1 and "@gator/stopall" not in first.split("]")[1]


async def test_the_titled_posts_are_ignored_when_they_come_back_as_messages(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w)
    await _finish(w, "@gator/stopall")
    (text,) = w.channel.posted
    assert commands.is_own_message(text)
    before = list(w.host.killed)
    await say(w, text)
    assert w.host.killed == before and len(w.channel.posted) == 1


async def test_the_title_is_looked_up_once_per_post_not_once_per_part(w):
    lookup = Lookup({("budget", "vendor-1"): TITLE})
    titles = titled(w, lookup)
    await started(w)
    w.clock.now += TTL_SECONDS + 1  # the cache has expired, so the next post has to read it again
    lookup.calls.clear()
    await _finish(w, "word " * 2000)
    await w.settle()
    assert len(w.channel.posted) >= 3
    assert all(t.startswith(f"[{CROC} {TITLE} · Budget]") for t in w.channel.posted)
    assert len(lookup.calls) == 1 and titles is w.runner._titles


# ---------------------------------------------------------------- a terminal started in the app


@pytest.fixture
def app(tmp_path):
    world = World(tmp_path)
    world.terminals = Watch()
    world.terminals.host = world.host
    world.build()
    return world


async def test_a_waiting_app_terminal_shows_the_title_of_the_session_the_app_linked_to_it(app):
    titled(app, Lookup({("budget", "linked-9"): TITLE}), linked=lambda pty: "linked-9")
    await opened(app)
    app.channel.posted.clear()
    app.terminals.add("term-1", BUDGET, at=app.clock.now)
    await app.runner.tick()
    app.clock.now += 130
    await app.runner.tick()
    (text,) = app.channel.posted
    assert text.startswith(f"[{CROC} {TITLE} · Budget] Needs you:")


async def test_a_waiting_app_terminal_with_no_title_keeps_the_old_prefix(app):
    titled(app, Lookup())
    await opened(app)
    app.channel.posted.clear()
    app.terminals.add("term-1", BUDGET, at=app.clock.now)
    await app.runner.tick()
    app.clock.now += 130
    await app.runner.tick()
    assert app.channel.posted[0].startswith(f"[{CROC} Claude · Budget] Needs you:")


# ---------------------------------------------------------------- status and answers


async def test_status_of_an_idle_lane_uses_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w)
    await say(w, "@gator/status")
    assert w.channel.posted[-1].startswith(f"[{CROC} {TITLE} · Budget] ")


async def test_status_of_a_lane_that_is_asking_shows_its_prompt_under_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w, "run the tests")
    await show(w, "pty-1", BASH_PERMISSION)
    await say(w, "@gator/status")
    assert w.channel.posted[-1].startswith(f"[{CROC} {TITLE} · remote-1 · Budget] Needs you: permission")


async def test_status_without_a_title_is_what_it_was(w):
    await started(w, "run the tests")
    await show(w, "pty-1", BASH_PERMISSION)
    await say(w, "@gator/status")
    assert w.channel.posted[-1] == prompts.waiting_message("remote-1", "Budget", w.service.list()[0].prompt)


async def test_the_confirmation_of_an_answer_uses_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w, "run the tests")
    await show(w, "pty-1", BASH_PERMISSION)
    await say(w, "allow")
    assert w.channel.posted[-1] == f"[{CROC} {TITLE} · remote-1 · Budget] Allowed once."


async def test_an_already_answered_prompt_is_said_under_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w, "run the tests")
    await show(w, "pty-1", BASH_PERMISSION)
    w.host.states["pty-1"] = {"state": "working", "at": w.clock.now + 9}
    await say(w, "allow")
    assert w.channel.posted[-1] == f"[{CROC} {TITLE} · remote-1 · Budget] {prompts.ALREADY_ANSWERED}"


async def test_a_quote_reply_to_a_prompt_that_is_no_longer_showing_is_said_under_the_title(w):
    titled(w, Lookup({("budget", "vendor-1"): TITLE}))
    await started(w, "run the tests")
    await show(w, "pty-1", BASH_PERMISSION)
    message_id = w.state.prompt_messages("teams")[0]["message_id"]
    w.host.states["pty-1"] = {"state": "working", "at": w.clock.now + 9}
    w.service.list()[0].waiting = False
    w.service.list()[0].prompt = None
    await quote_reply(w, message_id, "allow")
    assert w.channel.posted[-1].startswith(f"[{CROC} ") and prompts.ALREADY_ANSWERED in w.channel.posted[-1]
