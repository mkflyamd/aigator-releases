"""What an agent is asking the user (a permission or a question), as chat copy, and the keys that answer it.

The content comes from the agent's own PermissionRequest hook payload, not from the screen. A reply is
mapped to exact keystrokes here; nothing is ever typed for an option this module does not offer, so
"always allow" and "don't ask again" cannot be reached from chat."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import agent_wake

from remote.commands import _tidy, agent_prefix, elapsed_words, next_block, system_reply

COMMAND_MAX_CHARS = 2000
PATH_MAX_CHARS = 200
TOOL_MAX_CHARS = 80
QUESTION_MAX_CHARS = 600
LABEL_MAX_CHARS = 60
DESCRIPTION_MAX_CHARS = 80
CHOICES_MAX = 9
QUESTIONS_MAX = 4
ELLIPSIS = "…"

ENTER, DOWN, ESCAPE = "\r", "\x1b[B", "\x1b"
KEY_PAUSE_SECONDS = 0.2

PERMISSION, PERMISSION_APP, QUESTION, DRAFT, APP_ONLY = "permission", "permission_app", "question", "draft", "app"

# Tools whose dialog was seen live to make option 1 a plain Yes, so one Enter is exactly "allow once".
# A tool not listed here (ExitPlanMode's option 1 switches to auto-accept; WebSearch and MCP dialogs were not seen) is app-only.
ENTER_ALLOW_TOOLS = frozenset({"Bash", "Edit", "Write", "WebFetch"})

_PATH_KEYS = ("file_path", "path", "notebook_path")
_DRAFT_WORDS = {"send", "post", "reply", "draft", "forward", "compose", "publish"}
_NUMBER_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]?\s*$")
_SEVERAL_RE = re.compile(r"^\s*\d{1,2}(?:[\s,]+\d{1,2})*\s*[.)]?\s*$")
_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z])(?=[A-Z])")
_AND_RE = re.compile(r"\band\b|[&+]", re.IGNORECASE)
_PIECE_RE = re.compile(r"\s*(?:,|&|\+|\band\b)\s*", re.IGNORECASE)

ALLOW, DENY = "allow", "deny"
ALLOWED, DENIED = "Allowed once.", "Denied."
CANCELLED = "Cancelled. The session is still running."
ANSWER_SENT = "Sent your answer."
ANSWER_MAX_CHARS = 500
ALREADY_ANSWERED = "That was already answered in AI Gator."
CUT_WHY = (
    "Chat cannot show it exactly as it would run, so it cannot be allowed here. "
    "After denying, send what you want done instead."
)
OPEN_APP_DRAFT = "Open AI Gator to review it and send."
ESC_OPTION = "`@gator/esc` to cancel it. The session keeps running."
NO_TYPED_ANSWER = "that question's screen has no row to type your own words into."
TYPE_OPTION = "Or just reply with your own answer."


@dataclass(frozen=True)
class Choice:
    label: str
    description: str = ""


@dataclass(frozen=True)
class Part:
    """One question of a dialog."""

    question: str
    choices: tuple[Choice, ...] = ()
    multi: bool = False


@dataclass(frozen=True)
class Prompt:
    id: str
    kind: str
    tool: str = ""
    path: str = ""
    path_label: str = "Path"
    command: str = ""
    cut: bool = False
    at: float = 0.0
    question: str = ""
    choices: tuple[Choice, ...] = ()
    why_app: str = ""
    multi: bool = False
    parts: tuple[Part, ...] = ()  # set only when the dialog asks several questions
    note: str = ""  # a Bash call's description; never posted, it only marks on screen where the command ends

    @property
    def answerable(self) -> bool:
        return self.kind in (PERMISSION, QUESTION)

    @property
    def lead(self) -> str:
        if self.parts:
            return f"{len(self.parts)} questions"
        return {
            PERMISSION: "permission",
            PERMISSION_APP: "permission",
            QUESTION: "a question",
            DRAFT: "a draft to review",
            APP_ONLY: "a question",
        }[self.kind]


@dataclass(frozen=True)
class Answer:
    keys: tuple[str, ...]
    done: str
    ends_turn: bool = False


@dataclass(frozen=True)
class Refused:
    reason: str


def _plain(text: object, limit: int, redact: Callable[[str], str]) -> tuple[str, bool]:
    """One printable line, redacted, cut with an ellipsis. The flag says whether it differs from the original."""
    raw = str(text or "").strip()
    one = " ".join(redact(raw).split())
    one = "".join(ch for ch in one if ch.isprintable())
    if len(one) <= limit:
        return one, one != raw
    return one[:limit].rstrip() + ELLIPSIS, True


def _command(text: object, redact: Callable[[str], str]) -> tuple[str, bool]:
    """A shell command as chat shows it in a code block, lines and spacing kept. The flag says chat would not show
    exactly what runs (hidden secret, invisible character, too long, or something the message itself changes), so
    it cannot be allowed from there."""
    raw = str(text or "").replace("\r\n", "\n").strip()
    shown = "".join(ch for ch in redact(raw) if ch.isprintable() or ch in "\n\t")
    # Three backticks would close the code block; `_tidy` is what the posted message goes through.
    shown = _tidy(shown.replace("```", "` ` `"))
    if len(shown) <= COMMAND_MAX_CHARS:
        return shown, shown != raw
    return shown[:COMMAND_MAX_CHARS].rstrip() + ELLIPSIS, True


def _is_draft_tool(tool: str) -> bool:
    if not tool.startswith("mcp__"):
        return False
    action = tool.split("__", 2)[-1]
    return any(word.lower() in _DRAFT_WORDS for word in _SPLIT_RE.split(action))


def _shown_path(raw: str, cwd: str) -> str:
    path = raw.replace("\\", "/")
    root = cwd.replace("\\", "/").rstrip("/")
    if root and path.lower().startswith(root.lower() + "/"):
        return path[len(root) + 1 :]
    return path


def _part(entry: object, redact: Callable[[str], str]) -> Part:
    if not isinstance(entry, dict):
        return Part("")
    text, _ = _plain(entry.get("question"), QUESTION_MAX_CHARS, redact)
    options = entry.get("options")
    choices: list[Choice] = []
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict):
            continue
        label, _ = _plain(option.get("label"), LABEL_MAX_CHARS, redact)
        description, _ = _plain(option.get("description"), DESCRIPTION_MAX_CHARS, redact)
        if label:
            choices.append(Choice(label, description if description.lower() != label.lower() else ""))
    return Part(text, tuple(choices), entry.get("multiSelect") is True)


def _usable(part: Part) -> bool:
    return 0 < len(part.choices) <= CHOICES_MAX


def _has_preview(entry: dict) -> bool:
    return any(isinstance(option, dict) and option.get("preview") for option in entry.get("options") or [])


def _question(tool_input: dict, redact: Callable[[str], str]) -> tuple[Part, tuple[Part, ...], str]:
    """(first question, every question when there are several, why_app). `why_app` is set when chat cannot answer."""
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions or not isinstance(questions[0], dict):
        return Part(""), (), "it could not be read"
    parts = tuple(_part(entry, redact) for entry in questions[:QUESTIONS_MAX])
    if len(questions) == 1:
        return parts[0], (), "" if _usable(parts[0]) else "its options could not be read"
    why = ""
    if len(questions) > QUESTIONS_MAX:
        why = f"it has more than {QUESTIONS_MAX} questions"
    elif not all(part.question and _usable(part) for part in parts):
        why = "one of its questions could not be read"
    elif any(_has_preview(entry) for entry in questions):
        why = "its options have previews"
    return parts[0], () if why else parts, why


def parse(payload: dict, at: float, redact: Callable[[str], str] = str) -> Prompt | None:
    """None when the payload names no tool. `at` is the event time, so the same prompt shown twice has two ids."""
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return None
    raw_input = payload.get("tool_input")
    tool_input = raw_input if isinstance(raw_input, dict) else {}
    digest = json.dumps([at, tool, tool_input], sort_keys=True, default=str).encode("utf-8")
    pid = hashlib.sha256(digest).hexdigest()[:12]
    shown_tool, _ = _plain(tool, TOOL_MAX_CHARS, redact)
    if tool == "AskUserQuestion":
        first, parts, why = _question(tool_input, redact)
        return Prompt(
            pid,
            APP_ONLY if why else QUESTION,
            tool=shown_tool,
            at=at,
            question=first.question,
            choices=first.choices,
            why_app=why,
            multi=first.multi,
            parts=parts,
        )
    if _is_draft_tool(tool):
        return Prompt(pid, DRAFT, tool=shown_tool, at=at)
    cwd = str(payload.get("cwd") or "")
    command, command_cut, note = "", False, ""
    if tool == "Bash":
        raw = str(tool_input.get("command") or "")
        command, command_cut = _command(raw, redact)
        note, _ = _plain(tool_input.get("description"), LABEL_MAX_CHARS, redact)
    path, path_cut, label = "", False, "Path"
    for key in _PATH_KEYS:
        if tool_input.get(key):
            path, path_cut = _plain(_shown_path(str(tool_input[key]), cwd), PATH_MAX_CHARS, redact)
            break
    else:
        if tool == "WebFetch" and tool_input.get("url"):
            path, path_cut = _plain(tool_input["url"], PATH_MAX_CHARS, redact)
            label = "URL"
    shown = bool(command) if tool == "Bash" else bool(path)
    kind = PERMISSION if tool in ENTER_ALLOW_TOOLS and shown else PERMISSION_APP
    return Prompt(
        pid,
        kind,
        tool=shown_tool,
        at=at,
        path=path,
        path_label=label,
        command=command,
        cut=command_cut or path_cut,
        note=note,
    )


UNSEEN_WHY = "it could not be read from the terminal"


def unreadable(at: float, why: str = "it is too large to show here") -> Prompt:
    """A prompt that could not be read (too large, not the hook's JSON, or no file at all): there is still something to answer."""
    return Prompt(hashlib.sha256(f"unreadable:{at}".encode()).hexdigest()[:12], APP_ONLY, at=at, why_app=why)


def _digits(count: int) -> str:
    return f"1 to {count}" if count > 2 else "1 or 2"


def interrupt(prompt: Prompt) -> Answer:
    """Escape: cancels whatever the agent is asking and ends its turn. The session itself stays up."""
    return Answer((ESCAPE,), CANCELLED, ends_turn=True)


def resolve(prompt: Prompt, text: str, free_text: bool = False) -> Answer | Refused:
    """The keys that answer `prompt` with the user's reply, or why the reply is not an answer. With `free_text`,
    a reply to a question that is not one of its choices is typed as the question's own "other" answer: only for a
    quote-reply to the question, a tagged message, or one sent after the question appeared.
    Whatever is typed is plain text: control characters and escape sequences never reach the terminal."""
    reply = agent_wake.clean(text)
    if prompt.kind == PERMISSION:
        word = reply.lower().rstrip(".!")
        if word in (ALLOW, "1") and not prompt.cut:
            return Answer((ENTER,), ALLOWED)
        if word in (DENY, "2"):
            return Answer((ESCAPE,), DENIED, ends_turn=True)
        if not prompt.cut:
            return Refused("this session is waiting on a permission. Reply `1` to allow once or `2` to deny.")
        why = (
            "chat cannot show it exactly as it would run, so it cannot be allowed here"
            if word in (ALLOW, "1")
            else "this session is waiting on a permission"
        )
        return Refused(f"{why}. Reply `2` to deny, then send what you want done instead.")
    if prompt.kind == DRAFT:
        return Refused("this one has to be answered in AI Gator.")
    if prompt.kind != QUESTION:
        return Refused("chat cannot answer this one. `@gator/esc` cancels it.")
    if prompt.parts:
        return _each(prompt.parts, text, free_text)
    part = Part(prompt.question, prompt.choices, prompt.multi)
    out = _one(part, reply, free_text, ", or `@gator/esc` to cancel it.")
    if isinstance(out, Refused):
        return out
    keys, said = out
    if part.multi:
        keys = (*keys, ENTER)  # a pick-several question ends on a review screen
    return Answer(keys, f"Got it: {said}." if said else ANSWER_SENT)


def _picks(part: Part, reply: str) -> list[int] | None:
    """The choice numbers `reply` names, or None when it is words of the user's own."""
    labels = {choice.label.lower(): number for number, choice in enumerate(part.choices, 1)}
    if not part.multi:
        match = _NUMBER_RE.match(reply)
        if match:
            return [int(match.group(1))]
        return [labels[reply.lower()]] if reply.lower() in labels else None
    numbers = _AND_RE.sub(" ", reply)
    if _SEVERAL_RE.match(numbers):
        return sorted({int(n) for n in re.findall(r"\d+", numbers)})
    if reply.lower() in labels:
        return [labels[reply.lower()]]
    pieces = [piece.lower() for piece in _PIECE_RE.split(reply) if piece]
    if pieces and all(piece in labels for piece in pieces):
        return sorted({labels[piece] for piece in pieces})
    return None


def _one(part: Part, reply: str, free_text: bool, give_up: str) -> tuple[tuple[str, ...], str] | Refused:
    """The keys that answer one question, and the labels picked ("" when the reply is typed as words)."""
    count = len(part.choices)
    pick = f"pick {_digits(count)}" + (", like `1 3`" if part.multi else "")
    picks = _picks(part, reply)
    if picks is not None:
        if not all(1 <= number <= count for number in picks):
            return Refused(pick + give_up)
        said = ", ".join(part.choices[number - 1].label for number in picks)
        if part.multi:
            return _several_keys(count, picks), said
        return (*(DOWN,) * (picks[0] - 1), ENTER), said
    if free_text and reply:
        if len(reply) > ANSWER_MAX_CHARS:
            return Refused(
                f"that answer is {len(reply)} characters and the limit is {ANSWER_MAX_CHARS}. "
                "Shorten it and send it again."
            )
        # On a pick-several list Enter would untick the typed row, so Down moves on to Submit first.
        return (*(DOWN,) * count, reply, *((DOWN,) if part.multi else ()), ENTER), ""
    if reply:
        return Refused(f"{pick}. To answer in your own words, reply to this message.")
    return Refused(pick + give_up)


def _example(parts: tuple[Part, ...]) -> str:
    answers = []
    for index, part in enumerate(parts):
        if part.multi:
            answers.append("1 2" if len(part.choices) > 1 else "1")
        else:
            answers.append("2" if index == 0 and len(part.choices) > 1 else "1")
    return "; ".join(answers)


def _each(parts: tuple[Part, ...], text: str, free_text: bool) -> Answer | Refused:
    """One answer per question, split by `;` or a new line. Each is typed on its own tab, then the review is
    confirmed."""
    total = len(parts)
    pieces = [cleaned for piece in re.split(r"[;\r\n]", text) if (cleaned := agent_wake.clean(piece))]
    if len(pieces) == 1 and not any(part.multi for part in parts) and _SEVERAL_RE.match(pieces[0]):
        numbers = re.findall(r"\d+", pieces[0])
        if len(numbers) == total:
            pieces = numbers
    if len(pieces) != total:
        return Refused(f"there are {total} questions, so send {total} answers split by `;`, like `{_example(parts)}`.")
    keys: list[str] = []
    said: list[str] = []
    for number, (part, piece) in enumerate(zip(parts, pieces), 1):
        out = _one(part, piece, free_text, ".")
        if isinstance(out, Refused):
            return Refused(f"question {number}: {out.reason}")
        keys += out[0]
        said.append(out[1])
    return Answer((*keys, ENTER), f"Got it: {'; '.join(said)}." if all(said) else "Sent your answers.")


_FOOTER = "Esctocancel"
# WebFetch's dialog has no footer line: its last option carries the Esc hint.
_FETCH_FOOTER = "whattododifferently(esc)"
# A named session closes the dialog with a rule carrying its name. The input box starts with its own mark.
_FOOTER_TAIL = re.compile(r"(?:·Tabtoamend|·ctrl\+etoexplain)*(?:─{8,}(?:(?![❯>!#])[^─]{1,80}─{1,3})?)?")


_BOXES = re.compile(r"[\s─-╿]+")
_CELL = re.compile(r"[^\s─-╿]")
_ROW_END = re.compile(r"[\r\n]")
CHUNK_CHARS = 60
# Claude Code 2.1.283 rules off a dialog above its heading, so a heading is not mistaken for the words in output.
_COMMAND_HEADING = "─Bashcommand"
_FETCH_HEADING = re.compile(r"─Fetch│?url:")
_TIP = re.compile(r"(?:Tip:automodehandles.{0,80}?below)?")
NO_DESCRIPTION = "Run shell command"
NOTE_CHARS = 6


def _on_screen(text: str) -> str:
    return _BOXES.sub("", text)


def _identity(prompt: Prompt) -> str:
    """The part of a permission that must be on screen for it to be this one: the start of its command, its URL,
    or the name of its file (the dialog may show the path relative to somewhere else). Claude Code repaints only
    the cells that changed, so a longer text is often not in the tail in full and would refuse a real dialog."""
    url = prompt.path_label == "URL"
    shown = prompt.command or (prompt.path if url else prompt.path.replace("\\", "/").rsplit("/", 1)[-1])
    identity = _on_screen(shown.split("[REDACTED]")[0].rstrip(ELLIPSIS))
    return identity if url and not prompt.cut else identity[:CHUNK_CHARS]


def permission_dialog_showing(tail: str, prompt: Prompt | None = None) -> bool:
    """True when the newest thing on the terminal (ANSI already stripped) is a permission dialog with a plain
    "1. Yes" and nothing after its footer (for a URL, after its last option). Whitespace is dropped because the terminal paints spaces as cursor moves.
    With `prompt`, the tool call shown for that dialog must also be the one the prompt describes: two permissions
    asked back to back leave the first one's dialog on screen while the hook file already describes the second."""
    flat = re.sub(r"\s+", "", tail)
    start = flat.rfind("Doyouwantto")
    if start < 0:
        return False
    dialog = flat[start:]
    fetch = prompt is not None and prompt.path_label == "URL"
    footers = (_FOOTER, _FETCH_FOOTER) if fetch else (_FOOTER,)
    cut, footer = max((dialog.rfind(one), one) for one in footers)
    if cut < 0 or "1.Yes" not in dialog[:cut]:
        return False
    if _FOOTER_TAIL.fullmatch(dialog[cut + len(footer) :]) is None:
        return False
    if prompt is None:
        return True
    identity = _identity(prompt)
    call = max(flat.rfind("●", 0, start), 0)
    return bool(identity) and identity in _BOXES.sub("", flat[call:])


def whole_call_showing(tail: str, prompt: Prompt) -> bool:
    """True when the newest dialog shows exactly what Yes would run: from its heading, the command up to its
    description, or the URL's whole line. Finding the text anywhere would also match a longer command or an earlier
    line of output. A file is known by its name, which `permission_dialog_showing` checks."""
    flat = re.sub(r"\s+", "", tail)
    end = flat.rfind("Doyouwantto")
    if end < 0:
        return False
    dialog = flat[max(flat.rfind("Doyouwantto", 0, end), 0) : end]
    if prompt.path_label == "URL":
        # Two headings: one was printed above the dialog or is inside it, and which is real cannot be told.
        headings = list(_FETCH_HEADING.finditer(dialog))
        if len(headings) != 1:
            return False
        heading = headings[0]
        host = urlsplit(prompt.path).hostname or ""
        url = _on_screen(prompt.path)
        body = _on_screen(dialog[heading.end() :])
        return (
            body.startswith(f"{url}prompt:")
            and _ROW_END.search(_gap_before(tail, flat[:end], body[len(url) :])) is not None
            and _on_screen(dialog).endswith(f"Claudewantstofetchcontentfrom{host}")
        )
    if not prompt.command:
        return True
    if dialog.count(_COMMAND_HEADING) != 1:
        return False
    heading = dialog.index(_COMMAND_HEADING)
    body = _on_screen(dialog[heading + len(_COMMAND_HEADING) :])
    body = body[_TIP.match(body).end() :]
    command = _on_screen(prompt.command)
    note = _on_screen(prompt.note or NO_DESCRIPTION)
    if not body.startswith(command):
        return False
    # A repaint may skip cells of the description, so what follows the command only has to be found in order.
    after = body[len(command) :][: min(NOTE_CHARS, len(note))]
    rest = iter(note[: 2 * NOTE_CHARS])
    # More words on the command's own row, or a continuation row (marked `│`), would be more of the command.
    gap = _gap_before(tail, flat[:end], body[len(command) :])
    ends = _ROW_END.search(gap) is not None and "│" not in gap
    return ends and bool(note) and all(char in rest for char in after)


def _gap_before(tail: str, shown: str, following: str) -> str:
    """What the terminal painted between the call and `following`, the end of `shown`."""
    cells = [match.start() for match in _CELL.finditer(tail)]
    first = len(_on_screen(shown)) - len(following)
    return tail[cells[first - 1] + 1 : cells[first]]


def escape_footer_showing(tail: str) -> bool:
    """True when the newest thing on the terminal (ANSI already stripped) is a dialog whose footer offers Esc to
    cancel, so an Escape typed now cancels that dialog and not something painted after it."""
    flat = re.sub(r"\s+", "", tail)
    cut = flat.rfind(_FOOTER)
    return cut >= 0 and _FOOTER_TAIL.fullmatch(flat[cut + len(_FOOTER) :]) is not None


def no_typed_answer(prompt: Prompt) -> str:
    if prompt.parts:
        return (
            "these questions could not be found on the session's screen, so nothing was typed. "
            "Reply again to retry, or `@gator/esc` to cancel them."
        )
    return f"{NO_TYPED_ANSWER} Pick {_digits(len(prompt.choices))}, or `@gator/esc` to cancel it."


UNPROVEN = (
    "chat cannot check that the terminal shows exactly this, so it was not allowed. "
    "Reply `2` to deny, then send what you want done instead."
)


def types_text(keys: tuple[str, ...]) -> bool:
    """True when `keys` type words, not only move and press Enter or Escape."""
    return any(key not in (ENTER, DOWN, ESCAPE) for key in keys)


def other_row_showing(tail: str, question: str, choices: int, multi: bool = False) -> bool:
    """True when the newest thing on the terminal (ANSI already stripped) is this question's dialog with `choices`
    options followed by its "Type something." row and its "Chat about this" row, so `choices` Down presses land
    on the row that takes typed words. A question with previews has no such row. The tail is a repaint stream,
    not one screen, so only what follows the last paint of the question's own text is read; a tail that does not
    show that text fails closed."""
    flat = re.sub(r"\s+", "", tail)
    identity = re.sub(r"\s+", "", question.split("[REDACTED]")[0].rstrip(ELLIPSIS))[:CHUNK_CHARS]
    start = flat.rfind(identity) if identity else -1
    if start < 0:
        return False
    cut = flat.rfind(_FOOTER)
    if cut < start or _FOOTER_TAIL.fullmatch(flat[cut + len(_FOOTER) :]) is None:
        return False
    chat = flat.rfind(f"{choices + 2}.Chataboutthis", start, cut)
    row = f"{choices + 1}.[]Typesomething" if multi else f"{choices + 1}.Typesomething."
    return chat >= 0 and flat.rfind(row, start, chat) >= 0


def _several_keys(count: int, picks: list[int]) -> tuple[str, ...]:
    """Live-checked on a multi-select list: Enter ticks the row under the cursor, and Submit is two rows below the
    last choice."""
    keys: list[str] = []
    cursor = 1
    for number in picks:
        keys += [DOWN] * (number - cursor) + [ENTER]
        cursor = number
    return (*keys, *(DOWN,) * (count + 2 - cursor), ENTER)


def _facts(prompt: Prompt) -> list[str]:
    lines = [f"Tool: {prompt.tool}"]
    if prompt.command:
        lines += ["Command:", "```", prompt.command, "```"]
    if prompt.path:
        lines.append(f"{prompt.path_label}: {prompt.path}")
    return lines


def _listed(choices: tuple[Choice, ...]) -> list[str]:
    return [
        f"`{number}` {choice.label}" + (f": {choice.description}" if choice.description else "")
        for number, choice in enumerate(choices, 1)
    ]


def _blocks(prompt: Prompt) -> str:
    """Each of several questions with its own numbered choices."""
    blocks = []
    for number, part in enumerate(prompt.parts, 1):
        head = f"{number} of {len(prompt.parts)}. {part.question}" + (" Pick as many as you want." if part.multi else "")
        blocks.append("\n".join([head, *_listed(part.choices)]))
    return "\n\n".join(blocks)


def _options(prompt: Prompt, typing: bool = True) -> list[str]:
    if prompt.kind == PERMISSION:
        if prompt.cut:
            return ["`2` to deny.", CUT_WHY]
        return ["`1` to allow once.", "`2` to deny."]
    if prompt.parts:
        return [
            f"One answer per question, split by `;`, like `{_example(prompt.parts)}`.",
            "Your own words can replace any of the numbers.",
            ESC_OPTION,
        ]
    if prompt.kind == QUESTION:
        out = _listed(prompt.choices)
        if prompt.multi:
            several = "Reply with the numbers, like `1 3`, to pick several."
            return [*out, several, *([TYPE_OPTION] if typing else []), ESC_OPTION]
        return [*out, TYPE_OPTION] if typing else [*out, ESC_OPTION]
    if prompt.kind == PERMISSION_APP:
        return [ESC_OPTION, "Then send what you want done instead."]
    return [ESC_OPTION, "Then send your answer as a message."]


def numbered_options(prompt: Prompt) -> dict[int, str]:
    """What each reply number stands for, numbered as the message lists them: 1 allows and 2 denies a permission
    (one that cannot be allowed from chat keeps only its 2), and a question's numbers are its choices."""
    if prompt.kind == PERMISSION:
        return {2: DENY} if prompt.cut else {1: ALLOW, 2: DENY}
    if prompt.kind == QUESTION and not prompt.parts:
        return {number: choice.label for number, choice in enumerate(prompt.choices, 1)}
    return {}


def by_number(prompt: Prompt, text: str) -> str | None:
    """The reply that `resolve` reads for a message that is only one of the prompt's numbers, or None."""
    match = _NUMBER_RE.match(agent_wake.clean(text))
    if match is None or not prompt.answerable:
        return None
    number = int(match.group(1))
    options = numbered_options(prompt)
    if number not in options:
        return None
    return options[number] if prompt.kind == PERMISSION else str(number)


def describe(prompt: Prompt, closing: str = "Answer it in its terminal.") -> str:
    """The prompt as plain text for a refusal: what it asks, then its numbered options."""
    if prompt.parts:
        return _blocks(prompt)
    if prompt.kind in (PERMISSION, PERMISSION_APP):
        lines = _facts(prompt)
    else:
        lines = [prompt.question] if prompt.question else []
    options = numbered_options(prompt)
    lines += [f"{number}. {text}" for number, text in options.items()]
    if not options:
        lines.append(closing)
    return "\n".join(lines)


def number_refusal(session: str, project: str, prompt: Prompt, *, prefix: str = "") -> str:
    """Why a message that was not one of the prompt's numbers was not sent, with the prompt and its options."""
    tag = prefix or label(session, project)
    if prompt.parts:
        refused = "send one answer per question."
    elif prompt.kind == PERMISSION and prompt.cut:
        refused = "this one cannot be allowed from chat. Reply `2` to deny."
    elif prompt.answerable:
        refused = f"reply with a number from 1 to {len(numbered_options(prompt))}."
    else:
        refused = "that prompt cannot be answered from chat."
    return f"{tag} Not sent: {refused}\n{describe(prompt, closing='`@gator/esc` cancels it.')}"


def label(session: str, project: str) -> str:
    """The long form, with the session, because this message is the one the user replies to."""
    return agent_prefix(session, project, several=True)


def waiting_message(
    session: str,
    project: str,
    prompt: Prompt,
    *,
    refused: str = "",
    waited: float | None = None,
    prefix: str = "",
) -> str:
    """One message for one waiting session. `refused` turns it into the answer to a reply that was not sent.
    `waited` is set only for a message that went out after a wait. `prefix` replaces the label of a session
    that is not Remote's own (another agent, a terminal)."""
    tag = prefix or label(session, project)
    after = f", waiting {elapsed_words(waited)}" if waited is not None else ""
    head = f"Not sent: {refused}" if refused else f"Needs you: {prompt.lead}{after}."
    if prompt.kind == DRAFT:
        return _tidy(f"{tag} {head}\n\n{next_block([OPEN_APP_DRAFT, ESC_OPTION])}")
    if prompt.kind in (PERMISSION, PERMISSION_APP):
        body = _facts(prompt)
    elif prompt.parts:
        body = [_blocks(prompt)]
    else:
        body = [prompt.question] if prompt.question else []
    if prompt.kind == PERMISSION_APP:
        body.append("This one cannot be allowed from chat.")
    if prompt.kind == APP_ONLY and prompt.why_app:
        body.append(f"This one cannot be answered here: {prompt.why_app}.")
    typing = not refused.startswith(NO_TYPED_ANSWER)
    return _tidy(f"{tag} {head}\n" + "\n".join(body) + f"\n\n{next_block(_options(prompt, typing))}")


def more_waiting(rows: list[tuple[str, float]]) -> str:
    """The one line naming sessions that wait with no message of their own. rows are (session, seconds waiting)."""
    names = ", ".join(f"{name} ({elapsed_words(seconds)})" for name, seconds in rows)
    noun = "session needs" if len(rows) == 1 else "sessions need"
    return system_reply(f"{len(rows)} more {noun} you: {names}.", ["`@gator/list` to see them."])


def confirmation(session: str, project: str, done: str, *, prefix: str = "") -> str:
    return _tidy(f"{prefix or label(session, project)} {done}")


def answer_word(prompt: Prompt | None) -> str:
    """What `list` suggests typing after `{session}: `."""
    if prompt is not None and prompt.kind == PERMISSION and not prompt.cut:
        return ALLOW
    if prompt is None or prompt.kind != QUESTION:
        return "your answer"
    return "your answers" if prompt.parts else "a number"
