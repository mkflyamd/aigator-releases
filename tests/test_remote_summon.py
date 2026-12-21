"""Summon: the numbered list, picking an agent by number or name, the sticky target, and every way it lets go."""

import re

import pytest

from remote import commands
from remote import runner as runner_module
from remote.channel import InboundMessage
from remote.peers import Peer, PeerDirectory, spaceless_matches
from remote.service import RemoteService
from tests.test_remote_peers import Clock, FakeGateway, PeerWorld, entry
from tests.test_remote_runner import BUDGET, OTHER, FakeHost, baselined

MINUTE = 60.0
PEER_PTY = "p-merg"


@pytest.fixture
def pw(tmp_path):
    w = PeerWorld(tmp_path, entry("MergeBrain"), entry("Design Head", state="suspended"))
    w.host.alive_ids.add(PEER_PTY)
    return w


def last(w):
    return w.channel.posted[-1]


def answer(w, text, offset=1.0):
    w.host.states[PEER_PTY] = {"state": "idle", "at": w.clock.now + offset}
    w.host.last[PEER_PTY] = text


async def picked(w, text="@gator/MergeBrain"):
    await baselined(w)
    await w.say(text)
    return w


# ---------------------------------------------------------------- the list


async def test_summon_with_nobody_else_running_says_so(tmp_path):
    w = PeerWorld(tmp_path)
    await baselined(w)
    await w.say("@gator/summon")
    assert w.channel.posted == [commands.summon_empty()]
    assert "Send @gator/hi for commands." in last(w)


async def test_summon_numbers_gator_first_and_ends_with_how_to_reply(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    text = last(pw)
    assert "1. Gator · live\n2. MergeBrain · live\n3. Design Head · asleep" in text
    assert text.endswith("Reply with a number, or a name without spaces.")
    assert not any(c in text for c in ("-0000", "aaaa"))


async def test_summon_shows_five_and_points_to_summonall_for_the_rest(tmp_path):
    w = PeerWorld(tmp_path, *[entry(f"Agent{i:02}", session_id=f"id{i:02}0000-x") for i in range(8)])
    await baselined(w)
    await w.say("@gator/summon")
    text = last(w)
    assert text.count("\n") and "6. Agent04 · live" in text and "Agent05" not in text
    assert "+ 3 more. @gator/summonall to see them." in text


async def test_summonall_groups_live_and_asleep_with_one_run_of_numbers(tmp_path):
    w = PeerWorld(
        tmp_path,
        entry("Alpha", session_id="aaaa0000-1"),
        entry("Beta", session_id="bbbb0000-2", state="suspended"),
        entry("Gamma", session_id="cccc0000-3"),
    )
    await baselined(w)
    await w.say("@gator/summonall")
    text = last(w)
    assert "Live:\n1. Gator · live\n2. Alpha · live\n3. Gamma · live\nAsleep:\n4. Beta · asleep" in text


async def test_summonall_stops_at_twenty_and_counts_the_older(tmp_path):
    w = PeerWorld(tmp_path, *[entry(f"Agent{i:02}", session_id=f"id{i:02}0000-x") for i in range(25)])
    await baselined(w)
    await w.say("@gator/summonall")
    text = last(w)
    assert "21. Agent19" in text and "Agent20" not in text
    assert "+ 5 older. Type a name to reach them." in text


def test_an_untitled_agent_reads_by_name_prompt_and_age():
    row = commands.PeerRow("remote-3", asleep=True, snippet="get me caught up", age=3 * 3600)
    assert commands.peer_row_text(row) == 'remote-3 · "get me caught up" · 3 h ago'
    long = commands.PeerRow("remote-3", snippet="x" * 60)
    assert commands.peer_row_text(long) == f'remote-3 · "{"x" * 39}…" · live'


async def test_the_directory_lists_a_session_once_and_prefers_the_live_entry():
    gateway = FakeGateway(
        entry("Twin", session_id="cafe0000-1", state="suspended"),
        entry("Twin", session_id="cafe0000-1", state="live"),
        entry("Other", session_id="beef0000-2"),
    )
    found = await PeerDirectory(gateway, lambda: 30, Clock()).peers("budget", set())
    assert [(p.name, p.state) for p in found] == [("Other", "live"), ("Twin", "live")]


def test_a_remote_started_agent_is_known_by_its_remote_name_and_shows_its_prompt():
    peer = Peer({**entry("get me caught up"), "remote_short": "remote-3"})
    assert (peer.name, peer.snippet) == ("remote-3", "get me caught up")
    assert spaceless_matches([peer], "remote-3") == [peer]


# ---------------------------------------------------------------- picking


async def test_a_number_picks_a_live_agent_and_plain_text_goes_to_it(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("2")
    assert last(pw) == commands.summon_now_talking("MergeBrain")
    assert pw.channel.posted[-1].endswith("@gator/summon to switch.")
    await pw.say("please rebase")
    assert pw.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert pw.host.n == 0


async def test_hi_numbers_the_agents_so_a_number_in_the_greeting_picks_one(pw):
    await baselined(pw)
    await pw.say("@gator/hi")
    text = last(pw)
    assert "1. Gator · live\n2. MergeBrain · live\n3. Design Head · asleep" in text
    assert "Reply with a number, or a name without spaces." in text
    await pw.say("2")
    assert last(pw) == commands.summon_now_talking("MergeBrain")


async def test_hi_with_nobody_left_running_drops_an_older_pick_list(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    pw.gateway.listed.clear()
    await pw.say("@gator/hi")
    await pw.say("2")
    assert commands.summon_now_talking("MergeBrain") not in pw.channel.posted
    assert pw.gateway.sent == []


async def test_a_name_picks_without_a_list_being_asked_for_first(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("mergebrain")
    assert last(pw) == commands.summon_now_talking("MergeBrain")


async def test_picking_an_asleep_agent_says_it_is_asleep_then_that_you_are_talking_to_it(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("3")
    assert pw.channel.posted[-2:] == [commands.summon_asleep("Design Head"), commands.summon_now_talking("Design Head")]
    assert "Design Head is asleep. Your next message will wake it." in pw.channel.posted[-2]
    assert "Waking" not in pw.channel.posted[-2]


async def test_picking_one_goes_back_to_gator(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("2")
    await pw.say("@gator/summon")
    await pw.say("1")
    assert last(pw) == commands.summon_back()
    assert "Back with Gator." in last(pw)
    await pw.say("run the tests")
    assert pw.gateway.sent == [] and pw.host.n == 1


async def test_a_word_that_matches_nobody_is_told_so_and_the_list_still_picks(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("nobody")
    assert last(pw) == commands.summon_no_match("nobody")
    assert "No agent matches 'nobody'. Reply with a number from the list." in last(pw)
    await pw.say("9")
    assert "No agent matches '9'." in last(pw)
    await pw.say("2")
    assert last(pw) == commands.summon_now_talking("MergeBrain")


async def test_two_agents_with_one_name_ask_for_a_number_and_the_number_picks(tmp_path):
    w = PeerWorld(tmp_path, entry("Memory", session_id="aaaaaaaa-1"), entry("Memory", session_id="bbbbbbbb-2"))
    await baselined(w)
    await w.say("@gator/summon")
    await w.say("memory")
    assert "Two agents are called that. Reply with 2 or 3." in last(w)
    assert last(w).count("Memory · live") == 2
    await w.say("3")
    assert w.runner._target.session_id == "bbbbbbbb-2"


async def test_a_number_means_nothing_once_the_list_is_two_minutes_old(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    pw.clock.now += 2 * MINUTE + 1
    await pw.say("2")
    assert pw.gateway.sent == []
    assert pw.runner._target is None
    assert pw.host.n == 1


async def test_a_number_still_picks_just_inside_the_two_minutes(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    pw.clock.now += 2 * MINUTE - 1
    await pw.say("2")
    assert pw.runner._target.name == "MergeBrain"


async def test_a_longer_message_closes_the_list(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("2 and then some")
    await pw.say("2")
    assert pw.runner._target is None


# ---------------------------------------------------------------- the name shortcut


async def test_at_name_picks_that_agent(pw):
    await picked(pw)
    assert last(pw) == commands.summon_now_talking("MergeBrain")
    assert pw.runner._target.name == "MergeBrain"


async def test_at_name_with_text_picks_and_sends_it(pw):
    await picked(pw, "@gator/MergeBrain please rebase")
    assert pw.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert pw.runner._target.name == "MergeBrain"


async def test_at_name_is_an_exact_name_and_not_a_prefix(pw):
    await picked(pw, "@gator/Merge")
    assert last(pw) == commands.summon_no_match("Merge", listed=False)
    assert pw.runner._target is None


async def test_at_name_with_spaces_removed_reaches_a_name_of_several_words(pw):
    await picked(pw, "@gator/DesignHead")
    assert pw.runner._target.name == "Design Head"


async def test_two_agents_called_the_same_get_a_numbered_question(tmp_path):
    w = PeerWorld(tmp_path, entry("Memory", session_id="aaaaaaaa-1"), entry("Memory", session_id="bbbbbbbb-2"))
    await baselined(w)
    await w.say("@gator/Memory hello there")
    assert "Two agents are called that. Reply with 2 or 3." in last(w)
    assert w.gateway.sent == []
    await w.say("2")
    assert w.gateway.sent == [("Memory", "hello there", "Teams chat")]


async def test_a_command_word_is_never_an_agent_name(tmp_path):
    w = PeerWorld(tmp_path, entry("list", session_id="cafe0000-1"))
    await baselined(w)
    await w.say("@gator/list")
    assert "No remote sessions are running." in last(w)
    assert w.runner._target is None


async def test_at_gator_goes_back_and_with_text_sends_it_to_gator(pw):
    await picked(pw)
    await pw.say("@gator/gator")
    assert last(pw) == commands.summon_back()
    assert pw.runner._target is None
    await pw.say("@gator/MergeBrain")
    await pw.say("@gator/gator run the tests")
    assert pw.runner._target is None and pw.host.n == 1 and pw.gateway.sent == []


async def test_at_a_word_nobody_has_does_not_reach_any_agent(pw):
    await picked(pw, "@gator/compact")
    assert "No agent matches 'compact'." in last(pw)
    assert pw.gateway.sent == [] and pw.host.n == 0 and pw.host.delivered == []


# ---------------------------------------------------------------- the sticky target


async def test_commands_still_go_to_gator_while_an_agent_is_picked(pw):
    await picked(pw)
    await pw.say("@gator/list")
    assert "Other agents in this project:" in last(pw)
    assert pw.runner._target.name == "MergeBrain"
    await pw.say("anything")
    assert pw.gateway.sent == [("MergeBrain", "anything", "Teams chat")]


async def test_a_new_summon_replaces_the_target(pw):
    await picked(pw)
    await pw.say("@gator/DesignHead")
    assert pw.runner._target.name == "Design Head"


async def test_a_quote_reply_to_an_agent_goes_to_that_agent_even_when_another_is_picked(pw):
    await picked(pw, "@gator/MergeBrain hi")
    answer(pw, "Rebased onto main.")
    await pw.runner.tick()
    reply_id = str(9000 + len(pw.channel.posted) - 1)
    await pw.say("@gator/DesignHead")
    pw.seq += 1
    await pw.feed(InboundMessage(id=str(pw.seq), text="and then?", created_at=pw.clock.now, reply_to=reply_id))
    assert pw.gateway.sent[-1][:2] == ("MergeBrain", "and then?")
    assert pw.runner._target.name == "Design Head"


async def test_the_reply_keeps_the_agent_prefix(pw):
    await picked(pw, "@gator/MergeBrain hi")
    answer(pw, "Rebased onto main.")
    await pw.runner.tick()
    assert last(pw).startswith(f"[{commands.CROC} MergeBrain · Budget] Rebased onto main.")
    assert "Still with" not in last(pw)


async def test_the_first_reply_after_ten_quiet_minutes_adds_a_reminder(pw):
    await picked(pw, "@gator/MergeBrain hi")
    pw.clock.now += 11 * MINUTE
    await pw.say("@gator/list")
    answer(pw, "Rebased onto main.")
    await pw.runner.tick()
    assert last(pw).endswith("Still with MergeBrain. @gator/summon to switch.")
    pw.clock.now += MINUTE
    pw.host.states[PEER_PTY] = {"state": "idle", "at": pw.clock.now + 1}
    await pw.say("again")
    answer(pw, "Done again.")
    await pw.runner.tick()
    assert "Still with" not in last(pw)


# ---------------------------------------------------------------- letting go


async def test_bye_lets_the_agent_go(pw):
    await picked(pw)
    await pw.say("@gator/bye")
    assert pw.runner._target is None
    assert last(pw) == commands.chat_closed_bye(back=True)


async def test_stopall_lets_the_agent_go(pw):
    await picked(pw)
    await pw.say("@gator/stopall")
    assert pw.runner._target is None
    assert commands.back_with_gator() in last(pw)


async def test_the_chat_window_ending_lets_the_agent_go_and_says_why(pw):
    await picked(pw)
    pw.clock.now += commands.WINDOW_SECONDS + 1
    await pw.runner.tick()
    assert pw.runner._target is None
    assert last(pw) == commands.chat_closed_quiet(back=True)


async def test_the_master_switch_going_off_lets_the_agent_go(pw):
    await picked(pw)
    pw.runner.sync_enabled(False)
    assert pw.runner._target is None


async def test_twelve_hours_is_the_limit(pw):
    await picked(pw)
    pw.runner._target.since -= commands.TARGET_MAX_SECONDS
    await pw.runner.tick()
    assert pw.runner._target is None
    assert "12 hours with MergeBrain is the limit." in last(pw) and "Back with Gator." in last(pw)


async def test_an_agent_missing_for_thirty_seconds_lets_go_with_its_name(pw):
    await picked(pw)
    pw.gateway.listed.clear()
    pw.clock.now += 16
    await pw.runner.tick()
    assert pw.runner._target is not None
    pw.clock.now += 16
    await pw.runner.tick()
    assert pw.runner._target is not None
    pw.clock.now += 31
    await pw.runner.tick()
    assert pw.runner._target is None
    assert last(pw) == commands.summon_target_stopped("MergeBrain")
    assert "MergeBrain stopped. Back with Gator." in last(pw)


async def test_an_agent_that_blinks_out_of_the_listing_and_returns_is_kept(pw):
    await picked(pw)
    listed = list(pw.gateway.listed)
    pw.gateway.listed.clear()
    pw.clock.now += 16
    await pw.runner.tick()
    pw.gateway.listed.extend(listed)
    pw.clock.now += 16
    await pw.runner.tick()
    pw.clock.now += 40
    await pw.runner.tick()
    assert pw.runner._target is not None


async def test_text_for_an_agent_that_is_missing_is_not_sent_says_so_and_keeps_it_through_the_grace(pw):
    await picked(pw)
    pw.gateway.listed.clear()
    await pw.say("hello?")
    assert pw.gateway.sent == []
    assert pw.runner._target is not None
    assert last(pw) == commands.summon_missing("MergeBrain")
    assert "Your message was not sent." in last(pw)


async def test_text_for_an_agent_missing_past_the_grace_lets_it_go_and_says_not_sent(pw):
    await picked(pw)
    pw.gateway.listed.clear()
    await pw.say("hello?")
    pw.clock.now += runner_module.TARGET_MISSING_SECONDS + 1
    await pw.say("hello again?")
    assert pw.gateway.sent == []
    assert pw.runner._target is None
    assert last(pw) == commands.summon_target_stopped("MergeBrain", unsent=True)
    assert "Your message was not sent." in last(pw)


def test_every_path_that_drops_text_for_the_picked_agent_says_it_was_not_sent():
    assert "was not sent" in commands.summon_missing("X")
    assert "was not sent" in commands.summon_unreachable("X")
    assert "was not sent" in commands.summon_target_stopped("X", unsent=True)
    assert "was not sent" in commands.peer_gone()
    assert "was not sent" in commands.summon_back_unsent()


# ---------------------------------------------------------------- the table


@pytest.mark.parametrize("word", commands.COMMAND_WORDS)
async def test_every_command_word_is_handled_and_never_becomes_text_for_an_agent(tmp_path, word):
    w = PeerWorld(tmp_path, entry("MergeBrain"))
    await baselined(w)
    await w.say(f"@gator/{word}")
    assert w.channel.posted, f"@gator/{word} said nothing"
    assert w.host.delivered == [] and w.host.n == 0 and w.gateway.sent == []


def test_the_word_after_the_tag_is_a_command_only_if_the_table_has_it():
    for spec in commands.SPECS:
        assert commands.parse(f"@gator/{spec.word}").kind != "shortcut" or spec.word == "say"
    assert {"summon", "summonall"} <= set(commands.COMMAND_WORDS)


def test_help_files_each_command_under_its_group_heading():
    blocks = commands.help_text(chat_open=True, ticks=False).split("\n\n")
    for group in commands.HELP_GROUPS:
        block = next(b for b in blocks if b.startswith(f"{group}:\n"))
        listed = set(re.findall(r"@gator/([\w-]+) to ", block))
        assert listed == {spec.word for spec in commands.SPECS if spec.group == group}
    assert "@gator/hi" not in commands.help_text(chat_open=True) and "@gator/help" not in commands.help_text(True)


def test_hi_says_open_this_chat_only_while_it_is_closed():
    assert "`@gator/hi` to open this chat, then skip @gator." in commands.help_text(chat_open=False).replace("\n• ", "\n")
    open_text = commands.help_text(chat_open=True)
    assert "open this chat" not in open_text and "@gator/hi" not in open_text


def test_a_word_after_cancel_or_send_anyway_is_text_unless_it_follows_the_second_at():
    assert commands.parse("@gator cancel dinner") == commands.Command("send", text="cancel dinner")
    assert commands.parse("@gator send-anyway now") == commands.Command("send", text="send-anyway now")
    assert commands.parse("@gator/cancel dinner") == commands.Command("cancel", name="dinner")
    assert commands.parse("@gator cancel") == commands.Command("cancel")


# ---------------------------------------------------------------- names


async def test_session_names_count_up_per_project_and_skip_names_in_use():
    clock, host = Clock(), FakeHost()
    service = RemoteService(host, default_project=lambda: BUDGET, clock=clock)
    first = await service.start(BUDGET, "a")
    second = await service.start(OTHER, "b")
    assert (first.short, second.short) == ("remote-1", "remote-2")
    await service.stop(first.id)
    third = await service.start(BUDGET, "c")
    assert third.short == "remote-3"
    await service.stop(third.id)
    assert (await service.start(BUDGET, "d")).short == "remote-4"


# ---------------------------------------------------------------- the window opens only on a success


async def test_a_name_that_matches_nobody_leaves_the_window_closed(pw):
    await baselined(pw)
    await pw.say("@gator/typo")
    assert "No agent matches 'typo'." in last(pw)
    assert not pw.runner._window.is_open()
    await pw.say("a note to myself")
    assert pw.host.n == 0 and pw.gateway.sent == []


async def test_summon_with_nobody_running_leaves_the_window_closed(tmp_path):
    w = PeerWorld(tmp_path)
    await baselined(w)
    await w.say("@gator/summon")
    assert not w.runner._window.is_open()
    await w.say("@gator/summonall")
    assert last(w) == commands.summon_empty()
    assert not w.runner._window.is_open()


async def test_a_successful_summon_and_pick_open_the_window(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    assert pw.runner._window.is_open()
    pw.runner._window.close()
    await pw.say("@gator/MergeBrain")
    assert pw.runner._window.is_open()


async def test_a_duplicate_question_opens_the_window_so_the_number_can_answer(tmp_path):
    w = PeerWorld(tmp_path, entry("Memory", session_id="aaaaaaaa-1"), entry("Memory", session_id="bbbbbbbb-2"))
    await baselined(w)
    await w.say("@gator/Memory")
    assert w.runner._window.is_open()


async def test_a_failed_shortcut_does_not_close_a_window_that_is_already_open(pw):
    await baselined(pw)
    await pw.say("@gator/hi")
    await pw.say("@gator/typo")
    assert pw.runner._window.is_open()


# ---------------------------------------------------------------- a restart


async def test_a_quote_reply_to_an_agents_message_after_a_restart_still_goes_to_that_agent(pw):
    from remote.runner import RemoteRunner
    from remote.state import State

    await picked(pw, "@gator/MergeBrain hi")
    answer(pw, "Rebased onto main.")
    await pw.runner.tick()
    reply_id = str(9000 + len(pw.channel.posted) - 1)
    pw.gateway.sent.clear()
    again = RemoteRunner(
        pw.channel,
        pw.service,
        pw.guard,
        State(pw.tmp / "state.json"),
        clock=pw.clock,
        stale_seconds=900,
        branch_of=lambda path: "main",
        peers=pw.runner._peers,
    )
    again.sync_enabled(True)
    pw.runner = again
    pw.seq += 1
    await pw.feed(InboundMessage(id=str(pw.seq), text="and then?", created_at=pw.clock.now, reply_to=reply_id))
    assert pw.gateway.sent == [("MergeBrain", "and then?", "Teams chat")]


# ---------------------------------------------------------------- a duplicate menu


async def test_picking_gator_from_a_duplicate_menu_says_the_held_text_was_not_sent(tmp_path):
    w = PeerWorld(tmp_path, entry("Memory", session_id="aaaaaaaa-1"), entry("Memory", session_id="bbbbbbbb-2"))
    await baselined(w)
    await w.say("@gator/Memory hello there")
    await w.say("1")
    assert last(w) == commands.summon_back_unsent()
    assert w.gateway.sent == [] and w.host.n == 0 and w.runner._target is None


async def test_a_tagged_message_cancels_a_pending_pick(pw):
    await baselined(pw)
    await pw.say("@gator/summon")
    await pw.say("@gator/list")
    await pw.say("2")
    assert pw.runner._target is None
    await pw.say("@gator/summon")
    pw.channel.posted.clear()
    await pw.say("@gator thanks")
    assert pw.runner._menu is None
    assert not any("No agent matches" in m for m in pw.channel.posted)
    assert pw.gateway.sent == []


# ---------------------------------------------------------------- the shortcut and your own sessions


async def test_at_a_remote_session_name_reaches_that_session_and_does_not_say_no_match(pw):
    await baselined(pw)
    session = await pw.service.start(BUDGET, "first")
    pw.channel.posted.clear()
    await pw.say(f"@gator/{session.short} run the tests")
    assert not any("No agent matches" in m for m in pw.channel.posted)
    assert pw.runner._target is None
    assert pw.gateway.sent == []


async def test_a_reserved_word_is_never_matched_to_an_agent(tmp_path):
    w = PeerWorld(tmp_path, entry("all", session_id="cafe0000-1"))
    await baselined(w)
    await w.say("@gator/all")
    assert "No agent matches 'all'." in last(w)
    assert w.runner._target is None


# ---------------------------------------------------------------- your own lane is not an agent


async def test_a_woken_own_lane_is_not_listed_again_under_its_old_terminal(tmp_path):
    old = entry("get me caught up", session_id="cafe0000-1", state="suspended")
    w = PeerWorld(tmp_path, old, entry("MergeBrain"))
    await baselined(w)
    session = await w.service.start(BUDGET, "get me caught up")
    session.vendor_session_id = "cafe0000-1"
    assert session.pty_id != old["pty_id"]
    await w.say("@gator/summon")
    assert "MergeBrain" in last(w)
    assert "get me caught up" not in last(w) and "asleep" not in last(w)


async def test_an_own_lane_with_no_terminal_id_does_not_hide_anyone(tmp_path):
    w = PeerWorld(tmp_path, entry("MergeBrain"))
    await baselined(w)
    session = await w.service.start(BUDGET, "x")
    session.pty_id = ""
    await w.say("@gator/summon")
    assert "2. MergeBrain · live" in last(w)


# ---------------------------------------------------------------- the reply hint


def test_the_reply_hint_is_the_name_without_spaces_never_the_label():
    [part] = commands.peer_result("Design Head", "Budget", "Which one?\n1. a\n2. b", True)
    assert "`@gator/DesignHead a`" in part
    assert "@gator Design Head" not in part
    [part] = commands.peer_result("Design Head", "Budget", "Which one?\n1. a\n2. b", True, "DesignHead")
    assert "`@gator/DesignHead a`" in part


# ---------------------------------------------------------------- command-word names, bad saved state


def test_a_name_that_is_a_command_word_gets_the_quote_reply_hint_not_a_ref(pw):
    from types import SimpleNamespace

    for name in ("stop", "List", "all"):
        assert pw.runner._peer_ref(SimpleNamespace(name=name)) == ""
    assert pw.runner._peer_ref(SimpleNamespace(name="Design Head")) == "DesignHead"
    [part] = commands.peer_result("stop", "Budget", "Which one?\n1. a\n2. b", True, "")
    assert "@gator/stop" not in part
    assert "`@gator/" not in part


def test_a_name_that_is_one_of_this_chats_session_names_gets_no_ref(pw, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(pw.service, "list", lambda: [SimpleNamespace(short="remote-1")])
    assert pw.runner._peer_ref(SimpleNamespace(name="Remote-1")) == ""
    assert pw.runner._peer_ref(SimpleNamespace(name="Memory")) == "Memory"


def _runner_over_state(pw):
    from remote.runner import RemoteRunner
    from remote.state import State

    return RemoteRunner(
        pw.channel,
        pw.service,
        pw.guard,
        State(pw.tmp / "state.json"),
        clock=pw.clock,
        stale_seconds=900,
        branch_of=lambda path: "main",
        peers=pw.runner._peers,
    )


@pytest.mark.parametrize("bad", ["garbage", 7, {"a": 1}, [["only-one"]], [[1, 2, 3]], [None]])
def test_a_malformed_saved_message_record_starts_empty(pw, bad):
    from remote.state import State

    State(pw.tmp / "state.json").set_channel_value(pw.channel.name, runner_module.PEER_MESSAGES_KEY, bad)
    assert len(_runner_over_state(pw)._peer_messages) == 0
