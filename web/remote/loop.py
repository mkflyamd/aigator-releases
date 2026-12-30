"""Background loop for remote control: ticks sessions every few seconds, polls each channel's
self-chat on a slower cadence. Teams and Slack run side by side, each with its own state,
guard, session list and switch (`teams_remote_control_enabled`, `slack_remote_control_enabled`),
read fresh each cycle."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from config import load_config
from remote import commands, settings
from remote.awake import KeepAwake
from remote.bystanders import LocalTerminalWatch
from remote.guard import Guard, NotifyLimiter
from remote.peers import PeerDirectory, WakeGateway
from remote.master import Master
from remote.owner import ChannelOwner
from remote import runner as runner_module
from remote.runner import NotifyOutcome, RemoteRunner
from remote.service import RemoteError, RemoteService
from remote.session_host import LocalPtyHost, Project
from remote.slack_channel import SlackSelfDM
from remote.state import State, shared
from remote.titles import SessionTitles
from remote.teams_channel import TeamsSelfChat

_log = logging.getLogger(__name__)

STEP_SECONDS = 3.0
POLL_SECONDS = 10.0
SLEEP_GAP_SECONDS = 120.0


def teams_switch_on() -> bool:
    return bool(load_config().get("teams_remote_control_enabled"))


def slack_switch_on() -> bool:
    return bool(load_config().get("slack_remote_control_enabled"))


def default_project() -> Project | None:
    """The Settings project, else the active one. A Settings project that no longer exists is
    refused outright; it never falls back to another project."""
    from skills.code_agent import projects

    chosen = load_config().get(settings.DEFAULT_PROJECT_KEY)
    name = chosen or projects.get_active_project()
    meta = projects.get_project(name) if name else None
    if not meta or not meta.get("repo_path"):
        if chosen:
            raise RemoteError(f'The default project "{chosen}" no longer exists. Choose another in Settings, then resend.')
        return None
    return Project(id=meta["name"], name=meta["name"], repo_path=meta["repo_path"])


class RemoteLoop:
    def __init__(
        self,
        runner: RemoteRunner,
        enabled: Callable[[], bool],
        clock: Callable[[], float] = time.time,
        poll_every: float = POLL_SECONDS,
        owner: ChannelOwner | None = None,
    ):
        self._runner = runner
        self._owner = owner
        self._enabled = enabled
        self._clock = clock
        self._poll_every = poll_every
        self._last_poll: float | None = None
        self._need_online = True
        self._poll_failing = False
        self._was_live = False
        self._was_enabled = False
        self._restored = False
        self._restore_failing = False
        self._last_end: float | None = None

    @property
    def runner(self) -> RemoteRunner:
        return self._runner

    async def _restore(self) -> bool:
        """After a backend restart the sessions are still running in the PTY host. Commands wait
        until they are known, or a plain message would start a second agent next to a live one."""
        if self._restored:
            return True
        try:
            await self._runner.restore()
        except RemoteError as exc:
            if not self._restore_failing:
                _log.warning("Remote control could not restore its sessions yet: %s", exc)
            self._restore_failing = True
            self._runner.connection_failed(exc)
            return False
        self._restore_failing = False
        self._restored = True
        return True

    async def shutdown(self) -> None:
        await self._runner.shutdown()

    async def step(self) -> None:
        """The time between one step's end and the next one's start is the loop's own pause, so a gap far above it is
        the computer having slept, not a command that took long."""
        started = self._clock()
        gap = (self._last_end, started) if self._last_end is not None and started - self._last_end > SLEEP_GAP_SECONDS else None
        try:
            await self._step(gap)
        finally:
            self._last_end = self._clock()

    async def _step(self, gap: tuple[float, float] | None) -> None:
        enabled = self._enabled()
        if enabled and self._owner is not None and not self._owner.acquire():
            return
        was_enabled, self._was_enabled = self._was_enabled, enabled
        chat_was_open = self._runner.chat_open
        self._runner.sync_enabled(enabled)
        if gap is not None:
            self._runner.note_sleep(*gap)
        if not enabled:
            if was_enabled and chat_was_open:
                await self._runner.announce_switched_off()
            await self._runner.report_queued_after_switch_off()
            if self._owner is not None and not self._runner.deadline_pending:
                self._owner.release()
            if not self._runner.window_open:
                self._was_live = False
            self._last_poll = None
            if self._runner.deadline_pending and await self._restore():
                await self._runner.stop_after_deadline()
            return
        if not await self._restore():
            return
        await self._runner.tick()
        live = self._runner.live
        if live and not self._was_live:
            self._need_online = True
            self._last_poll = None  # check the chats now, not at the next interval
        self._was_live = live
        now = self._clock()
        if self._last_poll is not None and now - self._last_poll < self._poll_every:
            return
        self._last_poll = now
        try:
            await self._runner.poll()
        except Exception as exc:
            if not self._poll_failing:
                _log.warning("Remote control poll failed: %s", exc)
            self._poll_failing = True
            self._runner.connection_failed(exc)
            return
        self._poll_failing = False
        await self._runner.connection_recovered()
        self._runner.forget_sleep()
        if self._need_online and live:
            self._need_online = False
            await self._runner.announce_online()


def _build_loop(channel, state: State, enabled: Callable[[], bool]) -> RemoteLoop:
    service = RemoteService(
        LocalPtyHost(channel.name),
        default_project=default_project,
        idle_seconds=settings.idle_seconds,
        channel=channel.name,
        state=state,
    )
    runner = RemoteRunner(
        channel,
        service,
        Guard(),
        state,
        stale_seconds=settings.stale_seconds,
        master=Master(state),
        first_prompt_hint=commands.BREVITY_HINT,
        peers=PeerDirectory(WakeGateway(), settings.peer_messages_per_hour),
        terminals=LocalTerminalWatch(),
        titles=SessionTitles(),
    )
    return RemoteLoop(runner, enabled, owner=ChannelOwner(channel.name))


def build_loops(state: State | None = None) -> list[RemoteLoop]:
    state = state or shared()
    return [
        _build_loop(TeamsSelfChat(state=state), state, teams_switch_on),
        _build_loop(SlackSelfDM(state=state), state, slack_switch_on),
    ]


async def _run_channel(loop: RemoteLoop) -> None:
    """One task per channel: a command that waits on its agent holds only its own channel."""
    try:
        while True:
            await asyncio.sleep(STEP_SECONDS)
            try:
                await loop.step()
                _sync_awake()
            except Exception:
                _log.warning("Remote control step failed", exc_info=True)
    finally:
        _awake.want(False)
        await asyncio.shield(loop.shutdown())


_running: list[RemoteLoop] = []
_awake = KeepAwake()


def _sync_awake() -> None:
    _awake.want(any(loop.runner.live for loop in _running))


async def overview() -> dict:
    """What the window shows beside the switch, across both channels."""
    merged = {"needs_you": [], "failed": [], "held": [], "activity": []}
    for loop in list(_running):
        for key, items in (await loop.runner.overview()).items():
            merged[key].extend(items)
    merged["activity"] = sorted(merged["activity"], key=lambda item: item["at"], reverse=True)[: runner_module.ACTIVITY_SHOWN]
    return {**merged, "keep_awake_held": _awake.held}


async def resolve_held(action: str, session_id: str) -> bool:
    for loop in _running:
        if await loop.runner.resolve_held(action, session_id):
            return True
    return False


def lookup_project_name(project_id: str) -> str | None:
    """Blocking. The name of the project with this id, from the same place `default_project` takes its name."""
    from skills.code_agent import projects

    meta = projects.get_project(project_id)
    return str(meta["name"]) if meta and meta.get("name") else None


@dataclass(frozen=True)
class NotifyResult:
    """How one `notify_chat` call ended. `channels` has one outcome word per chat; the call succeeded when at least
    one chat posted it."""

    ok: bool
    status: str
    reason: str = ""
    channels: dict = field(default_factory=dict)

    def body(self) -> dict:
        if self.ok:
            return {"status": "posted", "channels": self.channels}
        found = {"channels": self.channels} if self.channels else {}
        return {"status": self.status, "reason": self.reason, **found}


class Notifier:
    """Owns what counts once per `notify_chat` call, however many chats are live: the empty and size checks, the rate
    limit, the audit line and the hint. Then it hands the one text to every live chat. Its limiter is the only
    one: a chat's own guard would count the same call once per chat."""

    def __init__(
        self,
        runners: Callable[[], list[RemoteRunner]],
        clock: Callable[[], float] = time.time,
        project_name: Callable[[str], str | None] = lookup_project_name,
    ):
        self._runners = runners
        self._limiter = NotifyLimiter(clock)
        self._project_name = project_name

    async def notify(self, sender: dict, text: object) -> NotifyResult:
        """Never raises for a refusal or a failed post: the answer says which."""
        terminal = str(sender.get("pty_id") or "")
        runners = self._runners()
        channels = {r.channel_name: NotifyOutcome.NOT_LIVE.value for r in runners}
        if not isinstance(text, str):
            return await self._refused(sender, "invalid", commands.NOTIFY_NOT_TEXT, {}, "")
        if not text.strip():
            return await self._refused(sender, "invalid", commands.NOTIFY_EMPTY, {}, "")
        if len(text) > commands.NOTIFY_MAX_CHARS:
            return await self._refused(sender, "invalid", commands.NOTIFY_TOO_LONG, {}, text)
        live = [r for r in runners if r.live]
        if not live:
            return await self._refused(sender, "not_live", commands.NOTIFY_NOT_ON, channels, text)
        wait, stamp = self._limiter.admit(terminal)  # no await between the check and the slot: one lock, one step
        if stamp is None:
            return await self._refused(sender, "rate_limited", commands.notify_wait(wait), {}, text)
        result, redacted = NotifyResult(False, "failed", commands.NOTIFY_FAILED, channels), ""
        try:
            result, redacted = await self._post(sender, text, live, channels)
        except asyncio.CancelledError:
            # The post may already have reached a chat: it counts, and it is on the record.
            result = NotifyResult(False, "uncertain", commands.NOTIFY_UNSURE, channels)
            raise
        except Exception:
            _log.warning("Remote control could not post an agent's update", exc_info=True)
        finally:
            if result.status not in ("posted", "uncertain"):
                self._limiter.refund(terminal, stamp)
            await self._audit(sender, result, redacted or await self._redacted(text))
        return result

    async def _post(
        self, sender: dict, text: str, live: list[RemoteRunner], channels: dict
    ) -> tuple[NotifyResult, str]:
        import agent_handoff

        redact = agent_handoff.Redactor(await asyncio.to_thread(agent_handoff._configured_api_keys))
        body = redact(text)
        session_id = str(sender.get("session_id") or "")
        reaches = await asyncio.gather(*(r.reach(str(sender.get("pty_id") or ""), session_id) for r in live))
        handles = {handle for handle, _ in reaches}
        handle = handles.pop() if len(handles) == 1 else ""
        message = commands.notify_post(
            str(sender.get("name") or "another agent"), await self._label(sender), body, handle
        )
        outcomes = await asyncio.gather(*(r.notify_post(message, peer) for r, (_, peer) in zip(live, reaches)))
        for runner, outcome in zip(live, outcomes):
            channels[runner.channel_name] = outcome.value
        return self._result(channels), body

    async def _label(self, sender: dict) -> str:
        """The project's name, as every other message names it. An id that names no project, or a lookup that
        fails, is "no project": the id is not a name and is never shown."""
        project_id = str(sender.get("project_id") or "")
        try:
            name = await asyncio.to_thread(self._project_name, project_id) if project_id else None
        except Exception:
            _log.warning("Remote control could not look up the project name of an agent", exc_info=True)
            name = None
        return str(name or "no project")

    @staticmethod
    def _result(channels: dict) -> NotifyResult:
        values = set(channels.values())
        if NotifyOutcome.POSTED.value in values:
            return NotifyResult(True, "posted", "", channels)
        tried = {c: o for c, o in channels.items() if o != NotifyOutcome.NOT_LIVE.value}
        if not tried:
            return NotifyResult(False, "not_live", commands.NOTIFY_NOT_ON, channels)
        status = "uncertain" if NotifyOutcome.UNCERTAIN.value in values else "not_posted"
        named = len(tried) > 1
        reason = " ".join(commands.notify_outcome(o, c if named else "") for c, o in tried.items())
        return NotifyResult(False, status, reason, channels)

    async def _refused(self, sender: dict, status: str, reason: str, channels: dict, text: str) -> NotifyResult:
        result = NotifyResult(False, status, reason, channels)
        await self._audit(sender, result, await self._redacted(text))
        return result

    @staticmethod
    async def _redacted(text: str) -> str:
        import agent_handoff

        keys = await asyncio.to_thread(agent_handoff._configured_api_keys)
        return agent_handoff.Redactor(keys)(text[: commands.NOTIFY_MAX_CHARS * 2])

    async def _audit(self, sender: dict, result: NotifyResult, redacted: str) -> None:
        import agent_wake

        outcome = "posted" if result.ok else result.status
        try:
            await asyncio.to_thread(
                agent_wake.audit_notify, sender, outcome, result.channels, "" if result.ok else result.reason, redacted
            )
        except Exception:
            _log.warning("could not audit an agent's update", exc_info=True)


_notifier = Notifier(lambda: [loop.runner for loop in _running])


async def notify(sender: dict, text: object) -> NotifyResult:
    """An agent's update to the user's own chat, for the `notify_chat` tool."""
    return await _notifier.notify(sender, text)


async def remote_control_loop() -> None:
    loops = build_loops()
    _running[:] = loops
    await asyncio.gather(*(_run_channel(loop) for loop in loops))
