"""The @gator command grammar and reply formatting, independent of any channel.

Every message Gator posts follows the copy deck: the prefix and state on line 1, the body, a blank
line, then a `Next:` block of options. Every post opens with the crocodile marker `[🐊`; the loop guard keys on it."""

from __future__ import annotations

import math
import re
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from remote import settings

TRIGGER_RE = re.compile(r"^\s*@gator(?:/(?P<word>.*)|(?P<old>@.*)|\s+(?P<rest>.*))?$", re.IGNORECASE | re.DOTALL)
# Slack shows Gator's commands as code, and a pasted one keeps the backticks.
_CODE_COMMAND_RE = re.compile(r"^\s*`+(@gator/[^`\n]*)`+", re.IGNORECASE)
_ASKING_RE = re.compile(r"^what(?:'s|’s| is)\s+(?:the\s+)?", re.IGNORECASE)


@dataclass(frozen=True)
class Spec:
    word: str
    purpose: str
    aliases: tuple[str, ...] = ()
    takes_name: bool = False
    at_only_name: bool = False  # the name is taken only as `@gator/word name`, never as `@gator word name`
    purpose_open: str = ""  # what the line says while the chat is already open
    group: str = ""  # the heading it sits under in `help`; "" keeps it out of that list


EVERY_DAY = "Every day"
HELD = "Held messages"
LESS_OFTEN = "Less often"
HELP_GROUPS = (EVERY_DAY, HELD, LESS_OFTEN)


# The one table of commands. The parser, the reserved names and the lists in the `hi` and `help` replies all read it.
SPECS = (
    Spec(
        "hi",
        "open this chat, then skip @gator",
        aliases=("hello", "hey", "start"),
        purpose_open="keep this chat open, no @gator needed",
    ),
    Spec("list", "see what is running", group=EVERY_DAY),
    Spec("summon", "pick which agent you talk to", group=EVERY_DAY),
    Spec("summonall", "see every agent, asleep ones too", group=LESS_OFTEN),
    Spec("status", "see what each session is doing", takes_name=True, group=EVERY_DAY),
    Spec("stop", "stop one session", takes_name=True, group=EVERY_DAY),
    Spec("stopall", "stop everything and turn Remote control off", group=LESS_OFTEN),
    Spec("cancel", "drop a message that is waiting", takes_name=True, at_only_name=True, group=HELD),
    Spec("resume", "bring a session on your away list back", takes_name=True, at_only_name=True, group=LESS_OFTEN),
    Spec("send-anyway", "send a held message after the draft", takes_name=True, at_only_name=True, group=HELD),
    Spec("esc", "cancel a prompt a session is waiting on", aliases=("escape",), takes_name=True, group=HELD),
    Spec("say", "send text that looks like a command", group=LESS_OFTEN),
    Spec("help", "see this list"),
    Spec("bye", "close this chat", group=EVERY_DAY),
)
_BY_WORD = {w: spec for spec in SPECS for w in (spec.word, *spec.aliases)}
GREETING_WORDS = ("hi", *SPECS[0].aliases)
INTERRUPT_WORDS = ("esc", "escape")
RESERVED = tuple(_BY_WORD)
COMMAND_WORDS = tuple(w for w in _BY_WORD if w != "say")
WINDOW_SECONDS = 30 * 60.0
NAME_MAX_CHARS = 40
TEXT_MAX_BYTES = 4096
REPLY_MAX_CHARS = 3500
REPLY_CEILING_CHARS = 60000
REPLY_MAX_PARTS = 12
UNTAGGED_MAX_CHARS = 1500
TOO_LONG_BODY = f"Not sent: over {UNTAGGED_MAX_CHARS} characters."
TOO_LONG_OPTIONS = [f"Add `@gator` to send up to {TEXT_MAX_BYTES}.", "Or shorten it and send it again."]
ATTACHMENT_BODY = "Attachments are not sent from this chat."
ATTACHMENT_OPTION = "Describe what you need in text, and send that."
SETTINGS_SECTION = "Remote control"
CROC = "\U0001F40A"
AGENT_LABEL = "Claude"
UNNAMED_AGENT = "Agent"
SEP = " · "
MARKER = f"[{CROC}"
MARKER_SHORTCODE = "[:crocodile:"
LEGACY_PREFIX = "[Gator"
BULLET = "•"
DOT = "·"
CHOICES_SHOWN = 2
CHOICE_MAX_CHARS = 60
WORKING, WAITING, IDLE = "working", "waiting for you", "idle"
ACK_DELAY_SECONDS = 5.0
PROGRESS_SECONDS = 300.0
ELAPSED_MIN_SECONDS = 60.0
SLEEPING, FAILED = "sleeping", "failed"
BREVITY_HINT = "(This session was started from a chat app. Keep replies short, in plain text, with no tables.)"
_CHOICE_RE = re.compile(r"^\s*(?:\d{1,2}|[A-Za-z])[.)]\s+(.+?)\s*$")
LEGACY_OWN_RE = re.compile(r"^\[[^\]\r\n]{0,80}\] " + CROC)
UNKNOWN_MENTION_SHOWN = 3
PEERS_SHOWN = 5
SUMMON_ALL_SHOWN = 20
PICK_SECONDS = 120.0
PEER_QUIET_SECONDS = 600.0
TARGET_MAX_SECONDS = 12 * 3600.0
SNIPPET_CHARS = 40
WAITING_HEADLINE = "Waiting for your answer."
LEADING_MENTION_RE =re.compile(r"^@([\w.-]+):?(?:\s+(.*))?$", re.DOTALL)


@dataclass(frozen=True)
class Command:
    kind: str  # send | list | summon | summonall | shortcut | status | stop | stop_all | help | open | bye | answer | interrupt | cancel | send_anyway | resume | unknown | moved
    name: str | None = None
    text: str = ""
    reply_to: str | None = None  # answer: the id of the posted prompt message this reply is for
    tagged: bool = True  # False for an ordinary message routed by the open chat window
    sent_at: float = 0.0  # when the user wrote it, as the channel says; 0 when it does not


def _cap_bytes(text: str) -> str:
    return text.encode("utf-8")[:TEXT_MAX_BYTES].decode("utf-8", "ignore")


_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"))
_AT_MENTION = re.compile(r"<at\b[^>]*>(.*?)</at>", re.IGNORECASE | re.DOTALL)
NEUTRAL_SLASH = "​"


def normalise(text: str) -> str:
    """The message as a person meant it: compatibility forms folded (full-width letters, no-break spaces), zero-width
    characters gone, and a Teams mention's markup reduced to its name."""
    text = _AT_MENTION.sub(lambda m: "@" + m.group(1).strip().lstrip("@"), text or "")
    return unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)


def _fits(word: str, args: list[str], at: bool = False) -> bool:
    """A command word alone, or with one name when it takes one. `stop all` is not a command: `stopall` is.
    `at` is true for `@gator/word name`; a word with `at_only_name` takes its name only then."""
    spec = _BY_WORD.get(word)
    if spec is None or word == "say":
        return False
    if not args:
        return True
    return len(args) == 1 and spec.takes_name and args[0] != "all" and (at or not spec.at_only_name)


def _phrase(rest: str) -> str:
    """`status?`, `what is the status` and `what's the list?` read as the one word. Only a whole message that is a
    command word, or a command with one name, is rewritten; any other text is not a command."""
    plain = _ASKING_RE.sub("", rest.rstrip(".!?, ").strip())
    words = plain.lower().split()
    if words and _fits(words[0], words[1:]):
        return " ".join(words)
    return ""


def _command(phrase: str) -> Command:
    key, _, tail = phrase.partition(" ")
    if key in GREETING_WORDS:
        return Command("open")
    if key == "stopall":
        return Command("stop_all")
    if key in ("status", "stop"):
        return Command(key, name=tail or None)
    if key in INTERRUPT_WORDS:
        return Command("interrupt", name=tail or None)
    if key in ("cancel", "send-anyway"):
        return Command(key.replace("-", "_"), name=tail or None)
    if key == "resume":
        return Command("resume", name=tail or None)
    return Command(key)


NEUTRAL_STARTS = ("/", "!", "#")
_AT_WORD_RE = re.compile(r"([A-Za-z][\w-]*)(.*)$", re.DOTALL)
_TRAILING = " \t.!?,;:"


def neutralise_leading(text: str) -> str:
    """Text that starts with `/` (a command), `!` (bash mode) or `#` (memory) would act in the agent's own prompt, so
    it starts with an invisible character instead."""
    return NEUTRAL_SLASH + text if text.lstrip().startswith(NEUTRAL_STARTS) else text


def _tag_end(original: str) -> int:
    """Where `@gator` ends in the message as written, found through the same folding the match used."""
    for end in range(1, min(len(original), 80) + 1):
        if normalise(original[:end]).strip().lower() == "@gator":
            return end
    return -1


def _as_written(message: str) -> str:
    """The text after `@gator` exactly as the person typed it: matching folds compatibility forms, sending does not
    (a ™, … or a joined emoji reaches the agent as written)."""
    text = _AT_MENTION.sub(lambda m: "@" + m.group(1).strip().lstrip("@"), message or "")
    end = _tag_end(text)
    return text[end:].strip().lstrip("​‌‍⁠﻿").strip() if end > 0 else ""


def _shortcut(message: str) -> Command:
    """`@gator/name [text]`: a name that is not a command. The name is the first word, as typed; what follows it is
    the message for that agent."""
    parts = _as_written(message).lstrip("/").split(None, 1)
    if not parts:
        return Command("unknown")
    name = parts[0] if len(parts) > 1 else parts[0].rstrip(_TRAILING)
    text = neutralise_leading(_cap_bytes(parts[1].strip())) if len(parts) > 1 else ""
    return Command("shortcut", name=name, text=text) if name else Command("unknown")


def _at_command(tail: str, message: str) -> Command:
    """`@gator/word`: always Gator's, never text for the agent. `tail` is what follows the `/`. Only
    `@gator/say text` passes text on, as typed. A command word with extra words is unknown; any other word is the
    name of an agent."""
    if not tail.strip():
        return Command("help")
    match = _AT_WORD_RE.match(tail)
    if not match:
        return Command("unknown") if tail[0].isspace() or tail[0] in "@/" else _shortcut(message)
    word, args = match.group(1).lower(), match.group(2)
    if word not in _BY_WORD:
        return _shortcut(message)
    if word == "say":
        said = re.split(r"\s+", _cap_bytes(_as_written(message)), maxsplit=1)
        said = said[1].strip() if len(said) > 1 else ""
        return Command("send", text=neutralise_leading(said)) if said else Command("help")
    rest = args.strip(_TRAILING).lower().split() if "\n" not in args.strip() else None
    if rest is not None and _fits(word, rest, at=True):
        return _command(" ".join([word, *rest]))
    return Command("unknown")


def parse(message: str, quoted: bool = False) -> Command | None:
    """None for anything that is not an `@gator` message (an ordinary note). A command is `@gator/word` and the
    whole message, trailing punctuation ignored; `@gator/say text` sends the text as typed. `@gator word` is also
    a command when the whole message is one word (or a word and a name); `@gator list the files` is text for the
    agent, and so is `@gator /hi`. A quote-reply or forward is a command only as `@gator/word`; `@gator stop`
    quoted is text."""
    message = _CODE_COMMAND_RE.sub(r"\1", message)
    match = TRIGGER_RE.match(normalise(message))
    if not match:
        return None
    if match.group("old") is not None:
        return Command("moved")
    if match.group("word") is not None:
        return _at_command(match.group("word"), message)
    rest = _cap_bytes((match.group("rest") or "").strip())
    written = _cap_bytes(_as_written(message) or rest)
    if quoted:
        return Command("send", text=neutralise_leading(written)) if rest else None
    if not rest:
        return Command("help")
    if "\n" not in rest:
        phrase = _phrase(rest)
        if phrase:
            return _command(phrase)
        if rest.lower().rstrip(_TRAILING).split() == ["stop", "all"]:
            return Command("unknown")
    return Command("send", text=neutralise_leading(written))


def parse_open(text: str, quoted: bool = False) -> Command:
    """A message typed in the open chat with no `@gator`. Words are never commands, and neither is a leading
    `/word`: any text goes to the agent as written."""
    written = _AT_MENTION.sub(lambda m: "@" + m.group(1).strip().lstrip("@"), text or "").strip()
    return Command("send", text=neutralise_leading(written), tagged=False)


def next_block(options: list[str]) -> str:
    return "Next:\n" + "\n".join(f"{BULLET} {option}" for option in options)


def _tidy(text: str) -> str:
    """No trailing spaces and never more than one blank line in a row, so chat apps do not stretch the message."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def app_prefix() -> str:
    """The app voice: `[🐊 Gator]`."""
    return f"[{CROC} {settings.agent_name()}]"


def system_reply(body: str, options: list[str], *, after: str = "") -> str:
    """An app notice: the state and body, a blank line, the Next block, then an optional closing line."""
    tail = f"\n\n{after}" if after else ""
    choices = f"\n\n{next_block(options)}" if options else ""
    return _tidy(f"{app_prefix()} {body}{choices}{tail}")


def agent_prefix(session: str, project: str | None = None, several: bool = False, title: str | None = None) -> str:
    """`[🐊 Claude · {project}]`, or `[🐊 Claude · {session} · {project}]` while several sessions are live.
    With the session's `title` it names the session instead of the agent: `[🐊 {title} · {project}]`. The agent is
    named first, so a reply never reads as the app voice (`[🐊 Gator]`); a title that could pass for Gator or for
    this agent is marked `(agent)`."""
    project = peer_label(project or session)
    tag = f"{session}{SEP}{project}" if several else project
    label = (_agent_label(title) if title else "") or AGENT_LABEL
    return f"[{CROC} {label}{SEP}{tag}]"


def with_title(text: str | list[str], session: str, project: str | None, several: bool, title: str | None):
    """A message (or its parts) built with the fixed `agent_prefix`, with that leading prefix swapped for the
    titled one. Text that does not start with it, or no title, is returned as it was."""
    if not title:
        return text
    if not isinstance(text, str):
        return [with_title(part, session, project, several, title) for part in text]
    old = agent_prefix(session, project, several)
    new = agent_prefix(session, project, several, title)
    return new + text[len(old) :] if text.startswith(old) else text


def agent_reply(
    session: str, text: str, options: list[str], *, project: str | None = None, several: bool = False
) -> str:
    tail = f"\n\n{next_block(options)}" if options else ""
    return _tidy(f"{agent_prefix(session, project, several)} {text.strip()}{tail}")


def is_own_message(text: str) -> bool:
    """A message Gator wrote: it starts with the crocodile marker (as the emoji or Slack's shortcode), whatever
    the configured name. The older `[Gator` and `[label] 🐊` starts count too, so earlier posts stay ignored."""
    text = text.lstrip()
    return text.startswith((MARKER, MARKER_SHORTCODE, LEGACY_PREFIX)) or bool(LEGACY_OWN_RE.match(text))


def in_words(seconds: float) -> str:
    """A span in words for chat copy: "24 hours", "10 minutes", "30 seconds"."""
    total = max(1, math.ceil(seconds))
    if total % 3600 == 0:
        n, unit = total // 3600, "hour"
    elif total >= 60:
        n, unit = math.ceil(total / 60), "minute"
    else:
        n, unit = total, "second"
    return f"{n} {unit}{'' if n == 1 else 's'}"


def clock_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%H:%M")


def _word(word: str, ticks: bool) -> str:
    return f"`@gator/{word}`" if ticks else f"@gator/{word}"


def _command_item(spec: Spec, ticks: bool = True, chat_open: bool = False) -> str:
    return f"{_word(spec.word, ticks)} to {spec.purpose_open if chat_open and spec.purpose_open else spec.purpose}."


def _command_items(ticks: bool = True, chat_open: bool = False) -> list[str]:
    """One line per command in the table. `hi` says to open the chat only while it is closed."""
    return [_command_item(spec, ticks, chat_open) for spec in SPECS]


GREETING_LINES = (
    ("summon", "pick someone else"),
    ("status", "see what each session is doing"),
    ("stop", "stop one session"),
    ("bye", "close this chat"),
    ("help", "see every command"),
)


def greeting(ticks: bool = True, rows: Sequence[PeerRow] = (), more: int = 0) -> str:
    also = "\n".join(f"{BULLET} {_word(word, ticks)} to {purpose}." for word, purpose in GREETING_LINES)
    return _tidy(
        f"{app_prefix()} On watch. Type a request, no @gator needed.\n\n{pick_text(rows, more)}\n\n"
        f"Also:\n{also}\n\nIt closes after {in_words(WINDOW_SECONDS)} of quiet."
    )


def too_long() -> str:
    return system_reply(TOO_LONG_BODY, TOO_LONG_OPTIONS)


def attachment_not_sent() -> str:
    return system_reply(ATTACHMENT_BODY, [ATTACHMENT_OPTION])


def _help_groups(ticks: bool) -> str:
    blocks = []
    for group in HELP_GROUPS:
        lines = [f"{BULLET} {_command_item(spec, ticks)}" for spec in SPECS if spec.group == group]
        blocks.append("\n".join([f"{group}:", *lines]))
    return "\n\n".join(blocks)


def help_text(chat_open: bool = True, ticks: bool = True) -> str:
    groups = _help_groups(ticks)
    if chat_open:
        return _tidy(f"{app_prefix()} Here is what you can type.\n\n{groups}")
    request = "`@gator <request>`" if ticks else "@gator <request>"
    return _tidy(
        f"{app_prefix()} This chat is closed, so start each message with @gator.\n\n"
        f"{BULLET} {_command_item(SPECS[0], ticks)}\n"
        f"{BULLET} {request} runs it in your Claude session.\n\n{groups}"
    )


def already_open(rows: Sequence[PeerRow] = (), more: int = 0) -> str:
    return system_reply(
        f"This chat is already open.\n\n{pick_text(rows, more)}",
        ["Type a request to run it.", "`@gator/help` to see all options."],
    )


def back_with_gator() -> str:
    return f"Back with {settings.agent_name()}."


def _back(back: bool) -> str:
    return f" {back_with_gator()}" if back else ""


def chat_closed_quiet(back: bool = False) -> str:
    return system_reply(
        f"Chat closed after {in_words(WINDOW_SECONDS)} of quiet. Start messages with @gator until you reopen it."
        f"{_back(back)}",
        ["`@gator/hi` to open it again."],
    )


def chat_closed_hint(ticks: bool = True) -> str:
    request = "`@gator <request>`" if ticks else "@gator <request>"
    return system_reply(
        "This chat is closed, so I did not run that.",
        [f"{_word('hi', ticks)} to open it and pick an agent.", f"{request} to run it once in your Claude session."],
    )


def chat_closed_bye(back: bool = False) -> str:
    return system_reply(f"Chat closed. Gator out.{_back(back)}", ["`@gator/hi` to open it again."])


def _left_behind(asleep: Sequence[str], waiting: Sequence[str]) -> str:
    """What the stop ended that someone might still have been counting on."""
    parts = []
    if asleep:
        parts.append(f" Asleep, so their saved sessions are gone: {', '.join(asleep)}.")
    if waiting:
        parts.append(f" Still waiting for an answer, now unanswered: {', '.join(waiting)}.")
    return "".join(parts)


def timed_out(
    seconds: float, *, asleep: Sequence[str] = (), waiting: Sequence[str] = (), back: bool = False, away: bool = False
) -> str:
    ended = " Your away list ended with it." if away else ""
    return system_reply(
        f"Remote control turned itself off after {in_words(seconds)}.{ended}{_left_behind(asleep, waiting)}{_back(back)}",
        [f"Open AI Gator, then Settings, then {SETTINGS_SECTION}, and switch it on."],
    )


def turns_off_soon(seconds: float) -> str:
    return system_reply(
        f"Remote control turns off in {in_words(seconds)}.",
        [f"Need more time? Open AI Gator, then Settings, then {SETTINGS_SECTION}, and turn it back on."],
    )


def not_armed() -> str:
    return system_reply(
        "Not sent: Remote control is not turned on.",
        [f"Open AI Gator, then Settings, then {SETTINGS_SECTION}, and switch it on."],
    )


def timed_out_reply(seconds: float) -> str:
    return system_reply(
        f"Not sent: Remote control timed out after {in_words(seconds)}.",
        [f"Open AI Gator, then Settings, then {SETTINGS_SECTION}, and switch it on."],
    )


def slow_down(wait_seconds: float, dropped: int = 1) -> str:
    if dropped == 1:
        return system_reply(
            "Not sent: too many messages at once.", [f"Wait {in_words(wait_seconds)}, then send it again."]
        )
    return system_reply(
        f"Not sent: {dropped} messages, because too many came at once.",
        [f"Wait {in_words(wait_seconds)}, then send them again."],
    )


def part_not_sent(number: int, total: int) -> str:
    return system_reply(
        f"Part {number} of {total} did not send.", ["Ask for the reply again, or open the agent's tab in AI Gator."]
    )


def part_unsure(number: int, total: int) -> str:
    return system_reply(
        f"Part {number} of {total} may not have arrived: the chat did not answer.",
        ["Check the chat before asking for the reply again."],
    )


def stale_skipped(count: int, limit_seconds: float) -> str:
    one = count == 1
    what = "a message" if one else f"{count} messages"
    return system_reply(
        f"Not sent: {what} you sent while AI Gator was off, because {'it was' if one else 'they were'} "
        f"more than {in_words(limit_seconds)} old.",
        ["Send it again if you still need it." if one else "Send them again if you still need them."],
    )


def online() -> str:
    return system_reply("Online.", ["`@gator/hi` to open a chat."])


ASLEEP_TEXT = "This computer was asleep from {start} to {end}, so messages you sent then were not run. Send them again if you still need them."


def _clock_12h(when: datetime) -> str:
    return when.strftime("%I:%M %p").lstrip("0")


def asleep(start: float, end: float) -> str:
    began, ended = datetime.fromtimestamp(start), datetime.fromtimestamp(end)
    days = (ended.date() - began.date()).days
    day = "" if days <= 0 else " yesterday" if days == 1 else f" {began.strftime('%A')}"
    return system_reply(ASLEEP_TEXT.format(start=_clock_12h(began) + day, end=_clock_12h(ended)), [])


def restarted(running: int, asleep: int, lost: int = 0) -> str:
    text = f"Gator restarted: {running} running, {asleep} asleep."
    if lost:
        text += f" {lost} queued message{' was' if lost == 1 else 's were'} not sent."
    return system_reply(text, ["`@gator/list` to see them."])


def reconnected(channel: str, seconds: float, reason: str) -> str:
    return system_reply(
        f"Back online. Gator could not reach {channel.title()} for {in_words(seconds)}: {reason}",
        ["`@gator/list` to see what is running."],
    )


def error_reply(text: str) -> str:
    return system_reply(text, ["`@gator/help` to see what you can do."])


def listening_stopped() -> str:
    return system_reply(
        "Remote control is off, so this chat has stopped listening.",
        [f"Open AI Gator, then Settings, then {SETTINGS_SECTION}, and switch it on. Then `@gator hi` to open it again."],
    )


def stopped(count: int, *, asleep: Sequence[str] = (), waiting: Sequence[str] = (), back: bool = False) -> str:
    return system_reply(
        f"Stopped {count} session{'' if count == 1 else 's'}. Remote control is off."
        f"{_left_behind(asleep, waiting)}{_back(back)}",
        ["Open AI Gator and turn Remote control on again."],
    )


def stop_all_failed(still_running: str, stopped_names: str) -> str:
    done = f" Stopped: {stopped_names}." if stopped_names else ""
    return system_reply(
        f"Could not stop {still_running}; still running.{done} Remote control stays on.", ["`@gator/stopall` to try again."]
    )


def no_sessions(back: bool = False) -> str:
    return system_reply(f"No remote sessions are running.{_back(back)}", ["Send a request and it starts a new session."])


def session_not_found(name: str) -> str:
    """The user-typed name is echoed back, so it is flattened to one line and capped."""
    shown = " ".join(name.split())[:NAME_MAX_CHARS]
    return system_reply(f"No session named {shown}.", ["`@gator/list` to see what is running."])


def _same_name(name: str, project: str) -> bool:
    return re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-") == name


@dataclass(frozen=True)
class PeerRow:
    """An agent Remote did not start, as a list shows it. `age` is seconds since it last ran, when known."""

    name: str
    asleep: bool = False
    snippet: str = ""
    age: float | None = None


def _one_line(text: str, limit: int) -> str:
    one = " ".join(text.split())
    return one if len(one) <= limit else one[: limit - 1].rstrip() + "…"


def peer_row_text(row: PeerRow) -> str:
    """`Name · live`, `Name · asleep 2 h`, or for an agent known by its first prompt
    `remote-3 · "get me caught up" · 3 h ago`. No ids."""
    if row.asleep:
        state = f"{elapsed_words(row.age)} ago" if row.snippet and row.age is not None else (
            f"asleep {elapsed_words(row.age)}" if row.age is not None else "asleep"
        )
    else:
        state = "live"
    parts = [_one_line(row.name, NAME_MAX_CHARS)]
    if row.snippet:
        parts.append(f'"{_one_line(row.snippet, SNIPPET_CHARS)}"')
    parts.append(state)
    return f" {DOT} ".join(parts)


SUMMON_FOOTER = "Reply with a number, or a name without spaces."


def _or_list(numbers: Sequence[int]) -> str:
    shown = [str(n) for n in numbers]
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"


def _numbered(rows: Sequence[PeerRow], start: int = 2) -> list[str]:
    return [f"{i}. {peer_row_text(r)}" for i, r in enumerate(rows, start)]


def gator_row() -> str:
    return f"{settings.agent_name()} {DOT} live"


def summon_empty() -> str:
    return system_reply(
        f"No other agents are running. You are talking to {settings.agent_name()}. Send @gator/hi for commands.", []
    )


def pick_text(rows: Sequence[PeerRow], more: int = 0) -> str:
    """Gator is 1, then the agents Remote can reach. With nobody else running, one line says so instead."""
    if not rows:
        return f"No other agents are running. You are talking to {settings.agent_name()}."
    lines = [f"1. {gator_row()}", *_numbered(rows)]
    if more:
        lines.append(f"+ {more} more. @gator/summonall to see them.")
    return "Who do you want to talk to?\n" + "\n".join(lines) + f"\n\n{SUMMON_FOOTER}"


def summon_list(rows: Sequence[PeerRow], more: int = 0) -> str:
    return system_reply(pick_text(rows, more), [])


def summon_all(live: Sequence[PeerRow], asleep: Sequence[PeerRow], older: int = 0) -> str:
    """Every agent in two groups with one run of numbers, at most SUMMON_ALL_SHOWN of them."""
    lines = ["Live:", f"1. {gator_row()}", *_numbered(live)]
    if asleep:
        lines += ["Asleep:", *_numbered(asleep, 2 + len(live))]
    if older:
        lines.append(f"+ {older} older. Type a name to reach them.")
    return system_reply("Every agent I can reach.\n" + "\n".join(lines) + f"\n\n{SUMMON_FOOTER}", [])


def summon_duplicate(choices: Sequence[tuple[int, PeerRow]]) -> str:
    """Several agents answer to the typed name: their numbers, so one reply picks."""
    numbers = [n for n, _ in choices]
    lead = "Two agents are called that." if len(choices) == 2 else "Several agents are called that."
    rows = "\n".join(f"{n}. {peer_row_text(r)}" for n, r in choices)
    return system_reply(f"{lead} Reply with {_or_list(numbers)}.\n{rows}", [])


def summon_no_match(word: str, listed: bool = True) -> str:
    shown = _one_line(word, NAME_MAX_CHARS)
    if listed:
        return system_reply(f"No agent matches '{shown}'. Reply with a number from the list.", [])
    return system_reply(
        f"No agent matches '{shown}'.", ["`@gator/summon` to pick from a list.", "`@gator/help` to see what you can type."]
    )


def summon_asleep(name: str) -> str:
    return system_reply(f"{peer_label(name)} is asleep. Your next message will wake it.", [])


def summon_now_talking(name: str) -> str:
    return system_reply(
        f"Now talking to {peer_label(name)}. Everything you type goes to it. @gator/summon to switch.", []
    )


def summon_back() -> str:
    return system_reply(back_with_gator(), [])


def pick_closed() -> str:
    return system_reply(
        "Your earlier message was not sent: a prompt came up first.", ["Answer it, then send the message again."]
    )


def summon_back_unsent() -> str:
    return system_reply(f"{back_with_gator()} Your message was not sent.", [])


def summon_still_with(name: str) -> str:
    return f"Still with {peer_label(name)}. @gator/summon to switch."


def summon_target_stopped(name: str, unsent: bool = False) -> str:
    lost = " Your message was not sent." if unsent else ""
    return system_reply(f"{peer_label(name)} stopped. {back_with_gator()}{lost}", [])


def summon_missing(name: str) -> str:
    return system_reply(
        f"{peer_label(name)} is not showing up just now. Your message was not sent.", ["Try again in a moment."]
    )


def summon_unreachable(name: str) -> str:
    return system_reply(f"Could not look up {peer_label(name)} just now. Your message was not sent.", ["Try again in a moment."])


def peer_gone() -> str:
    return system_reply(
        "That agent is not running any more. Your message was not sent.", ["`@gator/summon` to pick another agent."]
    )


def gator_name() -> str:
    return settings.agent_name()


def summon_reset(reason: str) -> str:
    """The sticky agent is let go for a reason that is not the agent's own: Remote control off, or the time limit."""
    return system_reply(f"{reason} {back_with_gator()}", [])


def session_list(
    rows: list[tuple[str, str, str, float, str]],
    peers: Sequence[PeerRow] | None = None,
    more: int = 0,
    reach: str = "",
) -> str:
    """rows are (name, project, state, seconds in that state, what to type to answer it). Grouped as the
    History pane groups them, the longest wait first; the project is left out when it is the name. peers
    are other agents in the project, already capped; `more` is how many were left out and `reach` is a
    name, spaces removed, that can be typed as `@gator/name` to message one of them."""
    peers = peers or []
    if not rows and not peers:
        return no_sessions()
    lines, number = [], 0
    if rows:
        lines.append(f"{len(rows)} session{'' if len(rows) == 1 else 's'} running:")
    else:
        lines.append("No remote sessions are running.")
    waiting = sorted((r for r in rows if r[2] == WAITING), key=lambda r: -r[3])
    groups = (
        ("Needs you:", waiting),
        ("Working:", [r for r in rows if r[2] == WORKING]),
        ("Idle:", [r for r in rows if r[2] == IDLE]),
        ("Not running:", [r for r in rows if r[2] in (SLEEPING, FAILED)]),
    )
    for title, group in groups:
        if group:
            lines.append(title)
        for name, project, state, seconds, _ in group:
            number += 1
            where = "" if _same_name(name, project) else f" {DOT} {project}"
            if state in (SLEEPING, FAILED):
                lines.append(f"{number}. {name}{where} {DOT} {state}")
                continue
            lead = "waiting " if state == WAITING else ""
            lines.append(f"{number}. {name}{where} {DOT} {lead}{elapsed_words(seconds)}")
    if peers:
        lines.append("\nOther agents in this project:")
        lines.extend(f"- {peer_row_text(row)}" for row in peers)
        if more:
            lines.append(f"- {more} more. @gator/summonall to see them.")
    options = []
    if waiting:
        name, answer = waiting[0][0], waiting[0][4]
        what = "to allow once." if answer == "allow" else "to answer the longest-waiting one."
        options.append(f"`{name}: {answer}` {what}")
    elif not rows:
        options.append("Send a request and it starts a new session.")
    else:
        asleep = next((r[0] for r in rows if r[2] == SLEEPING), None)
        if asleep:
            options.append(f"`{asleep}: your message` to wake it.")
    if peers:
        options.append("`@gator/summon` to pick an agent to talk to.")
        if reach:
            options.append(f"`@gator/{reach} your message` to message one.")
    return system_reply("\n".join(lines), options)


def peer_label(name: str) -> str:
    """A session name from outside this chat: one line, no brackets, capped. It is shown inside the
    `[name · project]` prefix, so it must not be able to end that prefix early or fake another one."""
    one_line = " ".join(name.replace("[", "(").replace("]", ")").split())
    return one_line.replace(" - ", " / ").replace(SEP, " / ")[:NAME_MAX_CHARS]


def peer_sent(name: str, woke: bool) -> str:
    body = f"Woke {peer_label(name)} and sent your message." if woke else f"Sent to {peer_label(name)}."
    return system_reply(body, ["Its reply comes back here when it finishes."])


def _folded(text: str) -> str:
    """For comparing names: compatibility forms folded, invisible format characters (zero-width spaces and
    joiners) dropped, case ignored."""
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf").casefold()


def _agent_label(name: str) -> str:
    """A name from outside this chat as it is shown in a prefix: one line, no brackets, capped. A name that
    carries Gator's own name or Remote's agent label, alone or followed by more words, is told apart so it cannot
    pass for Remote's agent."""
    label = peer_label(name)
    folded = _folded(label)
    if not folded.strip():
        return ""
    for own in (_folded(settings.agent_name()), _folded(AGENT_LABEL)):
        if folded.startswith(own) and not folded[len(own) :][:1].isalnum():
            return f"{label} (agent)"
    return label


def peer_prefix(name: str, project: str) -> str:
    """`[🐊 {peer} · {project}]`: an agent that is not Remote's own, labelled with its name and project.
    It starts with the crocodile marker, so the loop guard ignores it."""
    return f"[{CROC} {_agent_label(name) or UNNAMED_AGENT}{SEP}{peer_label(project)}]"


def peer_exited(name: str, project: str) -> str:
    return _tidy(
        f"{peer_prefix(name, project)} It closed before it answered.\n\n"
        + next_block(["`@gator/list` to see which agents are running."])
    )


def peer_result(name: str, project: str, text: str, waiting: bool = False, ref: str | None = None) -> list[str]:
    """Another agent's answer to a message sent from chat, under its own name. `text` has already been
    through the same redaction as Remote's own replies. `ref` is what the person types after `@gator/` to reach it:
    the name without spaces when None, and "" when no name can be typed, so the hint is to quote-reply."""
    return agent_result(
        AGENT_LABEL,
        name,
        WAITING_HEADLINE if waiting else "",
        text,
        waiting,
        prefix=peer_prefix(name, project),
        reply_to=f"@gator/{''.join(name.split()) if ref is None else ref} " if ref != "" else None,
    )


NOTIFY_MAX_CHARS = 1500
NOTIFY_NOT_ON = "Remote control is not on."
NOTIFY_EMPTY = "The message is empty."
NOTIFY_NOT_TEXT = "'message' is required text."
NOTIFY_TOO_LONG = f"Too long: at most {NOTIFY_MAX_CHARS} characters."
NOTIFY_UNSURE = "It may already be in your chat. Do not send it again."
NOTIFY_FAILED = "AI Gator could not post the message."


def notify_wait(wait_seconds: float) -> str:
    return f"Wait {in_words(wait_seconds)} before sending another."


def notify_outcome(outcome: str, chat: str = "") -> str:
    """Why one chat did not take an agent's update, in words. `chat` is named when several chats are listed."""
    words = {
        "autosend_off": "Posting to your own chat is switched off.",
        "refused": "It was not posted: the chat is not your own self-chat, or that could not be checked.",
        "uncertain": NOTIFY_UNSURE,
    }[outcome]
    return f"{chat.title()}: {words}" if chat else words


def notify_post(name: str, project: str, body: str, handle: str = "") -> str:
    """An agent's own update, under its name and project. It is untrusted text: the crocodile marker inside it
    becomes a parenthesis, so the prefix is the only attribution, and it starts with the marker, so the loop
    guard ignores it. `handle` is what to type after `@gator/` to answer; "" when none can be typed."""
    safe = body.strip().replace(MARKER, f"({CROC}").replace(MARKER_SHORTCODE, "(:crocodile:")
    hint = f"\n\n`@gator/{handle} your message` to reply." if handle else ""
    return _tidy(f"{peer_prefix(name, project)} {safe}{hint}")


def which_prompt() -> str:
    """More than one session waits on a prompt and the reply names none of them."""
    return system_reply("Several sessions are waiting on you. Which one?", ["Reply to the message of the one you mean."])


def peer_refused(name: str, reason: str, permanent: bool = False) -> str:
    """Nothing was typed. A refusal that time can mend says to send again; one it cannot only points at `list`."""
    options = ["`@gator/list` to see the agents you can message."]
    if not permanent:
        options.insert(0, "Send it again in a moment.")
    return system_reply(f"Did not send to {peer_label(name)}. {reason}", options)


def mode_unknown(name: str, bare: bool) -> str:
    """Asks before typing into a session whose permission mode is not known. `bare` when a plain digit will
    be read, which needs the chat open."""
    tag = "" if bare else f"@{gator_name()} "
    return system_reply(
        f"Send to {peer_label(name)}? It might edit files or run commands without asking you. "
        "I can't see its permission setting.\n\n"
        "1. Send\n2. Don't send\n\n"
        f"Reply `{tag}1` or `{tag}2`.",
        [],
    )


def mode_not_sent(name: str) -> str:
    return system_reply(f"Did not send to {peer_label(name)}.", [])


PEER_HOLD_SECONDS = 30 * 60


def peer_queued(name: str) -> str:
    return system_reply(
        f"Queued for {peer_label(name)}, which is busy. I will send it when its turn ends, for up to {PEER_HOLD_SECONDS // 60} minutes.",
        [],
    )


def peer_already_queued(name: str) -> str:
    return system_reply(
        f"Did not send to {peer_label(name)}. A message to them is already waiting for its turn to end.",
        ["Wait for it to go, or @gator/cancel to drop it."],
    )


def peer_hold_expired(name: str) -> str:
    return system_reply(
        f"Did not send to {peer_label(name)}. It was still busy after {PEER_HOLD_SECONDS // 60} minutes.",
        ["Send your message again to retry."],
    )


def peer_switched_off(name: str) -> str:
    return system_reply(
        f"Did not send to {peer_label(name)}. Remote was switched off before its turn ended.",
        ["Send your message again once Remote is on."],
    )


def peer_delivery_uncertain(name: str) -> str:
    return system_reply(
        f"Could not confirm the message reached {peer_label(name)}.",
        ["Check that agent before sending it again.", "`@gator/list` to see the agents you can message."],
    )


def peer_limit(name: str, limit: int, wait_seconds: float) -> str:
    return system_reply(
        f"That is {limit} messages to {peer_label(name)} in the last hour, the most allowed. Not sent.",
        [f"Wait {in_words(wait_seconds)}, then send it again.", f"Raise the limit in Settings, under {SETTINGS_SECTION}."],
    )


def peer_ambiguous(name: str, choices: list[tuple[str, str]]) -> str:
    """Several agents share a name. choices are (short id, state); the id is what to type instead."""
    lines = [f"- `{short}` {DOT} {state}" for short, state in choices]
    return system_reply(
        f"More than one agent is called {peer_label(name)}:\n" + "\n".join(lines),
        [f"`{choices[0][0]} your message` to pick one by its id."],
    )


AWAY_ENDED_SHOWN = 3
ADD_AT_DESK = "Add it at your desk."


def away_ended(items: list[tuple[str, str]]) -> str:
    """Chosen sessions that ended: (name, what to type after `@gator/resume`). Three lines at most."""
    lines = [
        f"{peer_label(name)} ended. Say `@gator/resume {handle}` to bring it back."
        for name, handle in items[:AWAY_ENDED_SHOWN]
    ]
    if len(items) > AWAY_ENDED_SHOWN:
        lines.append(f"+ {len(items) - AWAY_ENDED_SHOWN} more ended.")
    return system_reply("\n".join(lines), [])


def resume_started(name: str) -> str:
    return system_reply(f"Resuming {peer_label(name)}.", [])


def resume_done(name: str) -> str:
    return system_reply(f"{peer_label(name)} is back. Send your message again.", [])


def resume_failed(name: str, handle: str) -> str:
    return system_reply(f"{peer_label(name)} couldn’t be resumed. Say `@gator/resume {handle}` to try again.", [])


def resume_needs_person(name: str) -> str:
    return system_reply(
        f"{peer_label(name)} needs you at your desk before it can resume. Open AI Gator to trust its folder.", []
    )


def resume_not_chosen(name: str) -> str:
    return system_reply(f"{peer_label(name)} isn’t on your away list, so it was not resumed. {ADD_AT_DESK}", [])


def resume_unknown(word: str) -> str:
    return system_reply(f"I don’t know {_one_line(word, NAME_MAX_CHARS)}. Say `@gator/summon` to see who you can reach.", [])


def resume_running(name: str) -> str:
    return system_reply(f"{peer_label(name)} is already running.", [])


def resume_which(handles: list[str]) -> str:
    if not handles:
        return system_reply(f"No sessions are on your away list. {ADD_AT_DESK}", [])
    return system_reply("Resume which session?", [f"`@gator/resume {h}`" for h in handles[:CHOICES_SHOWN]])


def peer_ended(name: str, handle: str) -> str:
    return system_reply(f"{peer_label(name)} has ended, so nothing was sent. Say `@gator/resume {handle}` to resume it.", [])


def peer_not_chosen(name: str) -> str:
    return system_reply(f"{peer_label(name)} isn’t on your away list, so nothing was sent. {ADD_AT_DESK}", [])


def pick_not_chosen(name: str) -> str:
    return system_reply(f"{peer_label(name)} isn’t on your away list, so I can’t pick it. {ADD_AT_DESK}", [])


def peer_wake_failed(name: str, handle: str) -> str:
    return system_reply(f"{peer_label(name)} couldn’t wake, so nothing was sent. Say `@gator/resume {handle}` to try again.", [])


def peer_waking(name: str) -> str:
    return system_reply(f"{peer_label(name)} was asleep. Waking it now; your message goes through when it’s ready.", [])


def peer_starting(name: str) -> str:
    return system_reply(f"{peer_label(name)} is still starting, so nothing was sent. Try again in a minute.", [])


def which_session(names: list[str]) -> str:
    """Several sessions are running and none, or more than one, is waiting: ask which one."""
    options = [f"`{name}: your message`" for name in names[:CHOICES_SHOWN]] + ["`@gator/list` to see them all."]
    return system_reply("Which session?", options)


def nothing_to_cancel() -> str:
    return system_reply("Nothing is waiting on a prompt, so there is nothing to cancel.", ["`@gator/status` to see what each session is doing."])


def which_to_cancel(names: list[str]) -> str:
    options = [f"`@gator/esc {name}`" for name in names[:CHOICES_SHOWN]]
    return system_reply("Several sessions are waiting on a prompt. Which one should be cancelled?", options)


def which_to_stop(names: list[str], *, digits: bool = True) -> str:
    """Several sessions are running and `stop` named none: a numbered choice. It never stops them all."""
    return system_reply(
        "Which session should stop?\n" + _typed_choices("stop", names, digits),
        ["@gator/stopall to stop everything and turn Remote control off."],
    )


def _digits_or(count: int) -> str:
    return " or ".join(str(i) for i in range(1, count + 1))


def _typed_choices(word: str, names: list[str], digits: bool) -> str:
    """The typed forms, numbered and with a closing `Reply 1 or 2.` only while a bare digit is safe to offer."""
    names = names[:CHOICES_SHOWN]
    if not digits:
        return "\n".join(f"@gator/{word} {name}" for name in names)
    rows = "\n".join(f"{i}. @gator/{word} {name}" for i, name in enumerate(names, 1))
    return f"{rows}\nReply {_digits_or(len(names))}."


def two_questions() -> str:
    return system_reply(
        "Two questions are open. Use `@gator/send-anyway` or `@gator/cancel`, or quote-reply the one you mean.", []
    )


QUEUE_MAX = 5
QUEUE_NOTICE_SECONDS = 300.0
HOLD_REMIND_SECONDS = 600.0
QUEUE_TTL_SECONDS = 3600.0


def which_waiting(
    word: str, names: list[str], *, digits: bool = True, previews: list[str] | None = None, bare: bool = True
) -> str:
    """Several sessions have messages waiting and `@gator/cancel` or `@gator/send-anyway` named none, or a shared name:
    a numbered choice. `previews` tells apart sessions that share a name, which a typed name cannot; their numbers
    then need the `@gator` tag unless `bare`, which needs the chat open."""
    verb = "be dropped" if word == "cancel" else "go in after the draft"
    if not previews:
        choices = _typed_choices(word, names, digits)
    elif digits:
        rows = [f"{i}. {peer_label(name)}: “{text}”" for i, (name, text) in enumerate(zip(names, previews), 1)]
        tag = "" if bare else f"@{gator_name()} "
        replies = " or ".join(f"`{tag}{i}`" for i in range(1, len(rows) + 1))
        choices = "\n".join(rows) + f"\nReply {replies}."
    else:
        choices = f"Some share a name. Answer the open prompt first, then send `@gator/{word}` again."
    return system_reply(f"Several sessions have messages waiting. Which one should {verb}?\n" + choices, [])


def queue_expired(session: str, count: int, *, project: str | None = None, several: bool = False) -> str:
    noun = "message was" if count == 1 else "messages were"
    return agent_reply(
        session,
        f"Dropped. {count} {noun} not sent: it waited an hour and the session was never free.",
        ["Send it again if you still want it."],
        project=project,
        several=several,
    )


def queued(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        "Queued. You're typing in this session, so it goes in when you pause.",
        ["@gator/cancel to drop it."],
        project=project,
        several=several,
    )


def still_queued(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        "Still queued, 5 min. You are still typing in this session.",
        ["@gator/cancel to drop it."],
        project=project,
        several=several,
    )


def queue_full(session: str, count: int, *, project: str | None = None, several: bool = False) -> str:
    noun = "message is" if count == 1 else "messages are"
    return agent_reply(
        session,
        f"Not queued. {count} {noun} already waiting for you to pause.",
        ["@gator/cancel to drop them, or send it from AI Gator."],
        project=project,
        several=several,
    )


def held(session: str, *, project: str | None = None, several: bool = False, digits: bool = True) -> str:
    body = "Not sent yet. A half-written message is waiting in that session, and sending now would join the two.\n"
    if digits:
        body += "1. Send it after the draft: @gator/send-anyway\n2. Drop it: @gator/cancel\nReply 1 or 2."
    else:
        body += "Send it after the draft: @gator/send-anyway\nDrop it: @gator/cancel"
    return agent_reply(session, body, [], project=project, several=several)


def held_joined(
    session: str, count: int, *, project: str | None = None, several: bool = False, digits: bool = True
) -> str:
    tail = (
        "Reply 1 to send them after the draft, 2 to drop them."
        if digits
        else "@gator/send-anyway to send them after the draft, @gator/cancel to drop them."
    )
    return agent_reply(
        session, f"Held with the others, {count} waiting.\n{tail}", [], project=project, several=several
    )


def hold_reminder(
    session: str, text: str, *, project: str | None = None, several: bool = False, digits: bool = True
) -> str:
    short = " ".join(text.split())
    short = short if len(short) <= 40 else short[:39].rstrip() + "…"
    tail = "Reply 1 to send, 2 to drop." if digits else "@gator/send-anyway to send, @gator/cancel to drop."
    return agent_reply(session, f"Still holding '{short}'. {tail}", [], project=project, several=several)


def sent_after_wait(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(session, "Sent.", [], project=project, several=several)


def sent_after_draft(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(session, "Sent after the draft.", [], project=project, several=several)


def typed_not_sent(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        "Typed, but not sent. You started typing as it went in, so it is waiting in that session's input.",
        [],
        project=project,
        several=several,
    )


def dropped(count: int, *, held: bool = False) -> str:
    if held:
        return system_reply("Dropped. Nothing was sent.", [])
    if count == 1:
        return system_reply("Dropped. That message was not sent.", [])
    return system_reply(f"Dropped. {count} messages were not sent.", [])


def nothing_waiting() -> str:
    return system_reply("Nothing is waiting to be sent.", [])


def not_a_command(ticks: bool = True, chat_open: bool = False) -> str:
    return system_reply("Not a Gator command. Here is what you can type.", _command_items(ticks, chat_open))


def moved_command(ticks: bool = True) -> str:
    """`@gator@word` was the earlier form. It is never sent on to an agent: a habit-typed `@gator@stop` must not become text."""
    hi = "@gator/hi"
    return system_reply("Commands now start with @gator/, not @gator@.", [f"`{hi}` to see them." if ticks else f"{hi} to see them."])


def unknown_mention(name: str, known: list[str]) -> str:
    """A leading @name that is not a session. Sent nowhere; the options are the sessions that exist."""
    shown = " ".join(name.split())[:NAME_MAX_CHARS]
    body = f"I don't know {shown}. Start with `@gator` to send it to the agent."
    if not known:
        return _tidy(f"{app_prefix()} {body}")
    return system_reply(body, [f"`{n}: your message`" for n in known[:UNKNOWN_MENTION_SHOWN]])


def mention_needs_text(name: str) -> str:
    return system_reply(f"What should {name} do?", [f"`{name}: your message`"])


def session_status(
    session: str,
    state: str,
    since: float,
    last_activity: float,
    *,
    project: str | None = None,
    several: bool = False,
    now: float | None = None,
    last_step: str = "",
) -> str:
    last = f"Last activity {clock_time(last_activity)}."
    if state == SLEEPING:
        text, options = f"Asleep to free memory.\n{last}", ["Reply here to wake it.", f"`@gator/stop {session}` to stop it."]
    elif state == FAILED:
        text, options = f"Could not be woken.\n{last}", [f"`@gator/stop {session}`, then send a message to start a new one."]
    elif state == WORKING:
        text = f"Working for {elapsed_words((time.time() if now is None else now) - since)}."
        text += f" Last step: {last_step}." if last_step else ""
        options = [_stop_option(session, several)]
    else:
        lead = {WAITING: "Waiting for you", IDLE: "Idle"}[state]
        text, options = f"{lead} since {clock_time(since)}.", []
        if clock_time(last_activity) != clock_time(since):
            text += f"\n{last}"
    return agent_reply(session, text, options, project=project, several=several)


def _stop_option(session: str, several: bool) -> str:
    return f"`@gator/stop{f' {session}' if several else ''}` to stop it."


def busy_queued(
    session: str, elapsed: float, last_step: str, *, project: str | None = None, several: bool = False
) -> str:
    """The reply to a message that arrives while the session is still working: what it is doing, and that the
    message is queued behind it."""
    body = f"Working for {elapsed_words(elapsed)}."
    body += f" Last step: {last_step}." if last_step else ""
    body += "\nYour message is queued, so no need to resend."
    return agent_reply(session, body, [_stop_option(session, several)], project=project, several=several)


def working_ack(session: str, text: str, *, project: str | None = None, several: bool = False) -> str:
    options = [f"`@gator/status {session}` to see what it is doing.", f"`@gator/stop {session}` to stop it."]
    return agent_reply(session, text, options, project=project, several=several)


def working(session: str, branch: str | None, several: bool, *, project: str | None = None) -> str:
    """The one message sent when a turn has not finished after ACK_DELAY_SECONDS."""
    body = "Working on it." + (f"\nBranch: {branch}" if branch else "")
    return agent_reply(session, body, [_stop_option(session, several)], project=project, several=several)


def elapsed_words(seconds: float) -> str:
    """Like 2 min, 12 min or 1 h 5 min: no seconds once past a minute."""
    hours, minutes = divmod(max(1, int(seconds // 60)), 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def progress(
    session: str, elapsed: float, last_step: str = "", *, project: str | None = None, several: bool = False
) -> str:
    body = f"Still working, {elapsed_words(elapsed)}."
    body += f" Last step: {last_step}." if last_step else ""
    return agent_reply(session, body, [], project=project, several=several)


def done_headline(elapsed: float | None) -> str:
    if elapsed is None or elapsed <= ELAPSED_MIN_SECONDS:
        return "Done."
    return f"Done in {elapsed_words(elapsed)}."


def asks_a_question(text: str) -> bool:
    """True when the agent's last line is a question, or the line above a closing list of options is."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    run = 0
    for line in reversed(lines):
        if not _CHOICE_RE.match(line):
            break
        run += 1
    if run >= CHOICES_SHOWN:
        lines = lines[:-run]
    return bool(lines) and lines[-1].rstrip().rstrip("`*_\"')").endswith("?")


def agent_stopped(session: str, *, project: str | None = None, several: bool = False) -> str:
    options = ["Send a message to start it again.", "`@gator/list` to see what is running."]
    return agent_reply(session, "Stopped.", options, project=project, several=several)


def waking(session: str, *, project: str | None = None, several: bool = False) -> str:
    """Posted the moment a message reaches a sleeping session, before the wake finishes."""
    return agent_reply(
        session,
        "Waking this session. Your message goes in when it is up, so no need to resend.",
        [f"`@gator/status {session}` to check on it."],
        project=project,
        several=several,
    )


def wake_failed(
    session: str, reason: str = "The session could not be woken.", *, permanent: bool = False,
    project: str | None = None, several: bool = False,
) -> str:
    """Nothing was sent. A transient failure can be retried by sending again; a permanent one cannot."""
    option = (
        f"`@gator/stop {session}`, then send a message to start a new session."
        if permanent
        else f"Send your message again to retry, or `@gator/stop {session}`."
    )
    return agent_reply(session, f"Nothing was sent.\n{reason}", [option], project=project, several=several)


LANE_ELSEWHERE_REASON = "This session is open in another terminal on this computer."


def lane_opened_elsewhere(session: str, *, project: str | None = None, several: bool = False) -> str:
    """The lane's saved session is open in another terminal that cannot take the message from here."""
    return agent_reply(
        session,
        f"{LANE_ELSEWHERE_REASON} Your message was not sent, and the session was not woken.",
        [f"Message it in that terminal, or `@gator/stop {session}` to forget this lane."],
        project=project,
        several=several,
    )


def still_waking(session: str, *, project: str | None = None, several: bool = False) -> str:
    """A message that arrives while the wake is under way: it is queued behind the first one."""
    return agent_reply(
        session,
        "Still waking up. Your message is queued, so no need to resend.",
        [f"`@gator/status {session}` to check on it."],
        project=project,
        several=several,
    )


WAKE_QUEUE_MAX = 10


def wake_queue_full(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        f"Not sent: {WAKE_QUEUE_MAX} messages are already waiting for it to wake. Send this one again once it is up.",
        [f"`@gator/status {session}` to check on it."],
        project=project,
        several=several,
    )


def messages_not_sent(count: int) -> str:
    """Remote control turned off while messages were waiting to be typed."""
    noun = "message" if count == 1 else "messages"
    return system_reply(
        f"{count} queued {noun} not sent, because Remote control turned off.",
        [f"Send {'it' if count == 1 else 'them'} again once it is back on."],
    )


def queued_not_sent(session: str, count: int, *, project: str | None = None, several: bool = False) -> str:
    """The wake failed after messages were promised a place behind the first one."""
    noun = "message" if count == 1 else "messages"
    return agent_reply(
        session,
        f"{count} queued {noun} not sent.",
        [f"Send {'it' if count == 1 else 'them'} again to retry, or `@gator/stop {session}`."],
        project=project,
        several=several,
    )


def wake_too_soon(session: str, wait_seconds: float, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        "Could not be woken a moment ago. Nothing was sent.",
        [f"Try again in {int(wait_seconds) + 1} seconds."],
        project=project,
        several=several,
    )


def already_has_session(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session,
        "Already has a session in this project.",
        [f"`{session}: your message` to use it.", f"`@gator/stop {session}` to end it first."],
        project=project,
        several=several,
    )


def send_failed(
    session: str, reason: str, *, permanent: bool = False, project: str | None = None, several: bool = False
) -> str:
    option = (
        f"`@gator/stop {session}`, then send a message to start a new session."
        if permanent
        else f"Send your message again to retry, or `@gator/stop {session}`."
    )
    return agent_reply(session, f"Nothing was sent.\n{reason}", [option], project=project, several=several)


def duplicate_lane(session: str, *, project: str | None = None, several: bool = False) -> str:
    """A second running terminal for a project that already has a remote session."""
    return agent_reply(
        session,
        "A second remote terminal for this project is running. It was left alone, and chat cannot manage it.",
        ["Close it in AI Gator."],
        project=project,
        several=several,
    )


LANE_REPLACED_REASON = "A newer remote terminal for this project replaced this lane."


def lane_replaced(session: str, *, project: str | None = None, several: bool = False) -> str:
    """After a restart a newer terminal was found for a project whose lane still has a saved session."""
    return agent_reply(
        session,
        f"{LANE_REPLACED_REASON} Its saved session was kept, and the newer terminal was left running.",
        [f"`@gator/stop {session}` to clear the saved session.", "Close the newer terminal in AI Gator if it is not wanted."],
        project=project,
        several=several,
    )


def no_default_project() -> str:
    return system_reply(
        "No default project is set, so there is nowhere to start a session.",
        [f"Pick a default project in AI Gator {SETTINGS_SECTION} settings."],
    )


def command_failed() -> str:
    return system_reply("That command failed and was not retried.", ["`@gator/help` to see what you can do."])


def lane_lost(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session, "The saved session is gone.", ["Send a message to start a new session."], project=project, several=several
    )


def agent_exited(session: str, *, project: str | None = None, several: bool = False) -> str:
    return agent_reply(
        session, "The agent process exited.", ["Send a message to start a new session."], project=project, several=several
    )


def _choices(question: str) -> list[str]:
    """Exactly two short numbered or lettered options at the end of an agent's question. Anything that
    would read as a Gator command when typed back (stop, list, ...) is not offered."""
    run: list[str] = []
    for line in reversed([line for line in question.strip().splitlines() if line.strip()]):
        match = _CHOICE_RE.match(line)
        if not match:
            break
        run.append(match.group(1).replace("`", "").strip(" *_"))
    run.reverse()
    if len(run) != CHOICES_SHOWN or not all(0 < len(c) <= CHOICE_MAX_CHARS for c in run):
        return []
    if any((parse(f"@gator {c}") or Command("send")).kind != "send" for c in run):
        return []
    return run


def _split(body: str) -> list[str]:
    """The body in pieces of at most REPLY_MAX_CHARS, each cut at a paragraph boundary when one is in reach, else
    at a line, else at whitespace, never inside a word. A code fence left open by a cut is closed and opened again."""
    pieces: list[str] = []
    rest = body
    while len(rest) > REPLY_MAX_CHARS:
        window = rest[:REPLY_MAX_CHARS]
        cuts = [window.rfind(boundary) for boundary in ("\n\n", "\n", " ")]
        cut = next((c for c in cuts if c > REPLY_MAX_CHARS // 2), max(cuts))
        cut = cut if cut > 0 else REPLY_MAX_CHARS
        piece, rest = rest[:cut].rstrip(), rest[cut:].lstrip()
        if piece.count("```") % 2:
            piece += "\n```"
            rest = "```\n" + rest
        pieces.append(piece)
    pieces.append(rest)
    return pieces


def agent_result(
    agent: str,
    session: str,
    headline: str,
    text: str,
    waiting: bool = False,
    several: bool = False,
    *,
    project: str | None = None,
    prefix: str | None = None,
    reply_to: str | None = None,
) -> list[str]:
    """A turn's outcome as the messages to post, in order. An empty headline is a quick answer: the prefix and the
    agent's words, nothing else. Otherwise the headline, then the agent's words on the next line. A reply over
    REPLY_MAX_CHARS is never cut: it goes out in parts, each with the prefix and `(n/N)` ending its first line.
    Only a reply past REPLY_MAX_PARTS parts stops, and says so in its last part. A question ends with its choices as
    options; an empty reply ends with what the user can do."""
    prefix = prefix or agent_prefix(session, project, several)
    body = _tidy(text)
    answer = f"`{reply_to}your answer` to answer it." if reply_to else "Type your answer."
    keep_going = f"`{reply_to}your message` to keep going." if reply_to else "Reply here to keep going in this session."
    if not body:
        options = [f"Open the {agent} tab in AI Gator to see it.", answer if waiting else keep_going]
        return [_tidy(f"{prefix} {headline or 'Done.'} No text came back.\n\n{next_block(options)}")]
    ceiling = len(body) > REPLY_CEILING_CHARS
    if ceiling:
        body = body[:REPLY_CEILING_CHARS].rsplit(" ", 1)[0]
    pieces = _split(body)
    if len(pieces) > REPLY_MAX_PARTS:
        ceiling, pieces = True, pieces[:REPLY_MAX_PARTS]
    if ceiling:
        pieces[-1] += (
            f"\n\nThis reply is longer than {REPLY_MAX_PARTS} messages, so the rest was not sent."
            f" Open the {agent} tab in AI Gator for all of it."
        )
    tag = reply_to if reply_to is not None else (f"{session}: " if several else "")
    options = [f"`{tag}{c}`" for c in _choices(body)] if waiting and headline else []
    tail = f"\n\n{next_block(options)}" if options else ""
    count = len(pieces)
    parts = []
    for number, piece in enumerate(pieces, 1):
        more = f" ({number}/{count})" if count > 1 else ""
        if headline:
            head = f"{prefix} {headline}{more}\n{piece}"
        elif count > 1:
            head = f"{prefix}{more}\n{piece}"
        else:
            head = f"{prefix} {piece}"
        parts.append(_tidy(head + (tail if number == count else "")))
    return parts
