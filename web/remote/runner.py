"""Turns channel messages into service calls and service events into channel replies.

Loop guards: Gator's own posts are ignored by the crocodile marker and by recorded post ids.
Each batch advances the stored last-processed id before anything runs, so a crash or restart
never runs a message twice."""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, NoReturn

from remote import away, commands, needs_you, prompts
from remote.bystanders import TerminalWatch
from remote.channel import AutosendOff, Channel, ChannelRefused, InboundMessage, PostUncertain
from remote import master as master_window
from remote.guard import Guard, limit
from remote.peers import QUEUE_STATES, Delivery, Peer, PeerDirectory, PeerRefused, addressable, resolve as resolve_peer, spaceless_matches
from remote.master import Master
from remote.service import (
    ADOPTED,
    LIVE,
    SLEEPING,
    STARTED,
    Aborted,
    Asleep,
    DraftHeld,
    Elsewhere,
    Event,
    InUse,
    NotSubmitted,
    PromptGone,
    PromptRefused,
    Refusal,
    RemoteError,
    RemoteService,
    Session,
)
from remote.session_host import Project, current_branch
from remote.state import UNROUTED_PREFIX, State
from remote.titles import SessionTitles
from remote.window import ChatWindow
from teams_remote_control import _COMMAND_RE as LEGACY_CODE_RE

_log = logging.getLogger(__name__)

STALE_SECONDS = 15 * 60.0
AGENT_LABEL = commands.AGENT_LABEL
WAITING_HEADLINE = commands.WAITING_HEADLINE
PROMPT_ROUTE_SECONDS = 12 * 3600.0
RETRY_POST_SECONDS = 60.0
PROMPT_HOLD_SECONDS = 2 * 3600.0
PART_PAUSE_SECONDS = 1.0
# Delivery types one line, so messages sent together are told apart by words, not line breaks.
BURST_SEPARATOR = " [next message] "
DEFER_POLL_SECONDS = 2.0
ACTIVITY_SHOWN = 3
PREVIEW_CHARS = 40
ASKED_SECONDS = 2 * 60.0
# Why an open terminal cannot be messaged at all, as opposed to not right now: the lane then starts afresh.
NOT_MESSAGEABLE = frozenset(("opted_out", "unsafe_mode", "unknown_mode", "switched_off", "admin_denied"))
# Refusals that a moment can mend; every other code stays until someone changes the other agent's setup.
TRANSIENT_REFUSALS = frozenset(("not_ready", "busy", "failed"))
QUEUE_RETRY_SECONDS = 5.0
_TAGS = ("gator", AGENT_LABEL.lower())
_RESERVED_NAMES = frozenset((*commands.RESERVED, "all", *_TAGS))


@dataclass
class _PeerWait:
    """A message to an agent that was busy when it was sent. `attempting` keeps one delivery in flight;
    `typing` marks the moment from which it can no longer be cancelled; `dropped` marks one that Remote switched
    off under, so it is reported instead of sent. `sent_at` is when the person wrote it."""

    session_id: str
    peer: Peer
    text: str
    project: Project | None
    started: float
    next_try: float
    attempting: bool = False
    allow_unknown: bool = False
    dropped: bool = False
    typing: bool = False
    sent_at: float = 0.0


class _Queue(dict):
    """The messages queued for other agents, with how many are still untyped kept on disk: a backend that is
    killed runs no shutdown, and the next one still has to say they were not sent."""

    def __init__(self, record: Callable[[int], None]):
        super().__init__()
        self._record = record

    def save(self) -> None:
        try:
            self._record(sum(not queued.typing for queued in self.values()))
        except OSError:  # the queue still has to change, and the chat still has to hear about it
            _log.warning("could not save the count of queued messages", exc_info=True)

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self.save()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self.save()

    def pop(self, key, *default):
        value = super().pop(key, *default)
        self.save()
        return value

    def clear(self) -> None:
        super().clear()
        self.save()


@dataclass
class _Turn:
    """One request being worked on. `acked` means the user has been told it is taking a while."""

    started: float
    last_note: float
    acked: bool = False


@dataclass
class _Waiting:
    """A session whose queued messages wait for the user: they are typing there (queued) or left a half-written
    draft (held). Only flags, never the draft's text. `forced` is how many held messages `@gator/send-anyway` released."""

    since: float
    held: bool = False
    told: bool = False
    reminded: bool = False
    fresh: bool = False
    forced: int = 0


@dataclass
class _Target:
    """The agent plain text goes to until the next summon. `last_reply` is when it last answered, or when it was
    picked; `missing_since` is when it was first not found in the listing."""

    session_id: str
    name: str
    since: float
    last_reply: float
    missing_since: float | None = None


@dataclass
class _Menu:
    """A numbered list that was just shown. Number 1 is Gator (None); `text` waits for a pick among duplicates,
    and `sent_at` is when it was written, so it cannot answer a prompt that appeared after it."""

    at: float
    choices: dict[int, Peer | None]
    text: str = ""
    sent_at: float = 0.0


PEER_MESSAGES_KEEP = 200
PEER_MESSAGES_KEY = "peer_messages"
TARGET_MISSING_SECONDS = 30.0
AWAY_CHECK_SECONDS = 15.0
OPENS_WINDOW = ("summon", "summonall", "shortcut")


class _Queued(str):
    """A queued message with the time it joined the queue, so the hour it may wait is counted per message."""

    at: float

    def __new__(cls, text: str, at: float):
        item = super().__new__(cls, text)
        item.at = at
        return item


SIGN_IN_ERRORS = (
    "not authenticated",
    "re-authenticate",
    "not_authed",
    "invalid_auth",
    "invalid_token",
    "token_revoked",
    "token_expired",
    "token expired",
    "account_inactive",
    "authentication failed",
)


def _signed_out(exc: Exception) -> bool:
    """True when signing in again is what fixes it. A refused token refresh arrives as a bare HTTP 400."""
    code = getattr(exc, "code", None)
    if code == 401 or (code == 400 and "login.microsoftonline.com" in str(getattr(exc, "url", ""))):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in SIGN_IN_ERRORS)


def _preview(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 3].rstrip() + "..."


def _state_word(session: Session) -> str:
    if session.state in (commands.SLEEPING, commands.FAILED):
        return session.state
    if session.waiting:
        return commands.WAITING
    return commands.WORKING if session.awaiting_since is not None else commands.IDLE


def _left_behind(stopped: list[Session]) -> tuple[list[str], list[str]]:
    asleep = [s.short for s in stopped if s.state == commands.SLEEPING]
    waiting = [s.short for s in stopped if s.waiting and s.prompt is not None]
    return asleep, waiting



def _sent_after_prompt(session: Session, sent_at: float) -> bool:
    """False when either time is unknown: words that only may have followed the prompt are not typed."""
    return 0 < session.prompt_seen_at <= sent_at


class NotifyOutcome(str, Enum):
    """How one chat took an agent's update."""

    POSTED = "posted"
    AUTOSEND_OFF = "autosend_off"
    REFUSED = "refused"
    UNCERTAIN = "uncertain"
    NOT_LIVE = "not_live"

class RemoteRunner:
    def __init__(
        self,
        channel: Channel,
        service: RemoteService,
        guard: Guard,
        state: State,
        clock: Callable[[], float] = time.time,
        stale_seconds: float | Callable[[], float] = STALE_SECONDS,
        master: Master | None = None,
        first_prompt_hint: str = "",
        branch_of: Callable[[str], str | None] = current_branch,
        peers: PeerDirectory | None = None,
        terminals: TerminalWatch | None = None,
        titles: SessionTitles | None = None,
    ):
        self._channel = channel
        self._service = service
        self._guard = guard
        self._state = state
        self._clock = clock
        self._stale = stale_seconds
        self._master = master or Master(state, clock)
        self._hint = first_prompt_hint
        self._branch_of = branch_of
        self._peers = peers
        self._terminals = terminals
        self._titles = titles
        self._app: dict[str, Session] = {}
        self._answered: dict[str, float] = {}
        self._turns: dict[str, _Turn] = {}
        self._holds: dict[str, tuple[str, float]] = {}
        self._queued = _Queue(lambda n: state.set_channel_value(channel.name, "queued_unsent", n or None))
        self._stopping = False
        self._enabled = False
        self._switched_off = False
        self._stop_failure_logged: float | None = None
        self._autosend_noticed = False
        self._window = ChatWindow(channel.name, state, clock)
        self._already_open = False
        self._attachment_noticed = False
        self._hint_armed = False
        self._summarized: set[tuple[str, str]] = set()
        self._unsent: dict[tuple[str, str], float] = {}
        self._unrecorded: set[tuple[str, str]] = set()
        self._wakes: set[asyncio.Task] = set()
        self._outbox: dict[str, list[str]] = {}
        self._drains: dict[str, asyncio.Task] = {}
        self._seen_epoch = guard.epoch
        self._abandoned = 0
        self._typing: set[str] = set()
        self._typing_lock = threading.Lock()
        self._waiting: dict[str, _Waiting] = {}
        self._activity: collections.deque[tuple[float, str]] = collections.deque(maxlen=ACTIVITY_SHOWN)
        self._asked: tuple[str, object, float] | None = None
        self._target: _Target | None = None
        self._menu: _Menu | None = None
        self._opens_window = False
        self._sent_at = 0.0
        self._peer_messages = self._load_peer_messages()
        self._parts_lock = asyncio.Lock()
        self._restart_said = False
        self._slept: tuple[float, float] | None = None
        self._away_checked = 0.0
        self._not_armed_noticed: object = None
        service.subscribe(self._on_event)

    def _load_peer_messages(self) -> collections.OrderedDict[str, str]:
        try:
            stored = self._state.channel_value(self._channel.name, PEER_MESSAGES_KEY) or []
            return collections.OrderedDict((str(m), str(p)) for m, p in stored)
        except (TypeError, ValueError):
            _log.warning("Remote control ignored an unreadable record of the agents' messages")
            return collections.OrderedDict()

    def sync_enabled(self, enabled: bool) -> None:
        """The channel joins the shared window while its switch is on. `stopall` is stored, so it
        holds across a backend restart until the switch is turned off and on again."""
        channel = self._channel.name
        if enabled and not self._enabled:
            self._autosend_noticed = False
        elif not enabled:
            if self._state.disarmed(channel):
                self._state.set_disarmed(channel, False)
            self._window.close()
            self._drop_target()
            self._forget_connected()
            self._switched_off = True
        self._enabled = enabled
        self._sync_guard()
        if not enabled:
            self._abandoned = 0

    def _sync_guard(self) -> None:
        if self._enabled and self._master.active() and not self._state.disarmed(self._channel.name):
            self._guard.arm()
        else:
            self._guard.disarm()
            self._service.abort_wakes()
        if self._guard.epoch != self._seen_epoch:
            self._seen_epoch = self._guard.epoch
            self._abandon_unsent()

    def _proceed(self):
        """True while Remote control stays on, and has not been turned off and on again, since this was made."""
        epoch = self._guard.epoch
        return lambda: self._guard.armed and self._guard.epoch == epoch

    def _take_unsent(self, *, wake_texts: bool) -> int:
        """Empties every queue of messages that were not typed yet and returns how many there were. A session that
        is being stopped is not counted: the stop says what happened to it."""
        sessions = {s.id: s for s in self._service.list()}
        count = 0
        for session_id, box in self._outbox.items():
            session = sessions.get(session_id)
            if session is not None and not session.stopping:
                count += len(box) - (1 if session_id in self._typing else 0)
            box.clear()
        for session in sessions.values():
            if session.waking and not session.stopping:
                count += len(session.queued) + (1 if wake_texts and not session.wake_delivering else 0)
            session.queued.clear()
        return count

    def _abandon_unsent(self) -> None:
        """Remote control was turned off: nothing that is waiting to be typed is typed later. The count is said by
        the next tick. A message already being typed finishes, so it is not counted."""
        self._abandon(self._take_unsent(wake_texts=False))
        for task in self._drains.values():
            task.cancel()
        self._drains.clear()
        self._outbox.clear()
        self._waiting.clear()
        for queued in self._queued.values():
            queued.dropped = True
        self._asked = None
        self._drop_target()

    def _abandon(self, count: int) -> None:
        """Counts messages for the "not sent" line. Nothing is said while the switch is off, so nothing is kept."""
        if self._enabled:
            self._abandoned += count

    async def _say_abandoned(self) -> None:
        count, self._abandoned = self._abandoned, 0
        if count and self._enabled:
            await self._post(commands.messages_not_sent(count))

    @property
    def live(self) -> bool:
        """Armed now: the switch is on, the window is open, and `stopall` has not been sent."""
        return self._enabled and self._guard.armed and self._master.active()

    @property
    def window_open(self) -> bool:
        return self._master.active()

    @property
    def chat_open(self) -> bool:
        return self._window.is_open()

    async def announce_switched_off(self) -> None:
        await self._post(commands.listening_stopped())

    @property
    def channel_name(self) -> str:
        return self._channel.name

    async def reach(self, pty_id: str, session_id: str) -> tuple[str, str]:
        """How an answer to an update from the agent in this terminal gets back to it: (the handle to type after
        `@gator/`, the session id a quote-reply goes to). A lane this chat started, or a sender with no session id,
        has neither: `name: text` reaches the lane, and a quote-reply to the update is ignored. The handle follows
        the rule of the agent list: the agent is the default project's, its name is addressable, not reserved
        and unique."""
        if not session_id or not pty_id or pty_id in self._own_ptys():
            return "", ""
        if self._peers is None:
            return "", session_id
        try:
            peer = await self._peers.by_pty(pty_id)
            project = self._service.default_project()
        except Exception as exc:
            _log.warning("Remote control could not look up the agent that sent an update: %s", exc)
            return "", session_id
        if peer is None or project is None or peer.session_id != session_id or peer.entry.get("project_id") != project.id:
            return "", session_id
        handle = peer.spaceless
        reserved = self._reserved()
        listed = await self._peer_list()
        taken = [p.spaceless.casefold() for p in listed]
        if not addressable(peer, reserved) or handle.casefold() in reserved or taken.count(handle.casefold()) != 1:
            return "", session_id
        return handle, session_id

    async def notify_post(self, text: str, peer_session_id: str = "") -> NotifyOutcome:
        """One update an agent chose to send, as the chat's own message. It goes straight to the adapter, which
        still checks the recipient, the marker and the auto-send gate, and says how it ended: `_post` would
        swallow a refusal. It touches no session, prompt or menu; a posted update keeps an open window open. A post whose id is known is remembered
        for the loop guard, and with `peer_session_id` a quote-reply to it goes back to that agent."""
        if not self.live:
            return NotifyOutcome.NOT_LIVE
        try:
            message_id = await asyncio.to_thread(self._channel.post, text)
        except AutosendOff:
            return NotifyOutcome.AUTOSEND_OFF
        except PostUncertain:
            return NotifyOutcome.UNCERTAIN
        except ChannelRefused as exc:
            _log.warning("Remote control did not post an agent's update: %s", exc)
            return NotifyOutcome.REFUSED
        except Exception as exc:
            _log.warning("Remote control got no clear answer posting an agent's update: %s", exc)
            return NotifyOutcome.UNCERTAIN
        self._remember_peer_message(message_id or "", peer_session_id)
        self._keep_open()
        return NotifyOutcome.POSTED

    async def report_queued_after_switch_off(self) -> None:
        if self._switched_off:
            self._switched_off = False
            await self._notify_queued_peers_dropped()

    def _forget_connected(self) -> None:
        for key in ("connected", "polled_at"):
            if self._state.channel_value(self._channel.name, key) is not None:
                self._state.set_channel_value(self._channel.name, key, None)

    async def restore(self) -> None:
        self._forget_connected()  # an earlier process's poll says nothing about this one
        await self._service.restore()
        states = [s.state for s in self._service.list()]
        lost = self._state.channel_value(self._channel.name, "lost_at_shutdown") or 0
        killed_with = self._state.channel_value(self._channel.name, "queued_unsent") or 0
        if killed_with:
            lost += killed_with
            self._state.set_channel_value(self._channel.name, "lost_at_shutdown", lost)
            self._state.set_channel_value(self._channel.name, "queued_unsent", None)
        if self.live and (LIVE in states or SLEEPING in states or lost):
            if lost:
                self._state.set_channel_value(self._channel.name, "lost_at_shutdown", None)
            self._restart_said = True
            await self._post(commands.restarted(states.count(LIVE), states.count(SLEEPING), lost))

    def connection_failed(self, exc: Exception) -> None:
        """Remembers why the chat cannot be reached, for the Remote control pill and for the line said once it is back."""
        reason = " ".join(str(exc).split())[:120] or type(exc).__name__
        record = self._state.channel_value(self._channel.name, "connection") or {"since": self._clock()}
        self._state.set_channel_value(
            self._channel.name, "connection", {**record, "reason": reason, "signed_out": _signed_out(exc)}
        )

    async def connection_recovered(self) -> None:
        """Called after every poll that worked."""
        self._state.set_channel_value(self._channel.name, "polled_at", self._clock())
        window = self._master.record() if self._master.active() else None
        if window and self._state.channel_value(self._channel.name, "connected") != window["armed_at"]:
            self._state.set_channel_value(self._channel.name, "connected", window["armed_at"])
        record = self._state.channel_value(self._channel.name, "connection")
        if not record:
            return
        self._state.set_channel_value(self._channel.name, "connection", None)
        if self.live:
            await self._post(
                commands.reconnected(self._channel.name, self._clock() - record["since"], record["reason"])
            )

    async def shutdown(self) -> None:
        """Ends the background wakes before the backend goes down."""
        self._service.abort_wakes()
        unsent = [queued for queued in self._queued.values() if not queued.typing]
        self._queued.clear()
        lost = self._take_unsent(wake_texts=True) + len(unsent)
        if lost:
            self._state.set_channel_value(self._channel.name, "lost_at_shutdown", lost)
        tasks = list(self._wakes)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for queued in unsent:
            await self._audit_refusal(queued.peer.name, "restarted", "Gator stopped before it could be sent.", queued.text)

    async def announce_online(self) -> None:
        """Its text is about opening a chat, so it is not said into one that is already open, nor right after the
        restart line, which already says the chat is back."""
        said, self._restart_said = self._restart_said, False
        if not said and not self._window.is_open():
            await self._post(commands.online())

    def note_sleep(self, start: float, end: float) -> None:
        if self._enabled:
            self._slept = (self._slept[0] if self._slept else start, end)

    def forget_sleep(self) -> None:
        self._slept = None

    async def _say_stale(self, skipped: int) -> None:
        """Messages dropped as too old right after a sleep were sent while the computer slept, so that is what
        is said instead of the generic line."""
        if not skipped:
            return
        slept = self._slept
        await self._post(commands.asleep(*slept) if slept else commands.stale_skipped(skipped, limit(self._stale)))

    async def _post(self, text: str, keeps_open: bool = True) -> str:
        """The id of the posted message, or "" when nothing was posted or the channel gave no id."""
        return await self._try_post(text, keeps_open) or ""

    def _keep_open(self) -> None:
        """Any post Gator makes restarts the quiet period of an open window. A closed window is never revived."""
        if self._window.is_open():
            self._window.extend()

    async def _post_all(self, parts: list[str], peer_session_id: str = "") -> None:
        """One reply. A reply in several parts goes out from a task of its own, paced and one reply at a time, so
        the polling loop never waits on the channel. `peer_session_id` is the agent that wrote it: a quote-reply
        to any of its parts goes back to that agent."""
        if len(parts) == 1:
            self._remember_peer_message(await self._post(parts[0]), peer_session_id)
        elif parts:
            self._spawn(self._send_parts(parts, peer_session_id))

    def _remember_peer_message(self, message_id: str, peer_session_id: str) -> None:
        if not message_id or not peer_session_id:
            return
        self._peer_messages[message_id] = peer_session_id
        while len(self._peer_messages) > PEER_MESSAGES_KEEP:
            self._peer_messages.popitem(last=False)
        self._state.set_channel_value(self._channel.name, PEER_MESSAGES_KEY, list(self._peer_messages.items()))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._wakes.add(task)
        task.add_done_callback(self._wakes.discard)

    async def _send_parts(self, parts: list[str], peer_session_id: str = "") -> None:
        """Each part is tried twice, but only after a failure the channel was told of: a part whose post got no
        answer may be in the chat already, so it is said so and never sent again. A part that does not go is said
        so, and the rest follow."""
        async with self._parts_lock:
            for number, part in enumerate(parts, 1):
                if number > 1:
                    await asyncio.sleep(PART_PAUSE_SECONDS)
                try:
                    posted = await self._post_now(part)
                    if posted is None:
                        await asyncio.sleep(PART_PAUSE_SECONDS)
                        posted = await self._post_now(part)
                    if posted is not None:
                        self._remember_peer_message(posted, peer_session_id)
                        continue
                    notice = commands.part_not_sent(number, len(parts))
                except PostUncertain:
                    notice = commands.part_unsure(number, len(parts))
                await self._post_now(notice, quiet=True)

    async def _try_post(self, text: str, keeps_open: bool = True) -> str | None:
        """The id of the posted message ("" when the channel posted but gave no id), or None when it did not post.
        Waits for a reply in parts to finish, so nothing lands between its parts."""
        async with self._parts_lock:
            return await self._post_now(text, quiet=True, keeps_open=keeps_open)

    async def _post_now(self, text: str, quiet: bool = False, keeps_open: bool = True) -> str | None:
        """One post. Raises PostUncertain when the chat may have received it, unless `quiet`."""
        try:
            posted = await asyncio.to_thread(self._channel.post, text) or ""
        except AutosendOff:
            if not self._autosend_noticed:
                self._autosend_noticed = True
                _log.info("Remote control is not replying on %s: auto-send is off", self._channel.name)
        except PostUncertain as exc:
            _log.warning("Remote control got no answer posting a reply: %s", exc)
            if not quiet:
                raise
        except Exception as exc:
            _log.warning("Remote control could not post a reply: %s", exc)
        else:
            if keeps_open:
                self._keep_open()
            return posted
        return None

    async def poll(self) -> None:
        await self.process(await asyncio.to_thread(self._channel.poll))
        await self.process_replies(await asyncio.to_thread(self._channel.poll_replies))

    async def process(self, messages: list[InboundMessage]) -> None:
        """`messages` is newest first, as the channel returns it."""
        channel = self._channel.name
        last = self._state.last_id(channel)
        if last is None:
            self._state.set_last_id(channel, messages[0].id if messages else "")
            return
        if not messages:
            return
        ids = [m.id for m in messages]
        fresh = messages[: ids.index(last)] if last in ids else messages
        self._state.set_last_id(channel, messages[0].id)
        skipped = 0
        for message in reversed(fresh):
            if self._is_own(message):
                continue
            await self._close_if_expired()
            command = (
                self._reply_command(message)
                or commands.parse(message.text, quoted=bool(message.reply_to))
                or await self._untagged(message)
            )
            if await self._execute(message, command):
                skipped += 1
        await self._say_stale(skipped)

    async def process_replies(self, messages: list[InboundMessage]) -> None:
        """Replies the channel lists apart from its messages, newest first. Each one is read once."""
        skipped = 0
        for message in reversed(messages):
            if not self._is_own(message) and await self._execute(message, self._reply_command(message)):
                skipped += 1
        await self._say_stale(skipped)

    async def _execute(self, message: InboundMessage, command: commands.Command | None) -> bool:
        """Runs `command` if it may run. True when it was dropped for being too old."""
        if command is None:
            return False
        if not self.live:
            await self._note_not_armed(message)
            return False
        if message.created_at > 0 and self._clock() - message.created_at > limit(self._stale):
            return True
        self._opens_window = False
        if command.kind == "open":
            self._already_open = self._window.open(message.created_at)
            if not self._already_open:
                self._note(f"Opened chat from {self._channel.name.capitalize()}")
                self._attachment_noticed = False
        elif command.kind in OPENS_WINDOW:
            self._window.extend()
        elif command.kind not in ("stop_all", "bye"):
            self._window.extend()
        self._sent_at = message.created_at
        try:
            await self._run(dataclasses.replace(command, sent_at=message.created_at))
        finally:
            self._sent_at = 0.0
        if command.kind in OPENS_WINDOW and self._opens_window and not self._window.open(message.created_at):
            self._attachment_noticed = False
        if self._window.is_open():
            self._hint_armed = True
        return False

    def _reply_command(self, message: InboundMessage) -> commands.Command | None:
        """A quote-reply or thread reply to a prompt message this chat posted answers that prompt, with the
        chat window closed and no `@gator`. An explicit command in it, such as `@gator/stop`, still runs."""
        if not message.reply_to:
            return None
        peer = self._peer_messages.get(message.reply_to)
        if peer is not None:
            typed = commands.parse(message.text, quoted=True)
            if typed is not None and typed.kind != "send":
                return None
            text = typed.text if typed else commands._cap_bytes(commands.parse_open(message.text, quoted=True).text)
            return commands.Command("peer_reply", name=peer, text=text) if text else None
        if self._state.find_prompt_message(self._channel.name, message.reply_to, self._clock()) is None:
            return None
        typed = commands.parse(message.text, quoted=True)
        text = typed.text if typed else message.text.strip()
        if text.lower().rstrip(".!") in commands.INTERRUPT_WORDS:
            return commands.Command("interrupt", reply_to=message.reply_to)
        return commands.Command("answer", text=text, reply_to=message.reply_to) if text else None

    async def _untagged(self, message: InboundMessage) -> commands.Command | None:
        """An ordinary message inside the open window, routed like `@gator <text>`. Anything with no
        timestamp, that arrived before the window opened, or that the older `/code` relay owns, is not
        ours. A long message or one with an attachment is not sent to the agent: the self-chat is
        often a notepad, so pasted mail or logs must not become prompts."""
        if message.created_at <= 0 or not self._addressed_to_gator(message):
            return None
        if not self._window.is_open():
            await self._closed_hint()
            return None
        if message.created_at < self._window.opened_at():
            return None
        text = message.text.strip()
        if message.attachments:
            if not self._attachment_noticed and await self._note_not_sent(message, commands.attachment_not_sent):
                self._attachment_noticed = True
            return None
        if len(text) > commands.UNTAGGED_MAX_CHARS:
            await self._note_not_sent(message, commands.too_long)
            return None
        return commands.parse_open(text, quoted=bool(message.reply_to))

    def _addressed_to_gator(self, message: InboundMessage) -> bool:
        """Plain text that is Gator's to read: not empty, not the older `/code` relay, not for another agent."""
        text = message.text.strip()
        if not text or LEGACY_CODE_RE.match(message.text):
            return False
        mention = commands.LEADING_MENTION_RE.match(text)
        return not (mention and mention.group(1).lower() != "gator" and self._service.resolve(mention.group(1)) is None)

    async def _closed_hint(self) -> None:
        """The first plain message after the chat closes gets one line on how to reopen it; then nothing until it opens."""
        if self._hint_armed and self._enabled and self._guard.armed:
            self._hint_armed = False
            await self._post(commands.chat_closed_hint(self._ticks()), keeps_open=False)

    async def _note_not_armed(self, message: InboundMessage) -> None:
        """A command that arrives while the switch is on but no window is open gets one plain line,
        and nothing runs: "timed out" when a window ran out, "not turned on" when none was opened
        (an upgrade, or after Disarm). Said once per window."""
        if not self._enabled or self._unhandled_deadline() is not None:
            return
        record = self._master.record()
        key = record["deadline"] if record else "never"
        if self._not_armed_noticed == key:
            return
        if message.created_at > 0 and self._clock() - message.created_at > limit(self._stale):
            return
        self._not_armed_noticed = key
        await self._post(
            commands.not_armed() if record is None else commands.timed_out_reply(master_window.ARM_SECONDS),
            keeps_open=False,
        )

    async def _note_not_sent(self, message: InboundMessage, reply: Callable[[], str]) -> bool:
        if not self.live or self._clock() - message.created_at > limit(self._stale):
            return False
        await self._post(reply())
        return True

    def _anyone_waiting(self) -> bool:
        """True while some session shows a prompt or is working on a request, for at most PROMPT_HOLD_SECONDS
        each, or while a message is queued for one (until _tend_queued gives up on it). A session that only
        sounds like it asked something has no prompt and does not keep the chat open."""
        now = self._clock()
        holds, held = {}, False
        for session in self._service.list():
            if session.prompt is not None:
                marker = session.prompt.id
            elif session.awaiting_since is not None and session.state == LIVE:
                marker = f"turn:{session.awaiting_since}"
            else:
                continue
            seen_id, since = self._holds.get(session.id, ("", now))
            since = since if seen_id == marker else now
            holds[session.id] = (marker, since)
            held = held or now - since < PROMPT_HOLD_SECONDS
        self._holds = holds
        return held or bool(self._queued)

    async def _close_if_expired(self) -> None:
        if self._window.expired() and not self._anyone_waiting():
            self._window.close()
            await self._post(commands.chat_closed_quiet(back=self._drop_target()), keeps_open=False)

    def _is_own(self, message: InboundMessage) -> bool:
        return commands.is_own_message(message.text) or self._state.is_own_post(
            self._channel.name, message.id
        )

    async def _run(self, command: commands.Command) -> None:
        if not self._exempt_from_rate_limit(command) and not self._guard.allow_command():
            if count := self._guard.drop():
                await self._post(commands.slow_down(self._guard.wait_seconds(), count))
            return
        try:
            await self._dispatch(command)
        except Refusal as exc:
            await self._post(str(exc))
        except RemoteError as exc:
            await self._post(commands.error_reply(str(exc)))
        except Exception:
            _log.warning("Remote command %s failed", command.kind, exc_info=True)
            await self._post(commands.command_failed())

    def _exempt_from_rate_limit(self, command: commands.Command) -> bool:
        """Stopping and answering a waiting prompt are never held back by the limit."""
        if command.kind in ("stop", "stop_all", "answer", "interrupt", "cancel", "send_anyway"):
            return True
        if command.kind != "send":
            return False
        target = self._reply_target(command.text)
        return target is not None and isinstance(prompts.resolve(*target), prompts.Answer)

    def _reply_target(self, text: str) -> tuple[prompts.Prompt, str] | None:
        """The prompt `_send` would answer with `text`, and the reply it would type: only the session the
        message goes to, never another session's prompt."""
        mention = commands.LEADING_MENTION_RE.match(text)
        if mention:
            name, rest = mention.group(1), (mention.group(2) or "").strip()
            session = self._service.resolve(name)
            if session is not None:
                return (session.prompt, rest) if session.waiting and session.prompt is not None and rest else None
            if name.lower() not in _TAGS:
                return None
            text = rest
        first, _, rest = text.partition(" ")
        named = self._service.resolve(first.rstrip(":"))
        if named is not None and rest.strip():
            return (named.prompt, rest.strip()) if named.waiting and named.prompt is not None else None
        waiting = [s for s in [*self._service.list(), *self._watched_waiting()] if s.waiting and s.prompt is not None]
        return (waiting[0].prompt, text) if len(waiting) == 1 else None

    async def _dispatch(self, command: commands.Command) -> None:
        kind = command.kind
        if kind != "send":
            self._asked = None
        if kind not in ("send", *OPENS_WINDOW):
            self._menu = None
        if kind == "help":
            await self._post(commands.help_text(self._window.is_open(), self._ticks()))
        elif kind == "open":
            await self._open_chat()
        elif kind == "bye":
            self._window.close()
            await self._post(commands.chat_closed_bye(back=self._drop_target()), keeps_open=False)
        elif kind == "list":
            await self._post(await self._list_text())
        elif kind in ("summon", "summonall"):
            await self._summon(all_peers=kind == "summonall")
        elif kind == "shortcut":
            await self._shortcut(command)
        elif kind == "peer_reply":
            await self._peer_reply(command)
        elif kind == "status":
            await self._post(await self._status(command.name))
        elif kind == "stop":
            await self._service.stop(self._pick(command.name, required=True)[0].id)
        elif kind == "stop_all":
            await self._stop_all()
        elif kind == "answer":
            await self._answer_quoted(command)
        elif kind == "interrupt":
            await self._interrupt(command)
        elif kind == "cancel":
            await self._cancel_queued(self._pick_unsent(command.name, "cancel", held_only=False))
        elif kind == "send_anyway":
            await self._send_anyway(self._pick_unsent(command.name, "send-anyway", held_only=True))
        elif kind == "resume":
            await self._resume_chosen(command.name)
        elif kind == "unknown":
            await self._post(commands.not_a_command(self._ticks(), self._window.is_open()))
        elif kind == "moved":
            await self._post(commands.moved_command(self._ticks()))
        elif kind == "send":
            await self._send(command.text, command.tagged, command.sent_at)
        else:
            _log.warning("Remote command %s has no handler", kind)
            await self._post(commands.command_failed())

    def _ticks(self) -> bool:
        """Slack renders backticks as code; Teams would show them as they are."""
        return self._channel.name != "teams"

    async def _stop_all(self) -> None:
        self._stopping = True  # nothing queued is typed while the sessions are being stopped
        try:
            stopped, failed = await self._service.stop_all()
            if failed:
                await self._post(
                    commands.stop_all_failed(
                        ", ".join(s.short for s in failed), ", ".join(s.short for s in stopped)
                    )
                )
                return
            self._guard.stop_all()
            self._state.set_disarmed(self._channel.name, True)
            self._window.close()
            back = self._drop_target()
            asleep, waiting = _left_behind(stopped)
            await self._post(
                commands.stopped(len(stopped), asleep=asleep, waiting=waiting, back=back)
                if stopped
                else commands.no_sessions(back=back)
            )
        finally:
            self._stopping = False

    def _pick(self, name: str | None, required: bool = False) -> list[Session]:
        if name:
            session = self._service.resolve(name)
            if session is None:
                raise Refusal(commands.session_not_found(name))
            return [session]
        sessions = self._service.list()
        if required and len(sessions) != 1:
            if not sessions:
                raise Refusal(commands.no_sessions())
            self._asked = ("stop", [s.short for s in sessions][: commands.CHOICES_SHOWN], self._clock())
            raise Refusal(commands.which_to_stop([s.short for s in sessions], digits=not self._prompt_showing()))
        return sessions

    def _since(self, session: Session) -> float:
        if session.waiting:
            return session.last_event_at or session.last_activity
        turn = self._turns.get(session.id)
        if turn is not None and session.awaiting_since is not None:
            return turn.started
        return session.awaiting_since if session.awaiting_since is not None else session.last_activity

    def _reserved(self) -> frozenset[str]:
        return _RESERVED_NAMES | {s.short for s in self._service.list()}

    async def _peer_list(self, *, refresh: bool = False) -> list[Peer]:
        """The other agents in the default project that can be messaged. A listing that fails is no
        reason to refuse a command that is not about them."""
        if self._peers is None:
            return []
        try:
            project = self._service.default_project()
            if project is None:
                return []
            return self._not_ours(await self._peers.peers(project.id, self._own_ptys(), refresh=refresh))
        except Exception as exc:
            _log.warning("Remote control could not list the other agents: %s", exc)
            return []

    def _own_ptys(self) -> set[str]:
        return {s.pty_id for s in self._service.list() if s.pty_id}

    def _not_ours(self, peers: list[Peer]) -> list[Peer]:
        """A lane of this chat that was woken has a new terminal, so its old sleeping record would be listed
        as another agent unless its session id is excluded too."""
        own = {s.vendor_session_id for s in self._service.list() if s.vendor_session_id}
        return [p for p in peers if p.session_id not in own]

    @staticmethod
    def _ordered(peers: list[Peer]) -> list[Peer]:
        """Live ones first, then the asleep ones, the most recent first."""
        live = [p for p in peers if p.state == "live"]
        asleep = sorted((p for p in peers if p.state != "live"), key=lambda p: -(p.at or 0.0))
        return [*live, *asleep]

    def _row(self, peer: Peer) -> commands.PeerRow:
        age = self._clock() - peer.at if peer.at is not None else None
        return commands.PeerRow(
            commands.peer_label(peer.display), peer.state != "live", peer.snippet, max(0.0, age) if age is not None else None
        )

    async def _find_peer(self, session_id: str, *, refresh: bool = False) -> tuple[Peer | None, bool]:
        """The listed agent with this session id, and whether the listing could be read: an agent that is
        not there and a listing that failed must not be told apart by one empty answer."""
        project = self._service.default_project()
        if self._peers is None or project is None:
            return None, True
        try:
            peers = self._not_ours(await self._peers.peers(project.id, self._own_ptys(), refresh=refresh))
        except Exception as exc:
            _log.warning("Remote control could not list the other agents: %s", exc)
            return None, False
        return next((p for p in peers if p.session_id == session_id), None), True

    def _drop_target(self) -> bool:
        """Back with Gator. True when an agent had been picked, so the reply can say so."""
        had = self._target is not None
        self._target = None
        self._menu = None
        return had

    async def _list_text(self) -> str:
        peers = self._ordered(await self._peer_list(refresh=True))
        reserved = self._reserved()
        handles = [p.spaceless.casefold() for p in peers]
        shown = peers[: commands.PEERS_SHOWN]
        reach = next(
            (
                p.spaceless
                for p in shown
                if addressable(p, reserved) and p.spaceless.casefold() not in reserved and handles.count(p.spaceless.casefold()) == 1
            ),
            "",
        )
        return commands.session_list(
            self._session_rows(self._service.list()),
            [self._row(p) for p in shown],
            max(0, len(peers) - commands.PEERS_SHOWN),
            reach,
        )

    async def _open_chat(self) -> None:
        """The greeting, or the reply to `hi` while the chat is open. Both number the agents a reply can pick."""
        peers = self._ordered(await self._peer_list(refresh=True))
        shown = peers[: commands.PEERS_SHOWN]
        if shown:
            self._menu = _Menu(self._clock(), {1: None, **{n: p for n, p in enumerate(shown, 2)}})
        rows = [self._row(p) for p in shown]
        more = len(peers) - len(shown)
        if self._already_open:
            await self._post(commands.already_open(rows, more))
        else:
            await self._post(commands.greeting(self._ticks(), rows, more))

    async def _summon(self, *, all_peers: bool) -> None:
        """A numbered list of who can be talked to. Gator is 1; a number or a name picks for PICK_SECONDS."""
        peers = self._ordered(await self._peer_list(refresh=True))
        if not peers:
            self._drop_target()
            await self._post(commands.summon_empty())
            return
        self._opens_window = True
        shown = peers[: commands.SUMMON_ALL_SHOWN if all_peers else commands.PEERS_SHOWN]
        self._menu = _Menu(self._clock(), {1: None, **{n: p for n, p in enumerate(shown, 2)}})
        rows = [self._row(p) for p in shown]
        older = len(peers) - len(shown)
        if all_peers:
            live = [r for r in rows if not r.asleep]
            await self._post(commands.summon_all(live, rows[len(live) :], older))
        else:
            await self._post(commands.summon_list(rows, older))

    async def _shortcut(self, command: commands.Command) -> None:
        """`@gator/name` or `@gator/name text`: the exact spaceless name picks the agent."""
        word, text = command.name or "", command.text
        if word.casefold() == commands.gator_name().casefold():
            self._drop_target()
            if text:
                await self._send(text, True, command.sent_at)
            else:
                await self._post(commands.summon_back())
            return
        if self._service.resolve(word) is not None:
            await self._send(f"@{word} {text}".rstrip(), True, command.sent_at)
            return
        matches = [] if word.casefold() in self._reserved() else spaceless_matches(await self._peer_list(refresh=True), word)
        if not matches:
            await self._post(commands.summon_no_match(word, listed=False))
        elif len(matches) > 1:
            await self._ask_which(matches, text)
        else:
            await self._pick_peer(matches[0], text)

    async def _ask_which(self, matches: list[Peer], text: str) -> None:
        """Several agents answer to the name: ask for one of their numbers, adding any the list did not show."""
        menu = self._menu if self._menu is not None and self._clock() - self._menu.at <= commands.PICK_SECONDS else None
        choices = dict(menu.choices) if menu is not None else {1: None}
        numbers = {p.session_id: n for n, p in choices.items() if p is not None}
        asked = []
        for peer in self._ordered(matches):
            number = numbers.get(peer.session_id)
            if number is None:
                number = max(choices) + 1
                choices[number] = peer
            asked.append((number, self._row(peer)))
        self._menu = _Menu(self._clock(), choices, text, self._sent_at)
        self._opens_window = True
        await self._post(commands.summon_duplicate(sorted(asked, key=lambda item: item[0])))

    async def _pick_peer(self, peer: Peer, text: str = "") -> None:
        self._require_chosen(peer, pick=True)
        if peer.entry.get("ended"):
            raise Refusal(commands.peer_ended(peer.display, peer.spaceless))
        now = self._clock()
        self._menu = None
        self._target = _Target(peer.session_id, peer.display, now, now)
        self._opens_window = True
        if text:
            await self._post(commands.summon_now_talking(peer.display))
            await self._message_peer(peer, text)
            return
        if peer.state != "live":
            await self._post(commands.summon_asleep(peer.display))
        await self._post(commands.summon_now_talking(peer.display))

    async def _answer_pick(self, text: str) -> bool:
        """A bare number or name sent soon after a list picks from it. Anything of more than one word is an
        ordinary message and closes the list; a single word that matches nothing is told so and the list stays."""
        menu = self._menu
        if menu is None:
            return False
        if self._clock() - menu.at > commands.PICK_SECONDS:
            self._menu = None
            return False
        word = text.strip().rstrip(".!?,;:")
        if not word or len(word.split()) != 1:
            self._menu = None
            return False
        if not word.isdigit() and self._answers_a_prompt(word):
            return False
        if menu.text:
            self._sent_at = menu.sent_at  # what gets delivered was written before this pick
        if word.isdigit():
            if int(word) not in menu.choices:
                await self._post(commands.summon_no_match(word))
                return True
            chosen = menu.choices[int(word)]
        elif word.casefold() == commands.gator_name().casefold():
            chosen = None
        else:
            matches = spaceless_matches(await self._peer_list(refresh=True), word)
            if not matches:
                await self._post(commands.summon_no_match(word))
                return True
            if len(matches) > 1:
                await self._ask_which(matches, menu.text)
                return True
            chosen = matches[0]
        if chosen is None:
            self._drop_target()
            await self._post(commands.summon_back_unsent() if menu.text else commands.summon_back())
        else:
            await self._pick_peer(chosen, menu.text)
        return True

    async def _send_to_target(self, text: str) -> None:
        """Plain text goes to the agent that was picked, found again by its session id: an agent woken since has
        a new terminal."""
        target = self._target
        peer, ok = await self._find_peer(target.session_id, refresh=True)
        if not ok:
            raise Refusal(commands.summon_unreachable(target.name))
        if peer is not None:
            target.missing_since = None
            await self._message_peer(peer, text)
            return
        if self._target_gone(target):
            await self._post(commands.summon_target_stopped(target.name, unsent=True))
            return
        raise Refusal(commands.summon_missing(target.name))

    def _target_gone(self, target: _Target) -> bool:
        """True, with the target let go, once its agent has been missing from the listing for TARGET_MISSING_SECONDS:
        a wake can make it vanish for a moment."""
        now = self._clock()
        if target.missing_since is None:
            target.missing_since = now
        if now - target.missing_since < TARGET_MISSING_SECONDS:
            return False
        self._drop_target()
        return True

    async def _peer_reply(self, command: commands.Command) -> None:
        """A quote-reply to something an agent said goes back to that agent, picked or not."""
        peer, ok = await self._find_peer(command.name or "", refresh=True)
        if not ok:
            raise Refusal(commands.summon_unreachable("that agent"))
        if peer is None:
            raise Refusal(commands.peer_gone())
        await self._message_peer(peer, command.text)

    async def _check_target(self) -> None:
        """Lets the picked agent go when its time is up, or when it has been missing for TARGET_MISSING_SECONDS
        (a wake can make it vanish from the listing for a moment)."""
        target = self._target
        if target is None:
            return
        now = self._clock()
        if now - target.since >= commands.TARGET_MAX_SECONDS:
            self._drop_target()
            await self._post(commands.summon_reset(f"12 hours with {commands.peer_label(target.name)} is the limit."))
            return
        peer, ok = await self._find_peer(target.session_id)
        if not ok:
            return
        if peer is not None:
            target.missing_since = None
        elif self._target_gone(target):
            await self._post(commands.summon_target_stopped(target.name))

    async def _try_peer(self, text: str, colon_only: bool = False) -> bool:
        """Sends `text` to the other agent its first words name. False when they name none."""
        peers = await self._peer_list()
        found = resolve_peer(peers, text, self._reserved(), colon_only) if peers else None
        if found is None:
            return False
        if found.peer is None:
            first = found.candidates[0]
            await self._audit_refusal(first.name, "ambiguous_name", "Several agents share that name.", text)
            raise Refusal(commands.peer_ambiguous(first.name, [(p.short, p.state) for p in found.candidates]))
        await self._message_peer(found.peer, found.text)
        return True

    async def _audit_refusal(self, peer_name: str, code: str, reason: str, text: str) -> None:
        import agent_wake

        sender = {"name": f"{self._channel.name.title()} chat"}
        try:
            await asyncio.to_thread(agent_wake.audit_refusal, sender, peer_name, code, reason, text)
        except Exception:
            _log.warning("could not audit a refused message to %s", peer_name, exc_info=True)

    def _away_list(self) -> list[dict] | None:
        """The sessions chosen when Remote was turned on, or None when no list was confirmed (turned on the old
        way, or not on at all): then every reachable session may be messaged."""
        return away.chosen(self._state) if self._master.active() else None

    def _chosen(self, peer: Peer) -> bool:
        chosen = self._away_list()
        return chosen is None or any(e["session_id"] == peer.session_id for e in chosen)

    def _require_chosen(self, peer: Peer, *, pick: bool = False) -> None:
        if not self._chosen(peer):
            raise Refusal(commands.pick_not_chosen(peer.display) if pick else commands.peer_not_chosen(peer.display))

    async def _message_peer(
        self, peer: Peer, text: str, project: Project | None = None, *, allow_unknown: bool = False
    ) -> None:
        if not text:
            raise Refusal(commands.mention_needs_text(commands.peer_label(peer.name)))
        if peer.entry.get("ended"):
            raise Refusal(commands.peer_ended(peer.display, peer.spaceless))
        waiting = self._app_waiting(peer)
        if waiting is not None:
            await self._answer_by_number(waiting, text)
            return
        self._require_chosen(peer)
        if peer.session_id in self._queued:  # a second message must not overtake the first
            raise Refusal(commands.peer_already_queued(peer.name))
        asleep = peer.state != "live" and self._away_list() is not None
        wait = self._peers.limiter.wait_seconds(peer.session_id)
        if wait:
            await self._audit_refusal(peer.name, "peer_limit", "The hourly limit for that agent was reached.", text)
            raise Refusal(commands.peer_limit(peer.name, self._peers.limiter.limit, wait))
        if self._service.owes_reply(peer.pty_id):
            await self._queue(peer, text, project, allow_unknown)
            return
        if asleep:
            await self._post(commands.peer_waking(peer.display))
        try:
            delivery = await self._peers.deliver(
                peer, text, f"{self._channel.name.title()} chat", allow_unknown=allow_unknown
            )
        except PeerRefused as exc:
            if exc.code == "unknown_mode" and await self._ask_unknown_mode(peer, text, project):
                return
            if asleep and exc.code == "failed":
                raise Refusal(commands.peer_wake_failed(peer.display, peer.spaceless)) from exc
            if asleep and exc.code == "not_ready":
                raise Refusal(commands.peer_starting(peer.display)) from exc
            if exc.state == "working":
                await self._queue(peer, text, project, allow_unknown)
                return
            reason = f"{exc.reason}\n{exc.prompt}" if exc.prompt else exc.reason
            raise Refusal(
                commands.peer_refused(peer.name, reason, permanent=exc.code not in TRANSIENT_REFUSALS)
            ) from exc
        await self._delivered(peer, delivery, project)

    async def _delivered(self, peer: Peer, delivery: Delivery, project: Project | None) -> None:
        project = project or self._project_of(peer)
        if project is not None:
            try:
                self._service.adopt(delivery.pty_id, project, peer.name, peer.session_id)
            except RemoteError:
                _log.warning("could not watch %s for its reply; the message was delivered", peer.name)
        await self._post(commands.peer_sent(peer.name, delivery.woke))

    async def _ask_unknown_mode(
        self, peer: Peer, text: str, project: Project | None, sent_at: float | None = None
    ) -> bool:
        """Asks whether to send to a session whose permission mode is not known, keeping the message for
        the answer. False while a prompt is showing, when a bare number would answer that instead."""
        if self._prompt_showing():
            return False
        written = self._sent_at if sent_at is None else sent_at
        self._asked = ("unknown-mode", (peer, text, project, written), self._clock())
        bare = self._window.is_open() or self._opens_window
        await self._post(commands.mode_unknown(peer.name, bare))
        return True

    async def _send_unknown_mode(self, asked_about: Peer, text: str, project: Project | None) -> None:
        """The person's yes. The agent is listed again, since one woken since has a new terminal, and it may
        belong to another project than the default."""
        peer, _ok = await self._find_peer(asked_about.session_id, refresh=True)
        peer = peer or await self._peers.by_pty(asked_about.pty_id)
        if peer is None or peer.session_id != asked_about.session_id:
            raise Refusal(commands.summon_unreachable(asked_about.name))
        await self._message_peer(peer, text, project, allow_unknown=True)

    async def _queue(self, peer: Peer, text: str, project: Project | None, allow_unknown: bool = False) -> None:
        if peer.session_id in self._queued:
            raise Refusal(commands.peer_already_queued(peer.name))
        now = self._clock()
        self._queued[peer.session_id] = _PeerWait(
            peer.session_id, peer, text, project, started=now, next_try=now + QUEUE_RETRY_SECONDS,
            allow_unknown=allow_unknown, sent_at=self._sent_at,
        )
        await self._post(commands.peer_queued(peer.name))

    async def _tend_queued(self) -> None:
        """Retries each queued message while its agent is still busy, and gives up after PEER_HOLD_SECONDS.
        A retry runs in the background so the polling loop never waits on an agent's turn."""
        now = self._clock()
        expired = []
        for queued in list(self._queued.values()):
            if queued.attempting:
                continue
            if now - queued.started >= commands.PEER_HOLD_SECONDS:
                del self._queued[queued.session_id]
                expired.append(queued)
            elif now >= queued.next_try:
                queued.attempting = True
                queued.next_try = now + QUEUE_RETRY_SECONDS
                self._spawn(self._retry_queued(queued))
        for queued in expired:
            await self._audit_refusal(queued.peer.name, "busy_expired", "It stayed busy until the wait ran out.", queued.text)
            await self._post(commands.peer_hold_expired(queued.peer.name))

    async def _announce_switched_off(self, queued: _PeerWait) -> None:
        await self._audit_refusal(queued.peer.name, "switched_off", "Remote was switched off.", queued.text)
        await self._post(commands.peer_switched_off(queued.peer.name))

    async def _notify_queued_peers_dropped(self) -> None:
        dropped = []
        for queued in list(self._queued.values()):
            if queued.attempting:
                queued.dropped = True
            else:
                del self._queued[queued.session_id]
                dropped.append(queued)
        for queued in dropped:
            await self._announce_switched_off(queued)

    async def _retry_queued(self, queued: _PeerWait) -> None:
        try:
            if self._queued.get(queued.session_id) is not queued:
                return
            if queued.dropped:
                self._queued.pop(queued.session_id, None)
                await self._announce_switched_off(queued)
                return
            if not self.live:
                return
            if not self._chosen(queued.peer):
                await self._drop_unchosen(queued)
                return
            wait = self._peers.limiter.wait_seconds(queued.peer.session_id)
            if wait:
                self._queued.pop(queued.session_id, None)
                await self._audit_refusal(queued.peer.name, "peer_limit", "The hourly limit for that agent was reached.", queued.text)
                await self._post(commands.peer_limit(queued.peer.name, self._peers.limiter.limit, wait))
                return
            if self._service.owes_reply(queued.peer.pty_id):
                return
            same_run = self._proceed()

            def still_wanted() -> bool:
                # True means it is typed next, so from here it cannot be cancelled.
                queued.typing = (
                    self._queued.get(queued.session_id) is queued
                    and not queued.dropped
                    and not self._stopping
                    and self.live
                    and same_run()
                    and self._chosen(queued.peer)
                )
                self._queued.save()
                return queued.typing

            try:
                delivery = await self._peers.deliver(
                    queued.peer,
                    queued.text,
                    f"{self._channel.name.title()} chat",
                    allow_unknown=queued.allow_unknown,
                    still_wanted=still_wanted,
                )
            except PeerRefused as exc:
                if self._queued.get(queued.session_id) is not queued:
                    return  # cancelled while this attempt waited
                if exc.state in QUEUE_STATES or exc.code in ("busy", "withdrawn"):
                    if queued.dropped or not (self.live and same_run()):
                        self._queued.pop(queued.session_id, None)
                        await self._announce_switched_off(queued)
                    elif not self._chosen(queued.peer):
                        await self._drop_unchosen(queued)
                    return
                self._queued.pop(queued.session_id, None)
                if exc.code == "unknown_mode" and await self._ask_unknown_mode(
                    queued.peer, queued.text, queued.project, queued.sent_at
                ):
                    return
                reason = f"{exc.reason}\n{exc.prompt}" if exc.prompt else exc.reason
                await self._post(commands.peer_refused(queued.peer.name, reason, permanent=exc.code not in TRANSIENT_REFUSALS))
                return
            except Exception as exc:
                if self._queued.get(queued.session_id) is not queued:
                    return
                _log.warning("Remote control could not confirm a queued message was delivered: %s", type(exc).__name__)
                self._queued.pop(queued.session_id, None)
                await self._audit_refusal(queued.peer.name, "delivery_uncertain", "The delivery could not be confirmed.", queued.text)
                await self._post(commands.peer_delivery_uncertain(queued.peer.name))
                return
            self._queued.pop(queued.session_id, None)
            await self._delivered(queued.peer, delivery, queued.project)
        finally:
            queued.attempting = queued.typing = False
            self._queued.save()

    async def _drop_unchosen(self, queued: _PeerWait) -> None:
        """It was taken off the away list while its message waited."""
        self._queued.pop(queued.session_id, None)
        await self._audit_refusal(queued.peer.name, "not_chosen", "It was taken off the away list.", queued.text)
        await self._post(commands.peer_not_chosen(queued.peer.display))

    def _app_waiting(self, peer: Peer) -> Session | None:
        """The terminal Remote did not start that the peer is, when it is waiting on a prompt. One already
        messaged from chat is watched by the service, and the terminal scan skips it."""
        sessions = [*self._service.watched(ADOPTED), *self._app.values()]
        return next((s for s in sessions if s.pty_id == peer.pty_id and s.waiting and s.prompt is not None), None)

    async def _answer_by_number(self, session: Session, text: str) -> None:
        """Answers a terminal Remote did not start by its prompt's number, or a question in the user's own words,
        through the same guards as any answer, so nothing sent before the prompt appeared is typed. Anything else
        is not typed, and the refusal shows the prompt and its options."""
        shown = session.prompt
        reply = prompts.by_number(shown, text)
        if reply is None:
            if shown.kind == prompts.QUESTION and session.prompt_seen_at > 0 and self._sent_at > 0:
                await self._answer(session, text, self._sent_at, free_text=True, expect=shown)
                return
            raise Refusal(
                prompts.number_refusal(session.short, session.project.name, shown, prefix=await self._prefix(session))
            )
        await self._answer(session, reply, self._sent_at, expect=shown)

    async def _resume_chosen(self, word: str | None) -> None:
        """`@gator/resume name`: brings a session of the away list back, typing nothing into it."""
        import agent_wake

        chosen = self._away_list() or []
        if not word:
            raise Refusal(commands.resume_which([away.handle(e["name"], e["session_id"]) for e in chosen]))
        matches = away.find_chosen(chosen, word)
        if not matches:
            known = await asyncio.to_thread(away.find_known, word)
            raise Refusal(commands.resume_not_chosen(known[0]["name"]) if known else commands.resume_unknown(word))
        if len(matches) > 1:
            raise Refusal(commands.resume_which([e["session_id"][:8] for e in matches]))
        entry = matches[0]
        name = entry["name"]
        handle = away.handle(name, entry["session_id"])
        if await asyncio.to_thread(away.current_state, entry["session_id"]) == away.OPEN:
            raise Refusal(commands.resume_running(name))
        if not away.begin_resume(entry["session_id"]):
            raise Refusal(commands.resume_running(name))
        try:
            await self._post(commands.resume_started(name))
            target = await asyncio.to_thread(away.wake_entry, entry)
            await agent_wake.resume_entry(target, f"{self._channel.name.title()} chat")
        except agent_wake.WakeRefused as exc:
            if exc.code == "not_ready":
                raise Refusal(commands.resume_needs_person(name)) from exc
            raise Refusal(commands.resume_failed(name, handle)) from exc
        finally:
            away.end_resume(entry["session_id"])
        if self._peers is not None:
            self._peers.forget()
        await self._post(commands.resume_done(name))

    async def _say_ended(self) -> None:
        """One notice for the chosen sessions that stopped running, so the person knows to resume them."""
        now = self._clock()
        if self._away_list() is None or now - self._away_checked < AWAY_CHECK_SECONDS:
            return
        self._away_checked = now
        await asyncio.to_thread(away.sweep, self._state, now)
        ended = await asyncio.to_thread(away.take_ended_notices, self._state, self._channel.name)
        if ended:
            await self._post(
                commands.away_ended([(e["name"], away.handle(e["name"], e["session_id"])) for e in ended])
            )

    def _session_rows(self, sessions: list[Session]) -> list[tuple[str, str, str, float, str]]:
        now = self._clock()
        return [
            (s.short, s.project.name, _state_word(s), now - self._since(s), prompts.answer_word(s.prompt))
            for s in sessions
        ]

    def _project_of(self, peer: Peer) -> Project | None:
        """The peer's own project, so its reply is labelled with where it works, not with the default."""
        default = self._service.default_project()
        project_id = peer.entry.get("project_id")
        if default is None or not project_id or project_id == default.id:
            return default
        return Project(id=project_id, name=project_id, repo_path="")

    def _describe(self, sessions: list[Session]) -> str:
        return commands.session_list(self._session_rows(sessions))

    async def _status(self, name: str | None) -> str:
        sessions = self._pick(name)
        if len(sessions) != 1:
            return self._describe(sessions)
        s = sessions[0]
        if s.prompt is not None:
            prefix = "" if s.kind == ADOPTED else await self._prefix(s)
            return prompts.waiting_message(s.short, s.project.name, s.prompt, prefix=prefix)
        word = _state_word(s)
        status = commands.session_status(
            s.short,
            word,
            self._since(s),
            s.last_activity,
            project=s.project.name,
            several=self._several(s),
            now=self._clock(),
            last_step=await self._service.last_step(s) if word == commands.WORKING else "",
        )
        return commands.with_title(status, s.short, s.project.name, self._several(s), await self._title(s))

    async def _send(self, text: str, tagged: bool = True, sent_at: float = 0.0) -> None:
        """A message to a session. `@name text`, `name text` and `name: text` pick one; otherwise the
        waiting session if exactly one waits, else the only running one, else a new session in the
        default project. Another agent in the project is reached by its name, and only when the message
        carries the `@gator` tag: an open chat window never routes to one."""
        if tagged:
            self._menu = None
        if await self._answer_asked(text) or (not tagged and await self._answer_pick(text)):
            return
        mention = commands.LEADING_MENTION_RE.match(text)
        if mention:
            name, rest = mention.group(1), (mention.group(2) or "").strip()
            session = self._service.resolve(name)
            if session is not None:
                if not rest:
                    raise Refusal(commands.mention_needs_text(session.short))
                await self._deliver(session, rest, sent_at)
                return
            if name.lower() not in _TAGS:
                if tagged and await self._try_peer(text):
                    return
                recent = sorted(self._service.list(), key=lambda s: s.last_activity, reverse=True)
                raise Refusal(commands.unknown_mention(name, [s.short for s in recent]))
            if not rest:
                await self._post(commands.help_text(self._window.is_open(), self._ticks()))
                return
            text = rest
        first, _, rest = text.partition(" ")
        named = self._service.resolve(first.rstrip(":"))
        if named is not None and rest.strip():
            await self._deliver(named, rest.strip(), sent_at)
            return
        if self._target is not None:
            if tagged and await self._try_peer(text):
                return
            await self._send_to_target(text)
            return
        sessions = self._service.list()
        waiting = [s for s in sessions if s.waiting]
        watched = self._watched_waiting()
        # A waiting session is being answered: the answer may start with a peer's name, so only
        # `name: text` reaches the peer then.
        if tagged and await self._try_peer(text, colon_only=bool(waiting or watched)):
            return
        if any(isinstance(prompts.resolve(s.prompt, text), prompts.Answer) for s in watched):
            if len(waiting) + len(watched) > 1:
                raise Refusal(commands.which_prompt())
            await self._answer(watched[0], text, sent_at)
            return
        # Words answer a question in a tab Remote did not start too: tagged, or sent after it appeared.
        if not waiting and any(
            s.prompt.kind == prompts.QUESTION and (tagged or _sent_after_prompt(s, sent_at)) for s in watched
        ):
            if len(watched) > 1:
                raise Refusal(commands.which_prompt())
            await self._answer(watched[0], text, sent_at, free_text=True)
            return
        if len(waiting) == 1:
            # Untagged words could be meant for either prompt, so neither gets them.
            if watched and not tagged and not isinstance(prompts.resolve(waiting[0].prompt, text), prompts.Answer):
                raise Refusal(commands.which_prompt())
            await self._deliver(waiting[0], text, sent_at, tagged)
        elif len(sessions) == 1:
            await self._deliver(sessions[0], text, sent_at, tagged)
        elif sessions:
            raise Refusal(commands.which_session([s.short for s in sessions]))
        else:
            project = self._service.default_project()
            if project is None:
                raise Refusal(commands.no_default_project())
            prompt = f"{text}\n\n{self._hint}" if self._hint else text
            self._begin(await self._service.start(project, prompt))

    async def _deliver(self, session: Session, text: str, sent_at: float = 0.0, tagged: bool = True) -> None:
        if await self._service.needs_wake(session):
            if await self._route_elsewhere(session, text):
                return
            await self._start_wake(session, text)
            return
        await self._service.refresh(session.id)
        if session.waiting and session.prompt is not None:
            await self._answer(session, text, sent_at, free_text=tagged or _sent_after_prompt(session, sent_at))
            return
        waiting = self._waiting.get(session.id)
        if waiting is not None and self._outbox.get(session.id):
            await self._join_waiting(session, text, waiting)
            return
        busy = session.awaiting_since is not None and session.kind == STARTED
        elapsed = self._clock() - self._since(session)
        if busy or self._outbox.get(session.id):
            self._turns.setdefault(session.id, _Turn(started=self._clock() - elapsed, last_note=self._clock()))
            self._enqueue(session, text)
            await self._post(
                await self._lane_copy(commands.busy_queued, session, elapsed, await self._service.last_step(session))
            )
            return
        try:
            await self._service.send(session.id, text)
        except Asleep:
            await self._start_wake(session, text)
            return
        except (InUse, DraftHeld) as exc:
            await self._defer(session, text, held=isinstance(exc, DraftHeld))
            return
        except NotSubmitted as exc:
            raise Refusal(await self._lane_copy(commands.typed_not_sent, session)) from exc
        except Refusal:
            raise
        except RemoteError as exc:
            raise Refusal(
                await self._lane_copy(commands.send_failed, session, str(exc), permanent=exc.permanent)
            ) from exc
        self._state.clear_prompt_messages(self._channel.name, session.id)
        self._note(f"Sent '{_preview(text)}' to {session.project.name}")
        self._begin(session)

    def _enqueue(self, session: Session, text: str) -> None:
        """A message to a working session is typed in order by a task of its own: typing waits for the session
        to take input, which can take minutes, and the polling loop must not wait with it."""
        box = self._outbox.setdefault(session.id, [])
        box.append(_Queued(text, self._clock()))
        if len(box) == 1:
            task = asyncio.create_task(self._drain(session, box, self._proceed()))
            self._drains[session.id] = task
            self._wakes.add(task)
            task.add_done_callback(self._wakes.discard)

    async def _defer(self, session: Session, text: str, *, held: bool) -> None:
        """The user is typing in that session (queued: it goes in when they pause) or left a half-written draft while
        away (held: it waits for their word). Either way it is in the queue and nothing was typed."""
        now = self._clock()
        self._waiting[session.id] = _Waiting(since=now, held=held, told=True, fresh=True)
        self._enqueue(session, text)
        if held:
            self._asked = ("hold", session.id, self._clock())
            await self._post(await self._lane_copy(commands.held, session, digits=not self._prompt_showing()))
        else:
            await self._post(await self._lane_copy(commands.queued, session))

    async def _join_waiting(self, session: Session, text: str, waiting: _Waiting) -> None:
        box = self._outbox[session.id]
        if len(box) >= commands.QUEUE_MAX:
            await self._post(await self._lane_copy(commands.queue_full, session, len(box)))
            return
        box.append(_Queued(text, self._clock()))
        if waiting.held:
            self._asked = ("hold", session.id, self._clock())
            await self._post(
                await self._lane_copy(commands.held_joined, session, len(box), digits=not self._prompt_showing())
            )
        else:
            await self._post(await self._lane_copy(commands.queued, session))

    async def _keep_waiting(self, session: Session, box: list[str], exc: Exception) -> None:
        """One more try failed because of the user: says so once, reminds once, then waits a moment."""
        now = self._clock()
        held = isinstance(exc, DraftHeld)
        waiting = self._waiting.setdefault(session.id, _Waiting(since=now))
        expired = sum(1 for item in box if now - item.at >= commands.QUEUE_TTL_SECONDS)
        if expired:
            del box[:expired]
            if not box:
                self._waiting.pop(session.id, None)
            await self._post(await self._lane_copy(commands.queue_expired, session, expired))
            if not box:
                return
        text = box[0] if box else ""
        if held and not waiting.held:
            waiting.held, waiting.since, waiting.told, waiting.reminded = True, now, True, False
            self._asked = ("hold", session.id, now)
            await self._post(await self._lane_copy(commands.held, session, digits=not self._prompt_showing()))
        elif not waiting.told:
            waiting.told = True
            await self._post(await self._lane_copy(commands.queued, session))
        elif not waiting.reminded and not waiting.held and now - waiting.since >= commands.QUEUE_NOTICE_SECONDS:
            waiting.reminded = True
            await self._post(await self._lane_copy(commands.still_queued, session))
        elif not waiting.reminded and waiting.held and now - waiting.since >= commands.HOLD_REMIND_SECONDS:
            waiting.reminded = True
            self._asked = ("hold", session.id, now)
            await self._post(await self._lane_copy(commands.hold_reminder, session, text, digits=not self._prompt_showing()))
        await asyncio.sleep(DEFER_POLL_SECONDS)

    def _unsent_count(self, session_id: str) -> int:
        """Messages in that session's queue that were not started: the one being typed is past dropping."""
        with self._typing_lock:
            return len(self._outbox.get(session_id) or ()) - (1 if session_id in self._typing else 0)

    def _pick_unsent(self, name: str | None, word: str, *, held_only: bool) -> list[str]:
        """The sessions `@gator/cancel` or `@gator/send-anyway` acts on. A name picks one; with none given, one session with
        messages waiting is it, and several are asked about, never all acted on. `cancel` also covers the messages
        queued for other agents, which are named by their handle."""
        pending = [
            sid
            for sid in list(self._outbox)
            if self._unsent_count(sid) > 0 and (not held_only or (self._waiting.get(sid) and self._waiting[sid].held))
        ]
        queued = {} if held_only else {q.session_id: q.peer.spaceless for q in self._queued.values() if not q.typing}
        if name:
            session = self._service.resolve(name)
            if session is not None and session.id in pending:
                return [session.id]
            named = [sid for sid, handle in queued.items() if handle.casefold() == name.casefold()]
            if len(named) > 1:
                self._ask_unsent(word, named, queued)
            if named:
                return named
            if session is None:
                raise Refusal(commands.session_not_found(name))
            raise Refusal(commands.nothing_waiting())
        pending += list(queued)
        if len(pending) <= 1:
            return pending
        self._ask_unsent(word, pending, queued)

    def _ask_unsent(self, word: str, session_ids: list[str], queued: dict[str, str]) -> NoReturn:
        """A numbered choice that keeps the session behind each number, since two agents can share a name."""
        shorts = {**queued, **{s.id: s.short for s in self._service.list()}}
        names = [shorts.get(sid, sid) for sid in session_ids]
        shown = session_ids[: commands.CHOICES_SHOWN]
        previews = None
        if len({name.casefold() for name in names}) < len(names):
            previews = [_preview(self._queued[sid].text if sid in queued else self._outbox[sid][-1]) for sid in shown]
        digits = not self._prompt_showing()
        # With shared names and no digits on offer, nothing was numbered for a later bare number to mean.
        self._asked = None if previews and not digits else (word, shown, self._clock())
        raise Refusal(
            commands.which_waiting(
                word, names[: commands.CHOICES_SHOWN], digits=digits, previews=previews, bare=self._window.is_open()
            )
        )

    async def _cancel_queued(self, session_ids: list[str]) -> None:
        """`@gator/cancel` drops what is waiting to be typed in those sessions, or queued for those agents. A message
        already being typed is past dropping."""
        dropped, only_held = 0, True
        for session_id in session_ids:
            queued = self._queued.get(session_id)
            if queued is not None:
                if not queued.typing:
                    del self._queued[session_id]
                    dropped, only_held = dropped + 1, False
                    await self._audit_refusal(queued.peer.name, "cancelled", "Cancelled from chat.", queued.text)
                continue
            box = self._outbox.get(session_id)
            if box is None:
                continue
            with self._typing_lock:
                keep = 1 if session_id in self._typing else 0
                count = len(box) - keep
                if count <= 0:
                    continue
                del box[keep:]
                if not keep:
                    self._outbox.pop(session_id, None)
                    task = self._drains.pop(session_id, None)
                    if task is not None:
                        task.cancel()
            waiting = self._waiting.pop(session_id, None) if not keep else self._waiting.get(session_id)
            dropped += count
            only_held = only_held and waiting is not None and waiting.held
        self._asked = None
        await self._post(commands.dropped(dropped, held=only_held) if dropped else commands.nothing_waiting())

    async def _send_anyway(self, session_ids: list[str]) -> None:
        """`@gator/send-anyway`: the messages held for a draft in those sessions go in after it. Each is still checked
        for a keystroke at the moment it is pasted."""
        released = 0
        for session_id in session_ids:
            waiting, box = self._waiting.get(session_id), self._outbox.get(session_id)
            if waiting is not None and waiting.held and box:
                waiting.forced = len(box)
                released += 1
        self._asked = None
        if not released:
            await self._post(commands.nothing_waiting())

    def _note(self, text: str) -> None:
        self._activity.append((self._clock(), text))

    async def overview(self) -> dict:
        """What the AI Gator window shows beside the switch: sessions that need the user, lanes that could not be
        woken, messages held for a draft, and the last few things done. Only a short preview of a held message."""
        now = self._clock()
        sessions = {s.id: s for s in [*self._service.list(), *self._watched_waiting()]}
        named = []
        needs = []
        for s in sessions.values():
            if s.waiting and s.prompt is not None:
                needs.append({"id": s.id, "short": s.short, "project": s.project.name, "waited": max(0, int(now - self._since(s)))})
                named.append((needs[-1], s))
        failed = []
        for s in self._service.list():
            if s.state == commands.FAILED:
                failed.append({"id": s.id, "short": s.short, "project": s.project.name})
                named.append((failed[-1], s))
        held = []
        for session_id, waiting in list(self._waiting.items()):
            box = self._outbox.get(session_id)
            if not (waiting.held and box and self._unsent_count(session_id) > 0):
                continue
            session = sessions.get(session_id) or self._tracked(session_id)
            held.append(
                {
                    "session_id": session_id,
                    "short": session.short if session else "",
                    "project": session.project.name if session else "",
                    "preview": _preview(box[0]),
                }
            )
            if session:
                named.append((held[-1], session))
        activity = [{"at": at, "text": text} for at, text in reversed(self._activity)]
        # Names are read last: reading a title gives the loop a turn, and the lists above must not move under it.
        for item, session in named:
            item["name"] = await self._window_name(session)
        return {"needs_you": needs, "failed": failed, "held": held, "activity": activity}

    async def resolve_held(self, action: str, session_id: str) -> bool:
        """The window's Send anyway and Drop: the same code as `@gator/send-anyway` and `@gator/cancel`. False when
        nothing is held for that session."""
        waiting = self._waiting.get(session_id)
        if waiting is None or not waiting.held or self._unsent_count(session_id) <= 0:
            return False
        await (self._send_anyway if action == "send-anyway" else self._cancel_queued)([session_id])
        return True

    def _prompt_showing(self) -> bool:
        return any(s.waiting and s.prompt is not None for s in [*self._service.list(), *self._watched_waiting()])

    def _answers_a_prompt(self, word: str) -> bool:
        """True when `word` is an answer to a prompt that is showing, so it is not a pick from a list."""
        return any(
            s.waiting and s.prompt is not None and isinstance(prompts.resolve(s.prompt, word), prompts.Answer)
            for s in [*self._service.list(), *self._watched_waiting()]
        )

    async def _answer_asked(self, text: str) -> bool:
        """A bare 1 or 2 answers the question Gator asked last, only while that question is live and no session
        is showing a prompt. Anything else, and a number with nothing asked, is an ordinary message and ends the
        question."""
        asked, digit = self._asked, text.strip().rstrip(".")
        if asked is None:
            return False
        live_for = commands.HOLD_REMIND_SECONDS if asked[0] in ("hold", "unknown-mode") else ASKED_SECONDS
        if digit not in ("1", "2") or self._clock() - asked[2] > live_for:
            self._asked = None
            return False
        if self._prompt_showing():
            await self._post(commands.two_questions())
            return True
        kind, data, _ = asked
        self._asked = None
        if kind == "unknown-mode":
            peer, waiting_text, project, self._sent_at = data
            if digit == "1":
                await self._send_unknown_mode(peer, waiting_text, project)
            else:
                await self._post(commands.mode_not_sent(peer.name))
            return True
        if kind == "hold":
            box = self._outbox.get(data)
            waiting = self._waiting.get(data)
            if not box or waiting is None or not waiting.held:
                return False
            await (self._send_anyway([data]) if digit == "1" else self._cancel_queued([data]))
            return True
        picks = data if isinstance(data, list) else []
        pick = picks[int(digit) - 1] if int(digit) <= len(picks) else ""
        if not pick:
            return False
        if kind in ("cancel", "send-anyway"):
            # A pick typed since the question says so: its number must not reach an agent as a message.
            await (self._cancel_queued if kind == "cancel" else self._send_anyway)([pick])
            return True
        session = self._service.resolve(pick)
        if session is None or kind != "stop":
            return False
        await self._service.stop(session.id)
        return True

    async def _send_one(
        self, session: Session, text: str, proceed: Callable[[], bool], box: list[str], force: bool = False
    ) -> None:
        """Marks the session while its message is being typed: once typing has begun it finishes even if the
        task is cancelled, so that message is not one of the unsent. A message that `@gator/cancel` or a switch-off took
        out of the queue is never started."""

        def typing_begins() -> bool:
            with self._typing_lock:
                go = proceed() and self._outbox.get(session.id) is box
                if go:
                    self._typing.add(session.id)
            return go

        try:
            await self._service.send(session.id, text, typing_begins, **({"force": True} if force else {}))
        finally:
            self._typing.discard(session.id)

    async def _drain(self, session: Session, box: list[str], proceed: Callable[[], bool]) -> None:
        try:
            while box:
                text = box[0]
                if session.stopping:
                    if self._waiting.get(session.id):
                        self._abandon(len(box))
                    box.clear()
                    return
                if not proceed():
                    self._abandon(len(box))
                    box.clear()
                    return
                waiting = self._waiting.get(session.id)
                if waiting is not None and waiting.fresh:
                    waiting.fresh = False
                    await asyncio.sleep(DEFER_POLL_SECONDS)
                    continue
                try:
                    await self._send_one(session, text, proceed, box, force=bool(waiting and waiting.forced))
                except (InUse, DraftHeld) as exc:
                    await self._keep_waiting(session, box, exc)
                    continue
                except NotSubmitted:
                    self._waiting.pop(session.id, None)
                    await self._post(await self._lane_copy(commands.typed_not_sent, session))
                except Aborted:
                    if not session.stopping:
                        self._abandon(len(box))
                    box.clear()
                    return
                except Asleep:
                    try:
                        await self._start_wake(session, text)
                    except Refusal as exc:
                        await self._post(str(exc))
                        await self._drop_queued(session, box)
                        return
                except Refusal as exc:
                    await self._post(str(exc))
                except RemoteError as exc:
                    if not session.stopping:
                        await self._post(
                            await self._lane_copy(commands.send_failed, session, str(exc), permanent=exc.permanent)
                        )
                except Exception:
                    _log.warning("Remote send to %s failed", session.short, exc_info=True)
                    await self._post(await self._lane_copy(commands.send_failed, session, "It could not be typed."))
                else:
                    box.pop(0)
                    self._state.clear_prompt_messages(self._channel.name, session.id)
                    self._note(f"Sent '{_preview(text)}' to {session.project.name}")
                    if waiting is not None:
                        await self._sent_after_waiting(session, waiting)
                    continue
                box.pop(0)
        finally:
            if self._outbox.get(session.id) is box:
                del self._outbox[session.id]
            if self._drains.get(session.id) is asyncio.current_task():
                del self._drains[session.id]
                self._waiting.pop(session.id, None)

    async def _sent_after_waiting(self, session: Session, waiting: _Waiting) -> None:
        """Said only once the message is typed and submitted."""
        after_draft = waiting.forced > 0
        waiting.forced = max(0, waiting.forced - 1)
        waiting.held, waiting.told, waiting.reminded = False, False, False
        waiting.since = self._clock()
        if session.id not in self._turns:
            self._begin(session)
        await self._post(await self._lane_copy(commands.sent_after_draft if after_draft else commands.sent_after_wait, session))

    async def _answer(
        self,
        session: Session,
        text: str,
        sent_at: float = 0.0,
        *,
        interrupt: bool = False,
        free_text: bool = False,
        expect: prompts.Prompt | None = None,
    ) -> None:
        """A reply to a session that is showing a permission or a question: typed as that answer, or
        not typed at all, and said so. `interrupt` cancels the prompt with Escape instead."""
        short, project, prefix = session.short, session.project.name, await self._prefix(session)
        try:
            result = await self._service.answer_session(
                session, text, sent_at, interrupt=interrupt, free_text=free_text, expect=expect
            )
        except PromptRefused as exc:
            raise Refusal(
                prompts.waiting_message(short, project, exc.prompt, refused=exc.reason, prefix=prefix)
            ) from exc
        except PromptGone as exc:
            self._state.clear_prompt_messages(self._channel.name, session.id)
            raise Refusal(prompts.confirmation(short, project, prompts.ALREADY_ANSWERED, prefix=prefix)) from exc
        self._state.clear_prompt_messages(self._channel.name, session.id)
        self._note(f"Answered a prompt for {await self._window_name(session)}")
        if session.id in self._app:
            self._answered[session.pty_id] = session.last_event_at
        elif not result.ends_turn and session.kind != ADOPTED:
            self._begin(session)
        await self._post(prompts.confirmation(short, project, result.done, prefix=prefix))
        await self._notify_waiting()

    async def _answer_quoted(self, command: commands.Command) -> None:
        """The reply to one prompt message goes to that message's session, and only while that prompt is the
        one the session is showing. Otherwise nothing is typed and the user is told it was already answered."""
        await self._answer(await self._quoted_session(command), command.text, free_text=True)

    async def _interrupt(self, command: commands.Command) -> None:
        """`esc`: cancels the prompt a session is showing and keeps the session. A quote-reply names its prompt;
        otherwise the one waiting session, or the one named."""
        if command.reply_to:
            await self._answer(await self._quoted_session(command), "", interrupt=True)
            return
        waiting = [
            s
            for s in [*self._service.list(), *self._service.watched(ADOPTED), *self._app.values()]
            if s.waiting and s.prompt is not None
        ]
        if command.name:
            waiting = [s for s in waiting if command.name in (s.short.lower(), s.name.lower())]
        if not waiting:
            raise Refusal(commands.nothing_to_cancel())
        if len(waiting) > 1:
            raise Refusal(commands.which_to_cancel([s.short for s in waiting]))
        await self._answer(waiting[0], "", command.sent_at, interrupt=True)

    async def _quoted_session(self, command: commands.Command) -> Session:
        found = self._state.find_prompt_message(self._channel.name, command.reply_to or "", self._clock())
        record, is_open = found if found else ({}, False)
        session = self._tracked(record.get("session_id", ""))
        if session is None:
            raise Refusal(commands.system_reply(prompts.ALREADY_ANSWERED, []))
        shown = session.prompt
        if not (is_open and session.waiting and shown is not None and shown.id == record["prompt_id"]):
            raise Refusal(
                prompts.confirmation(
                    session.short, session.project.name, prompts.ALREADY_ANSWERED, prefix=await self._prefix(session)
                )
            )
        return session

    async def _title(self, session: Session) -> str:
        """The title of the session behind one of Remote's own lanes or a terminal in the app, or "" (no title,
        no way to look, or another agent, which is shown under its own name)."""
        if self._titles is None or (session.kind == ADOPTED and session.id not in self._app):
            return ""
        return await self._titles.of(session)

    async def _window_name(self, session: Session) -> str:
        """What the AI Gator window calls a session. Short ids are for typing in chat."""
        if session.kind == ADOPTED and session.id not in self._app:
            name = "" if session.name == session.vendor_session_id else session.name
        else:
            name = ""
            if session.id in self._app and self._peers is not None:
                name = await self._peers.name_of(session.pty_id)
            name = name or await self._title(session)
        return commands.peer_label(name or session.project.name)

    async def _prefix(self, session: Session) -> str:
        """The label of a prompt message: Remote's own sessions use the session's title when it has one and
        the default otherwise, another agent its name, a terminal Remote did not start its project (or its
        title)."""
        if session.id in self._app:
            return commands.agent_prefix(session.project.name, title=await self._title(session))
        if session.kind == ADOPTED:
            return commands.peer_prefix(session.name, session.project.name)
        title = await self._title(session)
        return commands.agent_prefix(session.short, session.project.name, True, title) if title else ""

    def _tracked(self, session_id: str) -> Session | None:
        """A session whose prompts can reach chat: one Remote started, one it watches, or a waiting terminal."""
        return (
            self._app.get(session_id)
            or next((s for s in self._service.list() if s.id == session_id), None)
            or next((s for s in self._service.watched(ADOPTED) if s.id == session_id), None)
        )

    def _watched_waiting(self) -> list[Session]:
        """Sessions Remote did not start that wait on a prompt chat can answer."""
        return [
            s
            for s in [*self._service.watched(ADOPTED), *self._app.values()]
            if s.waiting and s.prompt is not None and s.prompt.answerable
        ]

    async def _post_prompt(self, session: Session, prompt: prompts.Prompt) -> bool:
        """One message for this session, remembered by its message id with the prompt and an expiry. A session
        started outside chat says how long it has waited, once that is a minute or more."""
        now = self._clock()
        elapsed = now - self._since(session)
        waited = None if session.from_chat or elapsed < 60 else elapsed
        text = prompts.waiting_message(
            session.short, session.project.name, prompt, waited=waited, prefix=await self._prefix(session)
        )
        message_id = await self._try_post(text)
        if message_id is None:
            return False
        if prompt.answerable and (prompts.numbered_options(prompt) or prompt.parts):
            menu, self._menu = self._menu, None  # a number sent now answers this prompt, not an older list
            if menu is not None and menu.text and now - menu.at <= commands.PICK_SECONDS:
                await self._post(commands.pick_closed())
        # Posted but the channel gave no id: remember it as sent so it is never posted twice; no reply can route to it.
        route_id = message_id or f"{UNROUTED_PREFIX}{prompt.id}"
        try:
            self._state.record_prompt_message(
                self._channel.name, route_id, session.id, prompt.id, now + PROMPT_ROUTE_SECONDS, now
            )
        except Exception as exc:
            # The message is out; a record that could not be saved must not make the next tick post it again.
            _log.warning("Remote control could not save the record of a prompt message: %s", exc)
            self._unrecorded.add((session.id, prompt.id))
        return True

    async def _scan_terminals(self) -> None:
        """The AI Gator terminals that Remote did not start and that are waiting, as sessions kept apart from
        the service's. Their prompt is read like any other and answered through the same guards; Remote never
        starts, wakes or closes one."""
        if self._terminals is None:
            return
        try:
            skip = {s.pty_id for s in [*self._service.list(), *self._service.watched(ADOPTED)]}
            seen = await asyncio.to_thread(self._terminals.waiting, skip)
        except Exception as exc:
            _log.warning("Remote control could not look at the terminals: %s", exc)
            return
        found: dict[str, Session] = {}
        for item in seen:
            if item.state_at <= self._answered.get(item.pty_id, float("-inf")):
                continue
            session_id = f"app:{item.pty_id}"
            found[session_id] = self._app.get(session_id) or Session(
                id=session_id,
                pty_id=item.pty_id,
                project=item.project,
                short=item.project.name,
                vendor_session_id=None,
                created_at=item.prompt.at,
                last_activity=item.prompt.at,
                from_chat=False,
                kind=ADOPTED,
            )
            session = found[session_id]
            if session.prompt is None or session.prompt.id != item.prompt.id:
                session.prompt, session.waiting = item.prompt, True
                session.prompt_seen_at = self._clock()
                session.last_event_at, session.last_activity = item.state_at, item.prompt.at
        self._app = found

    async def _notify_waiting(self) -> None:
        """Posts a message for each waiting session that is due one and has a place, and names the rest once."""
        sessions = [*self._service.list(), *self._service.watched(ADOPTED), *self._app.values()]
        showing = {(s.id, s.prompt.id) for s in sessions if s.waiting and s.prompt is not None}
        for record in self._state.prompt_messages(self._channel.name):
            if (record["session_id"], record["prompt_id"]) not in showing:
                self._state.clear_prompt_messages(self._channel.name, record["session_id"])
        self._unrecorded &= showing
        posted = {(m["session_id"], m["prompt_id"]) for m in self._state.prompt_messages(self._channel.name)}
        posted |= self._unrecorded
        now = self._clock()
        self._unsent = {k: at for k, at in self._unsent.items() if k in showing and now - at < RETRY_POST_SECONDS}
        due = needs_you.plan(
            [s for s in sessions if (s.id, s.prompt.id if s.prompt else "") not in self._unsent],
            posted,
            self._since,
        )
        for session in due.send:
            if not await self._post_prompt(session, session.prompt):
                self._unsent[(session.id, session.prompt.id)] = now
        rest = {(s.id, s.prompt.id) for s in due.rest}
        if rest - self._summarized:
            now = self._clock()
            await self._post(prompts.more_waiting([(s.short, now - self._since(s)) for s in due.rest]))
        self._summarized = rest

    async def _route_elsewhere(self, session: Session, text: str) -> bool:
        """A lane whose saved session is open in another terminal is never woken, so the message goes where the
        session is: typed into that terminal the way a message to any other agent is (only when it is idle,
        never woken, closed or suspended from here). When that terminal cannot be messaged at all, the lane is
        kept, marked failed, and the chat is told. True when the message was dealt with."""
        other = await self._service.open_elsewhere(session)
        if other is None:
            return False
        try:
            peer = await self._peers.by_pty(other) if self._peers is not None else None
        except Exception as exc:
            _log.warning("Remote control could not look up the terminal that holds %s: %s", session.short, exc)
            peer = None
        if peer is not None:
            try:
                await self._message_peer(peer, text, session.project)
                return True
            except Refusal as exc:
                cause = exc.__cause__
                if not (isinstance(cause, PeerRefused) and cause.code in NOT_MESSAGEABLE):
                    raise
        self._service.mark_opened_elsewhere(session)
        await self._post(await self._lane_copy(commands.lane_opened_elsewhere, session))
        return True

    async def _start_wake(self, session: Session, text: str) -> None:
        """Answers at once and wakes in the background: a wake takes seconds, and the polling loop
        must keep running. begin_wake refuses a second wake of the same lane and one too soon after
        a failure, so a burst of messages cannot start more than one."""
        if session.waking:
            if len(session.queued) >= commands.WAKE_QUEUE_MAX:
                await self._post(await self._lane_copy(commands.wake_queue_full, session))
                return
            session.queued.append(text)
            await self._post(await self._lane_copy(commands.still_waking, session))
            return
        self._service.begin_wake(session)
        await self._post(await self._lane_copy(commands.waking, session))
        task = asyncio.create_task(self._wake(session, text, self._proceed()))
        self._service.attach_wake(session, task)
        self._wakes.add(task)
        task.add_done_callback(self._wakes.discard)

    async def _wake(self, session: Session, text: str, proceed: Callable[[], bool]) -> None:
        try:
            await self._service.wake(session, text, proceed=proceed)
        except Aborted:
            if not session.stopping:
                self._abandon(1 + len(session.queued))
            session.queued.clear()
            return
        except Elsewhere:
            queued, session.queued = session.queued[:], []
            await self._after_elsewhere(session, text, queued)
        except RemoteError as exc:
            if not session.stopping:
                await self._post(await self._lane_copy(commands.wake_failed, session, str(exc), permanent=exc.permanent))
            await self._drop_queued(session, session.queued)
        except Exception:
            _log.warning("Remote wake of %s failed", session.short, exc_info=True)
            if not session.stopping:
                await self._post(await self._lane_copy(commands.wake_failed, session))
            await self._drop_queued(session, session.queued)
        else:
            self._begin(session)
            queued, session.queued = session.queued[:], []
            for later in queued:
                self._enqueue(session, later)

    async def _drop_queued(self, session: Session, queued: list[str]) -> None:
        count, queued[:] = len(queued), []
        if count and not session.stopping:
            await self._post(await self._lane_copy(commands.queued_not_sent, session, count))

    async def _after_elsewhere(self, session: Session, text: str, queued: list[str]) -> None:
        """The session was opened in another terminal while it was waking, so the message that woke it and
        the ones queued behind it are routed there. They go as one: an agent owes one reply at a time, so
        sent one by one all but two would be refused."""
        if session.stopping:
            return
        try:
            if await self._route_elsewhere(session, BURST_SEPARATOR.join([text, *queued])):
                if session.state == commands.FAILED:
                    await self._drop_queued(session, queued)
                return
        except Refusal as exc:
            await self._post(str(exc))
        except RemoteError as exc:
            await self._post(await self._lane_copy(commands.send_failed, session, str(exc), permanent=exc.permanent))
        else:
            await self._post(
                await self._lane_copy(commands.wake_failed, session, "The session changed while it was waking.")
            )
        await self._drop_queued(session, queued)

    def _begin(self, session: Session) -> None:
        now = self._clock()
        self._turns[session.id] = _Turn(started=now, last_note=now)

    def _peer_ref(self, session: Session) -> str:
        """What to type after `@gator/` to reach a watched agent: its name with the spaces left out. A name that
        is a command word (or one of this chat's session names) would run that command, so it has none: the
        reply says to quote-reply instead."""
        ref = "".join(session.name.split()).replace("/", "-")
        return "" if ref.casefold() in self._reserved() else ref

    async def _on_peer_event(self, event: Event) -> None:
        """What another agent answered to a message sent from chat, or that it closed before answering."""
        session = event.session
        project = session.project.name
        keep = session.prompt.id if event.kind == "input-required" and session.prompt is not None else ""
        self._state.clear_prompt_messages(self._channel.name, session.id, keep)
        if event.kind == "input-required":
            if self.live:
                await self._notify_waiting()
        elif event.kind == "completed":
            waiting = commands.asks_a_question(event.text)
            session.waiting = waiting
            ref = self._peer_ref(session)
            parts = commands.peer_result(session.name, project, event.text, waiting, ref)
            vendor_id = session.vendor_session_id or ""
            target = self._target
            if target is not None and vendor_id and target.session_id == vendor_id:
                now = self._clock()
                if now - target.last_reply >= commands.PEER_QUIET_SECONDS:
                    parts[-1] = f"{parts[-1]}\n\n{commands.summon_still_with(target.name)}"
                target.last_reply = now
            await self._post_all(parts, vendor_id)
        elif event.kind == "detached" and event.text:
            await self._post(commands.peer_exited(session.name, project))

    async def _on_event(self, event: Event) -> None:
        if event.session.kind == ADOPTED:
            await self._on_peer_event(event)
            return
        session = event.session
        turn = self._turns.pop(session.id, None)
        if not self.live:
            return
        short = session.short
        several = self._several(session)
        project = session.project.name
        keep = session.prompt.id if event.kind == "input-required" and session.prompt is not None else ""
        self._state.clear_prompt_messages(self._channel.name, session.id, keep)
        title = await self._title(session)
        if event.kind in ("completed", "input-required"):
            self._window.extend()
        if event.kind == "input-required" and session.prompt is not None:
            await self._notify_waiting()
        elif event.kind in ("completed", "input-required"):
            waiting = event.kind == "input-required" or commands.asks_a_question(event.text)
            session.waiting = waiting
            if waiting:
                headline = WAITING_HEADLINE
            elif turn is None:
                headline = "Done."
            elif not turn.acked:
                headline = ""
            else:
                headline = commands.done_headline(self._clock() - turn.started)
            await self._post_all(
                commands.agent_result(
                    AGENT_LABEL,
                    short,
                    headline,
                    event.text,
                    waiting,
                    several,
                    project=project,
                    prefix=commands.agent_prefix(short, project, several, title) if title else None,
                )
            )
        elif event.kind == "failed":
            await self._post(
                commands.with_title(commands.agent_exited(short, project=project, several=several), short, project, several, title)
            )
        elif event.kind == "canceled":
            await self._post(
                commands.with_title(commands.agent_stopped(short, project=project, several=several), short, project, several, title)
            )
        elif event.kind == "lost":
            await self._post(
                commands.with_title(commands.lane_lost(short, project=project, several=several), short, project, several, title)
            )
        elif event.kind == "replaced":
            await self._post(
                commands.with_title(commands.lane_replaced(short, project=project, several=several), short, project, several, title)
            )
        elif event.kind == "duplicate":
            await self._post(
                commands.with_title(commands.duplicate_lane(short, project=project, several=several), short, project, several, title)
            )
        else:
            await self._post(
                commands.with_title(
                    commands.working_ack(short, event.kind, project=project, several=several), short, project, several, title
                )
            )

    async def _lane_copy(self, build, session: Session, *args, **kwargs) -> str:
        """A message about one of Remote's own lanes, under the session's title when it has one."""
        short, project, several = session.short, session.project.name, self._several(session)
        text = build(short, *args, project=project, several=several, **kwargs)
        return commands.with_title(text, short, project, several, await self._title(session))

    def _several(self, session: Session) -> bool:
        return self._service.several(session)

    async def _report_progress(self) -> None:
        """A turn that outlives ACK_DELAY_SECONDS gets one 'Working on it', then 'Still working' every
        PROGRESS_SECONDS. A turn that finishes first never gets either, so a quick answer is one message. These notes
        do not restart the chat's quiet period: a stuck turn must not keep the chat open for good."""
        now = self._clock()
        live = {s.id: s for s in self._service.list()}
        for session_id, turn in list(self._turns.items()):
            session = live.get(session_id)
            if session is None:
                self._turns.pop(session_id, None)
            elif not turn.acked and now - turn.started >= commands.ACK_DELAY_SECONDS:
                turn.acked, turn.last_note = True, now
                branch = await asyncio.to_thread(self._branch_of, session.project.repo_path)
                several = len(live) > 1
                await self._post(
                    commands.with_title(
                        commands.working(session.short, branch, several, project=session.project.name),
                        session.short,
                        session.project.name,
                        several,
                        await self._title(session),
                    ),
                    keeps_open=False,
                )
            elif turn.acked and now - turn.last_note >= commands.PROGRESS_SECONDS:
                turn.last_note = now
                several = len(live) > 1
                await self._post(
                    commands.with_title(
                        commands.progress(
                            session.short,
                            now - turn.started,
                            await self._service.last_step(session),
                            project=session.project.name,
                            several=several,
                        ),
                        session.short,
                        session.project.name,
                        several,
                        await self._title(session),
                    ),
                    keeps_open=False,
                )

    async def tick(self) -> None:
        self._sync_guard()
        await self.report_queued_after_switch_off()
        if self.live and (count := self._guard.dropped_to_announce()):
            await self._post(commands.slow_down(self._guard.wait_seconds(), count))
        if self._master.active():
            self._not_armed_noticed = None
        await self._say_abandoned()
        if self._master.expired():
            await self._expire()
        elif self.live:
            await self._warn_if_due()
        if self.live:
            if self._anyone_waiting():
                self._window.hold()
            await self._close_if_expired()
        await self._service.tick()
        if self.live:
            await self._report_progress()
            await self._check_target()
            await self._say_ended()
            await self._scan_terminals()
            await self._notify_waiting()
            await self._tend_queued()
        else:
            self._app = {}
            self._restart_said = False
            await self._notify_queued_peers_dropped()
            self._drop_target()

    @property
    def deadline_pending(self) -> bool:
        """The window has closed and this channel's sessions have not been stopped for it yet."""
        return self._unhandled_deadline() is not None

    def _unhandled_deadline(self) -> float | None:
        record = self._master.record()
        if record is None or not self._master.expired():
            return None
        if self._state.channel_value(self._channel.name, "expiry_handled") == record["deadline"]:
            return None
        return record["deadline"]

    async def _stop_at_deadline(self) -> list[Session] | None:
        """Stops every session the way `stopall` does. A session that will not stop is retried on
        the next tick, so the caller only goes on once none are left. The sessions it stopped when the
        stop finished for a window that is still closed, else None."""
        deadline = self._unhandled_deadline()
        if deadline is None:
            return None
        stopped, failed = await self._service.stop_all()
        if failed:
            if self._stop_failure_logged != deadline:
                self._stop_failure_logged = deadline
                _log.warning("Remote control expired but %s would not stop; retrying", ", ".join(s.short for s in failed))
            return None
        self._state.set_channel_value(self._channel.name, "expiry_handled", deadline)
        if self._master.active():
            return None
        self._guard.stop_all()
        self._window.close()
        return stopped

    async def stop_after_deadline(self) -> None:
        """A channel whose switch is off still stops its sessions at the deadline, and says nothing."""
        await self._stop_at_deadline()

    async def _expire(self) -> None:
        had_away = self._state.away() is not None
        stopped = await self._stop_at_deadline()
        if stopped is not None:
            asleep, waiting = _left_behind(stopped)
            await self._post(
                commands.timed_out(
                    master_window.ARM_SECONDS, asleep=asleep, waiting=waiting, back=self._drop_target(), away=had_away
                ),
                keeps_open=False,
            )

    async def _warn_if_due(self) -> None:
        record = self._master.record()
        if record is None:
            return
        deadline = record["deadline"]
        channel = self._channel.name
        if self._master.remaining() > master_window.WARN_SECONDS:
            return
        if self._state.channel_value(channel, "warned") == deadline:
            return
        self._state.set_channel_value(channel, "warned", deadline)
        await self._post(commands.turns_off_soon(master_window.WARN_SECONDS), keeps_open=False)
