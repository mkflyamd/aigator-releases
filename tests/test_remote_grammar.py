"""Commands are `@gator/word` (or `@gator word`) and the whole message. Bare words in the open chat are text."""

import re

import pytest

from remote import commands, runner as runner_module
from remote.commands import NEUTRAL_SLASH, Command, neutralise_leading, parse, parse_open
from tests.test_remote_chat_window import opened, say
from tests.test_remote_needs_you import several
from tests.test_remote_runner import World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


_PRIMARY_WORDS = [spec.word for spec in commands.SPECS]


def kind(message, **kwargs):
    command = parse(message, **kwargs)
    return command.kind if command else None


# ---------------------------------------------------------------- the whole message


@pytest.mark.parametrize("message", ["@gator/list", "@gator list", "@gator LIST", "@gator/LIST", "@gator/list.", "@gator/list!", "@gator list!", "@gator/list  ", "@gator what's the list?"])
def test_a_command_word_alone_is_a_command(message):
    assert kind(message) == "list"


@pytest.mark.parametrize("message", ["@gator list the files", "@gator status of the build please", "@gator stop the music", "@gator help me with this", "@gator hi there"])
def test_a_command_word_inside_a_sentence_is_text_for_the_agent(message):
    command = parse(message)
    assert command.kind == "send"
    assert command.text == message.split(" ", 1)[1]


def test_a_command_with_more_lines_is_text():
    assert parse("@gator list\nand then fix it").kind == "send"
    assert parse("@gator/list\nand then fix it").kind == "unknown"


@pytest.mark.parametrize("message", ["＠gator/list", "@ｇａｔｏｒ／ｌｉｓｔ", "@ga​tor/li​st", "@gator/list ", '<at id="0">gator</at>/list', "@gator​/list​", "<at>gator</at>/list"])
def test_compatibility_forms_zero_width_nbsp_and_mention_markup_are_normalised(message):
    assert kind(message) == "list"


@pytest.mark.parametrize(
    "message, expected",
    [
        ("@gator/stopall", Command("stop_all")),
        ("@gator/stopall!", Command("stop_all")),
        ("@gator/hello", Command("open")),
        ("@gator/start", Command("open")),
        ("@gator/help", Command("help")),
        ("@gator/", Command("help")),
        ("<at>gator</at>/hi", Command("open")),
        ("@gator/stop budget", Command("stop", name="budget")),
        ("@gator/stop", Command("stop")),
        ("@gator/status budget", Command("status", name="budget")),
        ("@gator/bye", Command("bye")),
        ("@gator/hi", Command("open")),
        ("@gator hello", Command("open")),
        ("@gator/cancel", Command("cancel")),
        ("@gator/send-anyway", Command("send_anyway")),
        ("@gator/esc", Command("interrupt")),
        ("@gator/esc budget", Command("interrupt", name="budget")),
        ("@gator", Command("help")),
    ],
)
def test_the_fixed_vocabulary(message, expected):
    assert parse(message) == expected


@pytest.mark.parametrize("message", ["@gator/stop all", "@gator/list please", "@gator/@hi", "@gator/hi there", "@gator stop all"])
def test_an_unknown_or_two_word_command_is_never_text_for_the_agent(message):
    assert parse(message) == Command("unknown")


@pytest.mark.parametrize("word", ["nope", "compact", "remote-2"])
def test_an_at_word_that_is_no_command_names_an_agent(word):
    assert parse(f"@gator/{word}") == Command("shortcut", name=word, text="")


def test_the_slash_form_is_gone():
    assert parse("@gator /hi") == Command("send", text=NEUTRAL_SLASH + "/hi")
    assert parse("@gator /list") == Command("send", text=NEUTRAL_SLASH + "/list")
    assert parse("@gator /stop all") == Command("send", text=NEUTRAL_SLASH + "/stop all")


def test_a_message_without_the_tag_is_not_ours():
    assert parse("list") is None
    assert parse("please @gator/list") is None


@pytest.mark.parametrize("message", ["@gator@list", "@gator@stop", "@gator@hi", "@gator@", "@gator@say hello", "@Gator@Stop"])
def test_the_earlier_at_form_is_a_hint_never_text_for_the_agent(message):
    assert parse(message) == Command("moved")
    assert parse(message, quoted=True) == Command("moved")


@pytest.mark.parametrize("message", ["@gator/hi", "<at>gator</at>/hi", "@Gator/Hi", "＠gator／hi"])
def test_the_slash_form_is_case_blind_and_survives_mentions_and_full_width(message):
    assert parse(message) == Command("open")


def test_a_path_or_url_that_contains_the_tag_is_not_a_command():
    assert parse("see https://x.example/@gator/hi") is None
    assert parse("please @gator/hi") is None


# ---------------------------------------------------------------- the open chat


@pytest.mark.parametrize("text", ["hi", "bye", "status", "list", "stop", "stop all", "help", "cancel", "esc", "what's the status?", "Hello"])
def test_bare_words_in_the_open_chat_are_never_commands(text):
    command = parse_open(text)
    assert command.kind == "send" and command.text == text and command.tagged is False


def test_a_bare_slash_word_in_the_open_chat_is_text_not_a_command():
    for text in ("/list", "/stop all", "/hi", "/bye"):
        assert parse_open(text) == Command("send", text=NEUTRAL_SLASH + text, tagged=False)


def test_an_unknown_bare_slash_word_is_text_with_the_slash_neutralised():
    command = parse_open("/compact")
    assert command.kind == "send" and command.text == NEUTRAL_SLASH + "/compact"


def test_ordinary_text_that_starts_with_a_slash_is_neutralised():
    assert parse_open("/compact now").text == NEUTRAL_SLASH + "/compact now"
    assert parse("@gator /compact now") == Command("send", text=NEUTRAL_SLASH + "/compact now")


# ---------------------------------------------------------------- quote-replies and forwards


@pytest.mark.parametrize(
    "message, expected",
    [
        ("@gator/stopall", Command("stop_all")),
        ("@gator/stop", Command("stop")),
        ("@gator/list", Command("list")),
        ("<at>gator</at>/stop", Command("stop")),
        ("@gator/cancel", Command("cancel")),
        ("@gator/send-anyway", Command("send_anyway")),
        ("@gator/esc", Command("interrupt")),
        ("@gator/cancel budget", Command("cancel", name="budget")),
    ],
)
def test_a_quote_reply_with_the_explicit_form_is_a_command(message, expected):
    assert parse(message, quoted=True) == expected


@pytest.mark.parametrize("message", ["@gator stopall", "@gator list", "@gator cancel", "@gator yes"])
def test_a_quoted_bare_word_is_text(message):
    command = parse(message, quoted=True)
    assert command == Command("send", text=message.split(" ", 1)[1])


def test_a_quoted_unknown_word_is_taught_back():
    assert parse("@gator/compact", quoted=True).kind == "shortcut"


def test_a_quote_reply_in_the_open_chat_is_never_a_command():
    assert parse_open("/stop all", quoted=True).kind == "send"
    assert parse_open("/list", quoted=True).kind == "send"


def test_an_empty_quote_reply_is_nothing():
    assert parse("@gator", quoted=True) is None


# ---------------------------------------------------------------- say and unknown words


def test_say_sends_literal_text_with_the_slash_neutralised():
    command = parse("@gator/say /compact")
    assert command == Command("send", text=NEUTRAL_SLASH + "/compact")


def test_say_keeps_a_command_word_as_text():
    assert parse("@gator/say list").text == "list"


def test_say_with_nothing_to_say_is_help():
    assert parse("@gator/say").kind == "help"


@pytest.mark.parametrize("word", ["compact", "clear", "exit", "init", "nope"])
def test_an_unknown_at_word_is_never_forwarded(word):
    assert parse(f"@gator/{word}").kind == "shortcut"


@pytest.mark.parametrize("word", ["/compact", "/clear", "/exit", "/init"])
def test_a_slash_word_after_the_tag_is_text_with_the_slash_neutralised(word):
    assert parse(f"@gator {word}") == Command("send", text=NEUTRAL_SLASH + word)


@pytest.mark.parametrize("text", ["/model opus", "/home/x.py is broken"])
def test_slash_text_with_more_than_one_word_is_sent_with_the_slash_neutralised(text):
    assert parse(f"@gator {text}") == Command("send", text=NEUTRAL_SLASH + text)


@pytest.mark.parametrize("text", ["!rm -rf x", "#remember this", " /clear", "!ls"])
def test_a_leading_bang_or_hash_is_neutralised_like_a_slash(text):
    assert neutralise_leading(text).startswith(NEUTRAL_SLASH)


@pytest.mark.parametrize("text", ["!ls -la", "#remember this"])
def test_bang_and_hash_text_is_sent_neutralised(text):
    assert parse(f"@gator {text}") == Command("send", text=NEUTRAL_SLASH + text)
    assert parse_open(text).text == NEUTRAL_SLASH + text


@pytest.mark.parametrize("text", ["the ™ sign and … dots", "family 👨‍👩‍👧 here", "ﬁne ① print"])
def test_the_text_sent_is_the_text_written(text):
    assert parse(f"@gator {text}") == Command("send", text=text)
    assert parse_open(text).text == text


async def test_an_unknown_at_word_never_reaches_the_agent_and_is_taught_back(w):
    await opened(w)
    w.channel.posted.clear()
    await say(w, "@gator/compact")
    assert w.host.delivered == []
    assert w.service.list() == []
    assert len(w.channel.posted) == 1
    text = w.channel.posted[0]
    assert "No agent matches 'compact'." in text and "Not a Gator command." not in text


@pytest.mark.parametrize("message", ["@gator/@hi", "@gator/stop all", "@gator stop all"])
async def test_an_unknown_command_in_the_open_chat_never_reaches_the_agent(w, message):
    await opened(w)
    w.channel.posted.clear()
    await say(w, message)
    assert w.host.delivered == [] and w.service.list() == []
    assert len(w.channel.posted) == 1 and "Not a Gator command." in w.channel.posted[0]


@pytest.mark.parametrize("message", ["@gator@stop", "@gator@stopall", "@gator@hi"])
async def test_the_earlier_at_form_is_answered_with_the_new_one_and_nothing_runs(w, message):
    await opened(w)
    w.channel.posted.clear()
    await say(w, message)
    assert w.host.delivered == [] and len(w.service.list()) == 0
    assert len(w.channel.posted) == 1
    assert "Commands now start with @gator/, not @gator@." in w.channel.posted[0] and "@gator/hi to see them." in w.channel.posted[0]


async def test_a_slash_word_after_the_tag_is_typed_as_text(w):
    await opened(w)
    await say(w, "@gator /hi")
    assert w.host.delivered == [("pty-1", NEUTRAL_SLASH + "/hi")]


async def test_a_teams_mention_markup_command_runs(w):
    await opened(w)
    w.channel.posted.clear()
    await say(w, "<at>gator</at>/list")
    assert w.host.delivered == [] and len(w.channel.posted) == 1


async def test_say_types_the_literal_text_into_the_agent(w):
    await opened(w)
    await say(w, "@gator/say /compact")
    assert w.host.delivered == [("pty-1", NEUTRAL_SLASH + "/compact")]


async def test_a_bare_slash_word_in_the_open_chat_is_typed_as_text_not_a_slash_command(w):
    await opened(w)
    await say(w, "/compact")
    assert w.host.delivered == [("pty-1", NEUTRAL_SLASH + "/compact")]


async def test_ordinary_text_in_the_open_chat_that_looks_like_a_command_word_goes_to_the_agent(w):
    await opened(w)
    await say(w, "@gator run the tests")
    for text in ("status", "list", "bye"):
        await say(w, text)
    await w.settle()
    assert [t for _, t in w.host.delivered] == ["run the tests", "status", "list", "bye"]
    assert len(w.service.list()) == 1 and w.runner._window.is_open()


async def test_a_command_word_inside_a_tagged_sentence_goes_to_the_agent(w):
    await opened(w)
    await say(w, "@gator list the files")
    assert w.host.delivered == [("pty-1", "list the files")]


# ---------------------------------------------------------------- stop with several sessions


async def test_stop_with_several_sessions_asks_which_and_never_stops_all(w):
    await several(w, 2)
    await say(w, "@gator/stop")
    assert w.host.killed == []
    assert len(w.channel.posted) == 1
    text = w.channel.posted[0]
    assert "Which session should stop?" in text and "Reply 1 or 2." in text
    assert "1. @gator/stop" in text and "2. @gator/stop" in text
    assert w.guard.armed is True


async def test_a_bare_number_answers_the_which_to_stop_question(w):
    await several(w, 2)
    await say(w, "@gator/stop")
    await say(w, "2")
    assert len(w.host.killed) == 1
    assert w.guard.armed is True


async def test_a_bare_number_with_no_question_asked_goes_to_the_agent(w):
    await opened(w)
    await say(w, "@gator run it")
    await say(w, "2")
    await w.settle()
    assert [t for _, t in w.host.delivered] == ["run it", "2"]
    assert w.host.killed == []


async def test_stop_all_stops_everything_and_turns_remote_control_off(w):
    await several(w, 2)
    await say(w, "@gator/stopall")
    assert len(w.host.killed) == 2
    assert w.guard.armed is False


async def test_stop_with_one_session_stops_it(w):
    await several(w, 1)
    await say(w, "@gator/stop")
    assert w.host.killed == ["pty-1"]


async def test_stop_with_a_name_stops_that_one(w):
    await several(w, 2)
    await say(w, "@gator/stop remote-2")
    assert w.host.killed == ["pty-2"]


# ---------------------------------------------------------------- the hi reply


def test_the_greeting_is_the_same_in_teams_and_slack_apart_from_backticks():
    teams = commands.greeting(False)
    assert teams.startswith(
        "[\U0001F40A Gator] On watch. Type a request, no @gator needed.\n\n"
        "No other agents are running. You are talking to Gator.\n\nAlso:\n• @gator/summon to "
    )
    assert teams.endswith("\n\nIt closes after 30 minutes of quiet.")
    assert commands.greeting(True) == re.sub(r"(@gator/[\w-]+)", r"`\1`", teams)
    assert "`" not in teams


def _invocation(word):
    return f"@gator/{word} hello" if word == "say" else f"@gator/{word}"


def test_every_command_the_parser_accepts_is_in_the_hi_reply_and_back():
    listed = set(re.findall(r"• @gator/([\w-]+) to ", commands.greeting(False)))
    assert listed == {word for word, _ in commands.GREETING_LINES}
    for spec in commands.SPECS:
        for word in (spec.word, *spec.aliases):
            assert parse(_invocation(word)).kind != "unknown", word
    for word in listed:
        assert parse(_invocation(word)).kind != "unknown", word


def test_the_hi_reply_is_one_command_per_line_and_short_enough_for_a_phone():
    lines = [line for line in commands.greeting(False).splitlines() if line.startswith("• ")]
    assert len(lines) == len(commands.GREETING_LINES) and all(len(line) <= 70 for line in lines)
    assert len(commands.greeting(False)) < 800


def test_no_command_has_a_space_in_its_word():
    assert all(" " not in word for spec in commands.SPECS for word in (spec.word, *spec.aliases))


async def test_the_hi_reply_posted_to_the_chat_lists_the_everyday_commands(w):
    await opened(w)
    assert set(re.findall(r"• @gator/([\w-]+) to ", w.channel.posted[-1])) == {word for word, _ in commands.GREETING_LINES}


def test_teams_copy_has_no_backticks_for_the_new_commands():
    for text in (
        commands.queued("budget"),
        commands.still_queued("budget"),
        commands.queue_full("budget", 5),
        commands.held("budget"),
        commands.held_joined("budget", 2),
        commands.hold_reminder("budget", "write the notes"),
        commands.typed_not_sent("budget"),
        commands.dropped(2),
        commands.not_a_command(False),
        commands.which_to_stop(["a", "b"]),
    ):
        assert "`" not in text and "<code>" not in text
