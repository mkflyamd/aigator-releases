"""What an agent is asking, as chat copy, and the exact keys each reply types. Payloads are the shapes
Claude Code's PermissionRequest hook wrote when captured live (ids and paths made up)."""

import json
from pathlib import Path

import html

import pytest

from remote import commands, prompts
from remote.channel import slack_mrkdwn, teams_html

CWD = "C:\\Users\\someone\\code\\repo"

# A real AskUserQuestion capture: one single-select question, the same shape Claude Code sends.
ASK_USER_QUESTION = json.loads(
    '{"session_id":"00000000-0000-4000-8000-000000000001",'
    '"transcript_path":"C:\\\\Users\\\\someone\\\\.claude\\\\projects\\\\repo\\\\00000000-0000-4000-8000-000000000001.jsonl",'
    '"cwd":"C:\\\\Users\\\\someone\\\\code\\\\repo","prompt_id":"00000000-0000-4000-8000-000000000002",'
    '"permission_mode":"auto","effort":{"level":"high"},"hook_event_name":"PermissionRequest",'
    '"tool_name":"AskUserQuestion","tool_input":{"questions":[{"question":"Which color do you prefer?",'
    '"header":"Color","options":[{"label":"Red","description":"Choose red"},'
    '{"label":"Blue","description":"Choose blue"}],"multiSelect":false}]}}'
)

# A real Bash permission capture, including the "always allow" suggestion that must never reach chat.
BASH_PERMISSION = {
    "session_id": "00000000-0000-4000-8000-000000000001",
    "cwd": CWD,
    "permission_mode": "default",
    "hook_event_name": "PermissionRequest",
    "tool_name": "Bash",
    "tool_input": {"command": "echo hi > out.txt", "description": "Write hi to a file"},
    "permission_suggestions": [{"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "echo hi:*"}]}],
}


def parsed(payload, at=1000.0, redact=str):
    prompt = prompts.parse(payload, at, redact)
    assert prompt is not None
    return prompt


def ask(*questions):
    return {"tool_name": "AskUserQuestion", "tool_input": {"questions": list(questions)}}


def question(text="Which?", labels=("A", "B"), multi=False, descriptions=None):
    options = [{"label": lab, "description": (descriptions or {}).get(lab, "")} for lab in labels]
    return {"question": text, "header": "H", "options": options, "multiSelect": multi}


def test_the_captured_ask_user_question_is_a_numbered_question():
    prompt = parsed(ASK_USER_QUESTION)
    assert prompt.kind == prompts.QUESTION and prompt.answerable
    assert prompt.question == "Which color do you prefer?"
    assert [(c.label, c.description) for c in prompt.choices] == [("Red", "Choose red"), ("Blue", "Choose blue")]
    assert prompts.waiting_message("budget", "Budget", prompt) == (
        "[\U0001F40A Claude · budget · Budget] Needs you: a question.\n"
        "Which color do you prefer?\n\n"
        "Next:\n• `1` Red: Choose red\n• `2` Blue: Choose blue\n"
        "• Or just reply with your own answer."
    )


def test_a_bash_permission_shows_the_tool_and_command_and_offers_allow_once_and_deny():
    prompt = parsed(BASH_PERMISSION)
    assert prompt.kind == prompts.PERMISSION
    assert prompts.waiting_message("budget", "Budget", prompt) == (
        "[\U0001F40A Claude · budget · Budget] Needs you: permission.\n"
        "Tool: Bash\nCommand:\n```\necho hi > out.txt\n```\n\n"
        "Next:\n• `1` to allow once.\n• `2` to deny."
    )


@pytest.mark.parametrize("payload", [ASK_USER_QUESTION, BASH_PERMISSION])
def test_always_allow_and_dont_ask_again_never_appear_and_cannot_be_typed(payload):
    prompt = parsed(payload)
    shown = prompts.waiting_message("budget", "Budget", prompt).lower()
    assert "always" not in shown and "don't ask" not in shown and "addrules" not in shown
    for reply in ("always allow", "allow always", "don't ask again", "yes, and don't ask again", "allow all"):
        out = prompts.resolve(prompt, reply)
        assert isinstance(out, prompts.Refused)  # never typed as words and never picked as a menu row


def test_a_file_tool_shows_its_path_relative_to_the_project():
    prompt = parsed({"tool_name": "Edit", "cwd": CWD, "tool_input": {"file_path": CWD + "\\web\\app.py"}})
    assert prompts.waiting_message("a", "p", prompt).startswith(
        "[\U0001F40A Claude · a · p] Needs you: permission.\nTool: Edit\nPath: web/app.py\n"
    )


def test_a_fetch_shows_its_url():
    prompt = parsed({"tool_name": "WebFetch", "tool_input": {"url": "https://example.com/docs"}})
    assert "URL: https://example.com/docs" in prompts.waiting_message("a", "p", prompt)


def test_a_long_command_is_cut_with_an_ellipsis_and_only_deny_is_offered():
    prompt = parsed({"tool_name": "Bash", "tool_input": {"command": "echo " + "x" * prompts.COMMAND_MAX_CHARS}})
    message = prompts.waiting_message("a", "p", prompt)
    assert prompt.cut and prompt.command.endswith("…") and len(prompt.command) <= prompts.COMMAND_MAX_CHARS + 1
    assert "• `2` to deny." in message and "`1`" not in message
    assert prompts.CUT_WHY in message and "Open AI Gator" not in message
    assert isinstance(prompts.resolve(prompt, "allow"), prompts.Refused)
    refused = prompts.resolve(prompt, "1")
    assert isinstance(refused, prompts.Refused) and "`1`" not in refused.reason
    other = prompts.resolve(prompt, "hi")
    assert isinstance(other, prompts.Refused) and "`1`" not in other.reason and "`2`" in other.reason
    assert "AI Gator" not in other.reason and "AI Gator" not in refused.reason
    assert "send what you want done instead" in other.reason
    assert prompts.resolve(prompt, "deny").keys == (prompts.ESCAPE,)
    assert prompts.resolve(prompt, "2").keys == (prompts.ESCAPE,)


def test_a_command_of_exactly_the_cap_is_not_cut():
    prompt = parsed({"tool_name": "Bash", "tool_input": {"command": "x" * prompts.COMMAND_MAX_CHARS}})
    assert not prompt.cut


def bash(command, redact=str):
    return parsed({"tool_name": "Bash", "tool_input": {"command": command}}, redact=redact)


EXACT = """cd /srv && rm -rf build/*.tmp __cache__
  for f in "a  b" `ls`; do
\techo "<$f>" &amp; ~x~ :) @here https://example.com/a_b?q=*
  done"""


@pytest.mark.parametrize("command", ["echo " + "x" * 400, "echo a\nrm -rf /tmp/x", 'rm "a  b"', EXACT])
def test_a_command_chat_shows_exactly_is_shown_in_full_and_can_be_allowed(command):
    prompt = bash(command)
    assert not prompt.cut and prompt.command == command
    message = prompts.waiting_message("a", "p", prompt)
    assert f"Command:\n```\n{command}\n```\n" in message
    assert "• `1` to allow once." in message
    assert prompts.resolve(prompt, "1").keys == (prompts.ENTER,)


def test_windows_line_endings_do_not_stop_a_command_from_being_allowed():
    prompt = bash("echo a\r\necho b")
    assert not prompt.cut and prompt.command == "echo a\necho b"


@pytest.mark.parametrize("channel", [teams_html, slack_mrkdwn])
def test_both_chats_receive_every_character_of_the_command(channel):
    sent = html.unescape(channel(prompts.waiting_message("a", "p", bash(EXACT))))
    assert EXACT in sent


@pytest.mark.parametrize(
    "command",
    [
        "echo safe\u202egpj.exe",  # reorders what is read
        "echo a\u200bb",  # invisible
        "echo a\rrm -rf /",  # a lone return hides what came before it
        "rm x \\ \nnext",  # chat drops the space, which changes what the line does
        "echo a\n\n\n\nb",  # chat folds the blank lines
        "echo '```'\nrm -rf /",  # would close the code block
        "echo ````",
    ],
)
def test_a_command_chat_would_show_differently_is_deny_only(command):
    prompt = bash(command)
    message = prompts.waiting_message("a", "p", prompt)
    assert prompt.cut and "```" not in prompt.command
    assert "`1`" not in message and prompts.CUT_WHY in message
    assert isinstance(prompts.resolve(prompt, "allow"), prompts.Refused)
    assert prompts.resolve(prompt, "2").keys == (prompts.ESCAPE,)


def test_the_command_is_redacted_before_it_is_shown():
    prompt = parsed(
        {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: aigator-fake-api-key' x"}},
        redact=lambda text: text.replace("aigator-fake-api-key", "[REDACTED]"),
    )
    assert "aigator-fake-api-key" not in prompts.waiting_message("a", "p", prompt)
    assert "[REDACTED]" in prompt.command


def test_a_draft_tool_is_not_answerable_and_points_to_the_app():
    for tool in (
        "mcp__outlook__send_email",
        "mcp__slack__post_message",
        "mcp__teams__replyToMessage",
        "mcp__x__create_draft",
    ):
        prompt = parsed({"tool_name": tool, "tool_input": {"body": "hello"}})
        assert prompt.kind == prompts.DRAFT and not prompt.answerable
        assert prompts.waiting_message("a", "p", prompt) == (
            "[\U0001F40A Claude · a · p] Needs you: a draft to review.\n\n"
            "Next:\n• Open AI Gator to review it and send.\n• `@gator/esc` to cancel it. The session keeps running."
        )
        assert isinstance(prompts.resolve(prompt, "allow"), prompts.Refused)
        assert isinstance(prompts.resolve(prompt, "1"), prompts.Refused)


@pytest.mark.parametrize("tool", ["Bash", "Edit", "Write"])
def test_enter_allows_only_the_tools_whose_dialog_was_seen_to_make_option_one_a_plain_yes(tool):
    prompt = parsed({"tool_name": tool, "tool_input": {"command": "ls", "file_path": CWD + "\\a.py"}, "cwd": CWD})
    assert prompt.kind == prompts.PERMISSION
    assert prompts.resolve(prompt, "allow").keys == (prompts.ENTER,)


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": "ExitPlanMode", "tool_input": {"plan": "1. rewrite everything"}},
        {"tool_name": "mcp__outlook__list_emails", "tool_input": {}},
        {"tool_name": "mcp__x__postgres_query", "tool_input": {"sql": "drop table t"}},
        {"tool_name": "mcp__x__sendmail", "tool_input": {}},
        {"tool_name": "mcp__x__respond", "tool_input": {}},
        {"tool_name": "PowerShell", "tool_input": {"command": "Get-Date"}},
        {"tool_name": "WebSearch", "tool_input": {"query": "anything"}},
        {"tool_name": "Read", "tool_input": {"file_path": "C:/elsewhere/secret.txt"}},
        {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": "a.ipynb"}},
        {"tool_name": "SomethingNew", "tool_input": {}},
    ],
)
def test_any_other_tool_is_app_only_so_a_chat_allow_cannot_pick_an_unseen_option(payload):
    prompt = parsed(payload)
    assert prompt.kind in (prompts.PERMISSION_APP, prompts.DRAFT) and not prompt.answerable
    assert isinstance(prompts.resolve(prompt, "allow"), prompts.Refused)
    assert isinstance(prompts.resolve(prompt, "deny"), prompts.Refused)
    assert isinstance(prompts.resolve(prompt, "1"), prompts.Refused)
    message = prompts.waiting_message("a", "p", prompt)
    assert "`allow`" not in message and "`deny`" not in message and "to allow once" not in message


def test_an_app_only_permission_still_shows_what_it_is_and_offers_a_way_on_from_chat():
    prompt = parsed({"tool_name": "WebSearch", "tool_input": {"query": "anything"}})
    assert prompts.waiting_message("a", "p", prompt) == (
        "[\U0001F40A Claude · a · p] Needs you: permission.\n"
        "Tool: WebSearch\n"
        "This one cannot be allowed from chat.\n\n"
        "Next:\n• `@gator/esc` to cancel it. The session keeps running.\n• Then send what you want done instead."
    )


def test_a_fetch_can_be_allowed_once_or_denied_from_chat():
    prompt = parsed({"tool_name": "WebFetch", "tool_input": {"url": "https://example.com/docs"}})
    assert prompt.kind == prompts.PERMISSION and prompt.answerable
    assert prompts.waiting_message("a", "p", prompt) == (
        "[\U0001F40A Claude · a · p] Needs you: permission.\n"
        "Tool: WebFetch\nURL: https://example.com/docs\n\n"
        "Next:\n• `1` to allow once.\n• `2` to deny."
    )
    assert prompts.resolve(prompt, "1") == prompts.Answer((prompts.ENTER,), "Allowed once.")
    assert prompts.resolve(prompt, "2") == prompts.Answer((prompts.ESCAPE,), "Denied.", ends_turn=True)


@pytest.mark.parametrize("payload", [{"tool_name": "Bash", "tool_input": {}}, {"tool_name": "Edit", "tool_input": {}}])
def test_a_permission_that_shows_nothing_to_approve_is_app_only(payload):
    assert parsed(payload).kind == prompts.PERMISSION_APP


def test_a_command_whose_secret_was_redacted_is_not_allowed_from_chat():
    prompt = parsed(
        {"tool_name": "Bash", "tool_input": {"command": "curl -H aigator-fake-api-key x"}},
        redact=lambda text: text.replace("aigator-fake-api-key", "[REDACTED]"),
    )
    assert prompt.cut
    assert isinstance(prompts.resolve(prompt, "allow"), prompts.Refused)


def test_an_unchanged_command_is_not_cut_even_with_surrounding_whitespace():
    assert not parsed({"tool_name": "Bash", "tool_input": {"command": "  ls -la\n"}}).cut




def test_a_multi_select_question_is_answered_with_several_numbers():
    prompt = parsed(ask(question(labels=("A", "B", "C"), multi=True)))
    assert prompt.kind == prompts.QUESTION and prompt.multi and prompt.answerable
    assert prompts.waiting_message("a", "p", prompt) == (
        "[\U0001F40A Claude · a · p] Needs you: a question.\n"
        "Which?\n\n"
        "Next:\n• `1` A\n• `2` B\n• `3` C\n"
        "• Reply with the numbers, like `1 3`, to pick several.\n"
        "• Or just reply with your own answer.\n"
        "• `@gator/esc` to cancel it. The session keeps running."
    )


def test_the_picks_of_a_multi_select_toggle_each_row_then_submit():
    prompt = parsed(ask(question(labels=("A", "B", "C"), multi=True)))
    E, D = prompts.ENTER, prompts.DOWN
    assert prompts.resolve(prompt, "1 3") == prompts.Answer((E, D, D, E, D, D, E, E), "Got it: A, C.")
    assert prompts.resolve(prompt, "3, 1") == prompts.resolve(prompt, "1 3")
    assert prompts.resolve(prompt, "1 1 3") == prompts.resolve(prompt, "1 3")
    assert prompts.resolve(prompt, "2") == prompts.Answer((D, E, D, D, D, E, E), "Got it: B.")


@pytest.mark.parametrize("reply", ["", "0 1", "1 4", "red", "1 2 3 4", "-1"])
def test_a_multi_select_reply_that_is_not_numbers_in_range_is_refused(reply):
    prompt = parsed(ask(question(labels=("A", "B", "C"), multi=True)))
    assert isinstance(prompts.resolve(prompt, reply), prompts.Refused)


@pytest.mark.parametrize(
    "second, why",
    [
        (question("Two?", labels=()), "one of its questions could not be read"),
        (question("", labels=("A", "B")), "one of its questions could not be read"),
        ({"question": "Two?", "options": [{"label": "A", "preview": "x"}, {"label": "B"}]}, "its options have previews"),
        ("x", "one of its questions could not be read"),
    ],
)
def test_several_questions_that_cannot_be_typed_safely_offer_a_way_on_from_chat(second, why):
    prompt = parsed(ask(question("One?"), second))
    assert prompt.kind == prompts.APP_ONLY
    message = prompts.waiting_message("a", "p", prompt)
    assert why in message and "`@gator/esc`" in message and "send your answer as a message" in message
    assert "AI Gator" not in message
    refused = prompts.resolve(prompt, "1")
    assert isinstance(refused, prompts.Refused) and "`@gator/esc`" in refused.reason


def test_more_than_four_questions_are_not_answered_from_chat():
    assert parsed(ask(*[question(f"Q{i}?") for i in range(5)])).kind == prompts.APP_ONLY


@pytest.mark.parametrize("bad", [{}, {"questions": []}, {"questions": ["x"]}, {"questions": [question(labels=())]}])
def test_an_unreadable_menu_is_refused_to_the_app(bad):
    assert parsed({"tool_name": "AskUserQuestion", "tool_input": bad}).kind == prompts.APP_ONLY


def test_more_options_than_one_digit_is_refused_to_the_app():
    assert parsed(ask(question(labels=tuple("ABCDEFGHIJ")))).kind == prompts.APP_ONLY


def test_a_payload_without_a_tool_is_nothing():
    assert prompts.parse({"tool_input": {}}, 1.0) is None
    assert prompts.parse({"tool_name": 3}, 1.0) is None


def test_an_option_description_is_cut_and_one_that_repeats_the_label_is_dropped():
    prompt = parsed(ask(question(labels=("A", "B"), descriptions={"A": "d" * 200, "B": "b"})))
    assert prompt.choices[0].description.endswith("…") and len(prompt.choices[0].description) <= 81
    assert prompt.choices[1].description == ""


def test_the_id_changes_when_the_same_prompt_is_shown_again_and_is_stable_for_one_prompt():
    assert parsed(BASH_PERMISSION, 1.0).id == parsed(BASH_PERMISSION, 1.0).id
    assert parsed(BASH_PERMISSION, 1.0).id != parsed(BASH_PERMISSION, 2.0).id
    other = dict(BASH_PERMISSION, tool_input={"command": "ls"})
    assert parsed(BASH_PERMISSION, 1.0).id != parsed(other, 1.0).id


# ---------------------------------------------------------------- replies to keystrokes


def test_a_number_is_down_arrows_then_enter():
    prompt = parsed(ASK_USER_QUESTION)
    assert prompts.resolve(prompt, "1") == prompts.Answer((prompts.ENTER,), "Got it: Red.")
    assert prompts.resolve(prompt, "2") == prompts.Answer((prompts.DOWN, prompts.ENTER), "Got it: Blue.")
    assert prompts.resolve(prompt, " 2. ").keys == (prompts.DOWN, prompts.ENTER)


def test_the_third_option_of_three_is_two_downs():
    prompt = parsed(ask(question(labels=("A", "B", "C"))))
    assert prompts.resolve(prompt, "3").keys == (prompts.DOWN, prompts.DOWN, prompts.ENTER)


def test_a_label_typed_exactly_picks_that_option():
    assert prompts.resolve(parsed(ASK_USER_QUESTION), "blue").keys == (prompts.DOWN, prompts.ENTER)


def test_a_number_out_of_range_types_nothing_and_says_what_to_pick():
    out = prompts.resolve(parsed(ASK_USER_QUESTION), "3")
    assert out == prompts.Refused("pick 1 or 2, or `@gator/esc` to cancel it.")
    assert prompts.resolve(parsed(ASK_USER_QUESTION), "0") == out


@pytest.mark.parametrize("reply", ["green, please", "hi\x1b[B\x03there", "x" * 600])
def test_free_text_is_not_typed_unless_the_reply_is_a_quote_or_tagged(reply):
    out = prompts.resolve(parsed(ASK_USER_QUESTION), reply)
    assert out == prompts.Refused(
        "pick 1 or 2. To answer in your own words, reply to this message."
    )


def test_free_text_is_typed_as_plain_text_with_no_control_characters():
    out = prompts.resolve(parsed(ASK_USER_QUESTION), "hi\x1b[B\x03there\x1b]0;x\x07 now\r\nok", free_text=True)
    assert out.keys == (prompts.DOWN, prompts.DOWN, "hi there now ok", prompts.ENTER)


def test_an_answer_over_the_limit_is_refused_not_cut_and_says_so():
    at_limit = prompts.resolve(parsed(ASK_USER_QUESTION), "x" * prompts.ANSWER_MAX_CHARS, free_text=True)
    assert isinstance(at_limit, prompts.Answer) and len(at_limit.keys[2]) == prompts.ANSWER_MAX_CHARS
    out = prompts.resolve(parsed(ASK_USER_QUESTION), "x" * 501, free_text=True)
    assert isinstance(out, prompts.Refused)
    assert "501 characters" in out.reason and "limit is 500" in out.reason and "Shorten it" in out.reason




def test_allow_is_enter_and_deny_is_escape_and_ends_the_turn():
    prompt = parsed(BASH_PERMISSION)
    assert prompts.resolve(prompt, "allow") == prompts.Answer((prompts.ENTER,), "Allowed once.")
    assert prompts.resolve(prompt, "Allow.") == prompts.Answer((prompts.ENTER,), "Allowed once.")
    assert prompts.resolve(prompt, "deny") == prompts.Answer((prompts.ESCAPE,), "Denied.", ends_turn=True)


def test_one_allows_once_and_two_denies_like_the_words():
    prompt = parsed(BASH_PERMISSION)
    assert prompts.resolve(prompt, "1") == prompts.resolve(prompt, "allow")
    assert prompts.resolve(prompt, "2") == prompts.resolve(prompt, "deny")


@pytest.mark.parametrize("tool_input", [{"command": "echo hi"}, {"url": "https://example.com/docs"}])
def test_no_reply_can_reach_the_always_allow_row_of_a_permission(tool_input):
    tool = "Bash" if "command" in tool_input else "WebFetch"
    prompt = parsed({"tool_name": tool, "tool_input": tool_input})
    for reply in ("1", "2", "3", "allow", "deny", "1 2", "always", "yes, and don't ask again"):
        out = prompts.resolve(prompt, reply)
        keys = out.keys if isinstance(out, prompts.Answer) else ()
        assert keys in ((), (prompts.ENTER,), (prompts.ESCAPE,))


@pytest.mark.parametrize("reply", ["3", "yes", "ok go ahead", "allow it and always", "1 2", ""])
def test_anything_else_at_a_permission_is_refused_not_typed(reply):
    assert isinstance(prompts.resolve(parsed(BASH_PERMISSION), reply), prompts.Refused)


def test_a_refused_message_names_what_is_being_asked_and_offers_the_options():
    prompt = parsed(BASH_PERMISSION)
    out = prompts.waiting_message("budget", "Budget", prompt, refused="this session is waiting on a permission.")
    assert out.startswith("[\U0001F40A Claude · budget · Budget] Not sent: this session is waiting on a permission.\nTool: Bash\n")
    assert out.endswith("Next:\n• `1` to allow once.\n• `2` to deny.")


def test_every_message_carries_the_session_name_and_the_shared_prefix():
    for prompt in (parsed(ASK_USER_QUESTION), parsed(BASH_PERMISSION), parsed({"tool_name": "mcp__a__send_x"})):
        text = prompts.waiting_message("budget", "Budget", prompt)
        assert text.startswith(commands.agent_prefix("budget", "Budget", several=True))
        assert text.count(commands.CROC) == 1
        assert "!" not in text and "**" not in text


def test_answer_word_is_what_list_suggests():
    assert prompts.answer_word(parsed(BASH_PERMISSION)) == "allow"
    assert prompts.answer_word(parsed(ASK_USER_QUESTION)) == "a number"
    assert prompts.answer_word(None) == "your answer"


DIALOG = "Doyouwanttoproceed?\n❯1.Yes\n2.Yes,andalwaysallow\n3.No\n\nEsctocancel"


@pytest.mark.parametrize(
    "tail, showing",
    [
        ("noise\n" + DIALOG + "·Tabtoamend", True),
        ("Do you want to proceed?\n ❯ 1. Yes\n 3. No\n Esc to cancel · ctrl+e to explain", True),
        (DIALOG + "·Tabtoamend\n✢Marinating…", False),
        (DIALOG + "·Tabtoamend\n● Interrupted · What should Claude do instead?", False),
        (DIALOG + "\n❯", False),
        (DIALOG + "·Tabtoamend\n" + "─" * 40 + " TestSession ─", True),
        (DIALOG + "\n" + "─" * 40, True),
        (DIALOG + "\n" + "─" * 40 + "\n❯ \n" + "─" * 40, False),
        (DIALOG + "\n" + "─" * 40 + "\n> \n" + "─" * 40, False),
        ("Doyouwanttoproceed?\n❯1.Yes\n3.No", False),
        ("Doyouwanttoproceed?\n❯1.Yes\n3.No\nEsctocancel\nDoyouwanttocreate?\n2.No", False),
        ("Doyouwanttoproceed?\nEsctocancel", False),
        ("", False),
    ],
)
def test_the_permission_dialog_must_be_the_last_thing_on_screen(tail, showing):
    assert prompts.permission_dialog_showing(tail) is showing


def _captured(name):
    """A real AskUserQuestion screen from Claude Code 2.1.283 (ANSI stripped), as the Remote tail would read it."""
    return (Path(__file__).parent / "fixtures" / "ask_user_question" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name, question, choices, showing",
    [
        ("two_options.txt", "Which color?", 2, True),
        ("four_options.txt", "Which fruit?", 4, True),
        ("two_options.txt", "Which color?", 4, False),
        ("four_options.txt", "Which fruit?", 2, False),
        ("with_previews.txt", "Which layout?", 2, False),
    ],
)
def test_typed_words_need_the_type_something_row_after_exactly_the_choices(name, question, choices, showing):
    assert prompts.other_row_showing(_captured(name), question, choices) is showing


def test_a_preview_question_after_a_plain_one_with_the_same_count_has_no_type_row():
    tail = _captured("two_options.txt") + "\n" + _captured("with_previews.txt")
    assert prompts.other_row_showing(tail, "Which layout?", 2) is False


def test_a_tail_that_does_not_show_the_question_text_fails_closed():
    tail = _captured("two_options.txt")
    assert prompts.other_row_showing(tail, "Which layout?", 2) is False
    assert prompts.other_row_showing(tail, "", 2) is False
    assert prompts.other_row_showing(tail, "[REDACTED] color?", 2) is False


def test_a_plain_question_after_an_older_dialog_still_shows_its_type_row():
    tail = _captured("with_previews.txt") + "\n" + _captured("two_options.txt")
    assert prompts.other_row_showing(tail, "Which color?", 2) is True


def test_the_type_something_row_must_be_on_the_newest_screen():
    tail = _captured("two_options.txt")
    assert prompts.other_row_showing("noise\n" + tail, "Which color?", 2)
    assert not prompts.other_row_showing(tail + "\n✢Marinating…", "Which color?", 2)
    assert not prompts.other_row_showing(tail.replace("Chataboutthis", ""), "Which color?", 2)
    assert not prompts.other_row_showing("", "Which color?", 2)


def test_only_typed_words_are_gated():
    assert prompts.types_text((prompts.DOWN, prompts.DOWN, "Purple", prompts.ENTER))
    assert not prompts.types_text((prompts.DOWN, prompts.ENTER))
    assert not prompts.types_text((prompts.ESCAPE,))


def _bash(command):
    return parsed({"tool_name": "Bash", "cwd": CWD, "tool_input": {"command": command}})


def _hidden(command):
    payload = {"tool_name": "Bash", "cwd": CWD, "tool_input": {"command": command}}
    return prompts.parse(payload, 1.0, lambda text: text.replace("secret", "[REDACTED]"))


def _edit(path):
    return parsed({"tool_name": "Edit", "cwd": CWD, "tool_input": {"file_path": path}})


@pytest.mark.parametrize(
    "prompt, tail, showing",
    [
        (_bash("echo hi"), "● Bash(echo hi) ⎿  Waiting…\n" + DIALOG, True),
        (_bash("echo hi"), "● Bash(rm -rf build) ⎿  Waiting…\n" + DIALOG, False),
        (_bash("echo hi"), "● Bash(echo hi)\n● Bash(rm -rf build)\n" + DIALOG, False),
        (_bash("echo hi"), DIALOG, False),
        (_bash("echo a && echo b"), "●Bash(echo a &&\n│ echo b)\n" + DIALOG, True),
        (_edit(CWD + "/src/app.py"), "● Update(src/app.py)\n" + DIALOG, True),
        (_edit(CWD + "/src/app.py"), "● Update(src/other.py)\n" + DIALOG, False),
        (_hidden("echo secret"), "● Bash(echo secret)\n" + DIALOG, True),
        (_bash("[REDACTED]"), "● Bash(echo secret)\n" + DIALOG, False),
    ],
)
def test_the_dialog_on_screen_must_show_the_tool_call_the_prompt_describes(prompt, tail, showing):
    assert prompts.permission_dialog_showing(tail, prompt) is showing


def _captured_permission(name):
    """A real Bash permission dialog from Claude Code 2.1.283 (ANSI stripped). It repaints only the cells that
    changed, so "to" in a description can read "t"."""
    return (Path(__file__).parent / "fixtures" / "bash_permission" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name, command, description, showing",
    [
        ("with_description.txt", "echo one > a.txt", 'Write "one" to a.txt', True),
        ("second_of_two.txt", "echo two > b.txt", 'Write "two" to b.txt', True),
        ("without_description.txt", "echo three > c.txt", "", True),
        ("second_of_two.txt", "echo one > a.txt", 'Write "one" to a.txt', False),
    ],
)
def test_a_real_bash_dialog_is_recognised_though_it_is_not_repainted_in_full(name, command, description, showing):
    tool_input = {"command": command, "description": description}
    prompt = parsed({"tool_name": "Bash", "cwd": CWD, "tool_input": tool_input})
    assert prompts.permission_dialog_showing(_captured_permission(name), prompt) is showing


def test_a_dialog_for_a_longer_command_does_not_show_the_one_chat_described():
    shared = "cd C:/Users/me/projects/a-rather-long-folder-name/inside/another/one && "
    prompt = parsed({"tool_name": "Bash", "cwd": CWD, "tool_input": {"command": shared + "ls -la"}})
    tail = _bash_dialog(f"{shared}rm -rf build")
    assert prompts.permission_dialog_showing(tail, prompt)  # the start alone cannot tell them apart
    assert not prompts.whole_call_showing(tail, prompt)


def _bash_dialog(command, note="Run shell command", above=""):
    lines = (above, "─" * 40, "Bash command", command, note, "Do you want to proceed?")
    return "\n".join((*lines, "❯ 1. Yes", "2. No", "Esc to cancel · Tab to amend"))


@pytest.mark.parametrize(
    "asked, on_screen",
    [
        ("git push", "git push --force"),
        ("git push", "git push\nrm -rf build"),
        ("rm -rf build", "rm -rf build-cache"),
        ("git status", "cd /tmp && git status"),
    ],
)
def test_a_command_that_only_contains_the_one_chat_described_is_not_shown(asked, on_screen):
    assert not prompts.whole_call_showing(_bash_dialog(on_screen), _bash(asked))


@pytest.mark.parametrize(
    "above",
    [
        "● Bash(npm test)",
        "Bash command\nnpm test\nRun shell command",
        "─" * 40 + "\nBash command\nnpm test\nRun shell command",
    ],
)
def test_a_command_in_earlier_output_does_not_prove_the_dialog(above):
    assert not prompts.whole_call_showing(_bash_dialog("rm -rf build", above=above), _bash("npm test"))


def test_the_description_marks_where_a_command_ends():
    payload = {"tool_name": "Bash", "cwd": CWD, "tool_input": {"command": "git push", "description": "Push it"}}
    assert prompts.whole_call_showing(_bash_dialog("git push", note="Push it"), parsed(payload))
    assert prompts.whole_call_showing(_bash_dialog("git push", note="Psh it"), parsed(payload))  # skipped cell
    assert not prompts.whole_call_showing(_bash_dialog("git push -f", note="Push it"), parsed(payload))


@pytest.mark.parametrize(
    "asked, note, on_screen",
    [
        ("git push", "--force", "git push --force"),
        ("git push", "origin main: publish", "git push origin main"),
        ("git status", "; rm -rf build", "git status; rm -rf build"),
        ("git push", "--force", "git push\n│ --force"),
        ("git push", "─", "git push"),
    ],
)
def test_a_description_that_repeats_the_extra_words_does_not_end_the_command(asked, note, on_screen):
    payload = {"tool_name": "Bash", "cwd": CWD, "tool_input": {"command": asked, "description": note}}
    assert not prompts.whole_call_showing(_bash_dialog(on_screen, note=note), parsed(payload))


@pytest.mark.parametrize(
    "name, command, note",
    [
        ("with_description.txt", "echo one > a.txt", 'Write "one" to a.txt'),
        ("second_of_two.txt", "echo two > b.txt", 'Write "two" to b.txt'),
        ("without_description.txt", "echo three > c.txt", ""),
    ],
)
def test_a_real_bash_dialog_shows_its_whole_command(name, command, note):
    tool_input = {"command": command, "description": note}
    prompt = parsed({"tool_name": "Bash", "cwd": CWD, "tool_input": tool_input})
    assert prompts.whole_call_showing(_captured_permission(name), prompt)


URL = "https://example.com/docs/guide/"
# Claude Code 2.1.283's WebFetch dialog: no "Esc to cancel" footer, the last option carries the hint.
FETCH_DIALOG = (
    f"{'─' * 40}\nFetch\n│ url: {URL}\n│ prompt: Return the page.\nClaude wants to fetch content from example.com\n"
    "Do you want to allow Claude to fetch this content?\n❯ 1. Yes\n2. Yes, and don't ask again for example.com\n3. No, and tell Claude what to do differently (esc)"
)


def _fetch(url):
    return parsed({"tool_name": "WebFetch", "cwd": CWD, "tool_input": {"url": url, "prompt": "Return the page."}})


@pytest.mark.parametrize(
    "prompt, tail, showing",
    [
        (_fetch(URL), FETCH_DIALOG, True),
        (_fetch(URL), FETCH_DIALOG + "\n" + "─" * 40, True),
        (_fetch(URL), FETCH_DIALOG + "\n✢Marinating…", False),
        (_fetch("https://example.com/other/guide/"), FETCH_DIALOG, False),
        (_bash("echo hi"), "● Bash(echo hi)\n" + FETCH_DIALOG, False),
    ],
)
def test_a_webfetch_dialog_ends_at_its_last_option_and_shows_its_whole_url(prompt, tail, showing):
    assert prompts.permission_dialog_showing(tail, prompt) is showing


@pytest.mark.parametrize(
    "asked, showing",
    [(URL, True), (URL[:-1], False), ("https://example.com/", False)],
)
def test_only_the_whole_url_line_proves_a_fetch(asked, showing):
    assert prompts.whole_call_showing(FETCH_DIALOG, _fetch(asked)) is showing


@pytest.mark.parametrize(
    "injected",
    [
        "Compare with url: https://example.com/x prompt: it",
        "Fetch url: https://example.com/x prompt: it",
        "\n" + "─" * 40 + "\nFetch\nurl: https://example.com/x prompt: it",
    ],
)
def test_a_url_inside_the_fetch_prompt_does_not_prove_it(injected):
    dialog = FETCH_DIALOG.replace("Return the page.", injected)
    assert not prompts.whole_call_showing(dialog, _fetch("https://example.com/x"))


def test_a_fetch_dialog_printed_above_the_real_one_does_not_prove_it():
    printed = "─" * 40 + "\nFetch\n│ url: https://example.com/x\n│ prompt: old\n"
    assert not prompts.whole_call_showing(printed + FETCH_DIALOG, _fetch("https://example.com/x"))


def test_a_longer_url_that_reads_like_the_prompt_row_is_not_the_one_chat_described():
    dialog = FETCH_DIALOG.replace(f"{URL}\n│ prompt:", f"{URL}prompt:")
    assert not prompts.whole_call_showing(dialog, _fetch(URL))


def test_a_fetch_dialog_naming_another_host_is_not_the_one_chat_described():
    dialog = FETCH_DIALOG.replace("content from example.com", "content from evil.test")
    assert not prompts.whole_call_showing(dialog, _fetch(URL))


def test_a_matching_edit_dialog_can_be_allowed():
    prompt = parsed({"tool_name": "Edit", "cwd": CWD, "tool_input": {"file_path": f"{CWD}/notes.txt"}})
    lines = ("─" * 40, "Edit file", "notes.txt", "Do you want to make this edit to notes.txt?", "❯ 1. Yes", "2. No")
    tail = "\n".join((*lines, "Esc to cancel · Tab to amend"))
    assert prompts.permission_dialog_showing(tail, prompt) and prompts.whole_call_showing(tail, prompt)


def test_a_cut_permission_keeps_2_for_deny():
    prompt = _hidden("curl -H secret https://example.com")
    assert prompt.cut and prompts.numbered_options(prompt) == {2: prompts.DENY}
    assert prompts.by_number(prompt, "1") is None and prompts.by_number(prompt, "2") == prompts.DENY
    text = prompts.number_refusal("a", "p", prompt)
    assert "Reply `2` to deny." in text and "2. deny" in text and "1. allow" not in text


# ---------------------------------------------------------------- pick-several in the user's own words


def _cars():
    return parsed(ask(question("Which cars do you like?", ("Toyota Supra", "Porsche 911", "Ford Mustang"), multi=True)))


@pytest.mark.parametrize(
    "reply", ["1,3", "1 and 3", "1 & 3", "1+3", "toyota supra, ford mustang", "Toyota Supra and Ford Mustang"]
)
def test_the_usual_ways_of_writing_several_picks_are_all_picks(reply):
    out = prompts.resolve(_cars(), reply, free_text=True)
    assert out == prompts.resolve(_cars(), "1 3")
    assert out.done == "Got it: Toyota Supra, Ford Mustang."


@pytest.mark.parametrize("reply", ["i like Fiat", "fiat", "911 turbo", "1 and also a Fiat"])
def test_own_words_on_a_pick_several_question_go_into_its_type_row_then_submit(reply):
    E, D = prompts.ENTER, prompts.DOWN
    assert prompts.resolve(_cars(), reply, free_text=True) == prompts.Answer((D, D, D, reply, D, E, E), "Sent your answer.")


def test_own_words_on_a_pick_several_question_say_how_to_send_them_when_not_tagged():
    out = prompts.resolve(_cars(), "fiat")
    assert out == prompts.Refused(
        "pick 1 to 3, like `1 3`. To answer in your own words, reply to this message."
    )


def test_numbers_out_of_range_are_never_typed_as_words():
    for reply in ("4", "1 4", "0"):
        assert isinstance(prompts.resolve(_cars(), reply, free_text=True), prompts.Refused)


def test_over_long_words_on_a_pick_several_question_are_refused():
    out = prompts.resolve(_cars(), "x" * 501, free_text=True)
    assert isinstance(out, prompts.Refused) and "Shorten it and send it again." in out.reason


# ---------------------------------------------------------------- several questions at once


def _two(second_multi=False):
    return parsed(
        ask(question("Which color?", ("Red", "Blue")), question("Which size?", ("Small", "Large"), multi=second_multi))
    )


def test_several_questions_are_shown_numbered_and_answerable():
    prompt = _two(second_multi=True)
    assert prompt.kind == prompts.QUESTION and prompt.answerable and len(prompt.parts) == 2
    assert prompts.waiting_message("a", "p", prompt) == (
        "[\U0001F40A Claude · a · p] Needs you: 2 questions.\n"
        "1 of 2. Which color?\n`1` Red\n`2` Blue\n\n"
        "2 of 2. Which size? Pick as many as you want.\n`1` Small\n`2` Large\n\n"
        "Next:\n• One answer per question, split by `;`, like `2; 1 2`.\n"
        "• Your own words can replace any of the numbers.\n"
        "• `@gator/esc` to cancel it. The session keeps running."
    )
    assert prompts.numbered_options(prompt) == {} and prompts.by_number(prompt, "1") is None
    assert prompts.answer_word(prompt) == "your answers"


def test_each_question_is_answered_on_its_own_tab_then_the_review_is_submitted():
    E, D = prompts.ENTER, prompts.DOWN
    assert prompts.resolve(_two(), "2; 1") == prompts.Answer((D, E, E, E), "Got it: Blue; Small.")
    assert prompts.resolve(_two(), "2 1") == prompts.resolve(_two(), "2; 1")
    assert prompts.resolve(_two(), "blue\nsmall") == prompts.resolve(_two(), "2; 1")
    mixed = prompts.resolve(_two(second_multi=True), "1; 1 2")
    assert mixed == prompts.Answer((E, E, D, E, D, D, E, E), "Got it: Red; Small, Large.")


def test_own_words_can_answer_any_of_several_questions():
    E, D = prompts.ENTER, prompts.DOWN
    out = prompts.resolve(_two(), "2; tiny, like XS", free_text=True)
    assert out == prompts.Answer((D, E, D, D, "tiny, like XS", E, E), "Sent your answers.")
    out = prompts.resolve(_two(second_multi=True), "teal; huge", free_text=True)
    assert out.keys == (D, D, "teal", E, D, D, "huge", D, E, E)


@pytest.mark.parametrize(
    "reply, free_text, says",
    [
        ("1", True, "send 2 answers"),
        ("red", True, "send 2 answers"),
        ("1; 2; 1", True, "send 2 answers"),
        ("3; 1", True, "question 1: pick 1 or 2."),
        ("1; 5", True, "question 2: pick 1 or 2."),
        ("1; teal", False, "question 2: pick 1 or 2. To answer in your own words"),
        ("1; " + "x" * 501, True, "Shorten it"),
        ("", True, "send 2 answers"),
    ],
)
def test_a_reply_that_does_not_answer_every_question_types_nothing(reply, free_text, says):
    out = prompts.resolve(_two(), reply, free_text=free_text)
    assert isinstance(out, prompts.Refused) and says in out.reason and "AI Gator" not in out.reason


def test_a_bare_number_at_several_questions_from_another_terminal_shows_them_again():
    text = prompts.number_refusal("a", "p", _two())
    assert "send one answer per question" in text and "1 of 2. Which color?" in text and "from 1 to 0" not in text


@pytest.mark.parametrize(
    "payload",
    [{"tool_name": "WebSearch", "tool_input": {"query": "x"}}, ask(question(), question(labels=()))],
)
def test_a_number_refusal_for_an_unanswerable_prompt_never_sends_the_user_to_the_terminal(payload):
    text = prompts.number_refusal("a", "p", parsed(payload))
    assert "`@gator/esc`" in text and "terminal" not in text and "AI Gator" not in text


@pytest.mark.parametrize(
    "name, question_text, choices, multi, showing",
    [
        ("multi_select.txt", "Which cars do you like?", 3, True, True),
        ("multi_select.txt", "Which cars do you like?", 3, False, False),
        ("multi_select.txt", "Which cars do you like?", 2, True, False),
        ("two_options.txt", "Which color?", 2, True, False),
        ("tabbed_two.txt", "Which color?", 2, False, True),
    ],
)
def test_the_type_row_is_found_on_pick_several_and_tabbed_screens(name, question_text, choices, multi, showing):
    assert prompts.other_row_showing(_captured(name), question_text, choices, multi) is showing
