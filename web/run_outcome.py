"""How a background run ends: done, failed, needs_you or cancelled, with a short plain reason.

Failures travel as structured fields on the run's stream (run_error, stalled, exhausted),
never as wording. Refused actions are collected per run through `refused_in_run`.
"""

from __future__ import annotations

import contextvars
import json

from permissions import actions

MODEL_ERROR = "The AI model returned an error."
NO_REPLY = "The AI model sent no reply."
MODEL_DECLINED = "The AI model declined to answer."
TOOL_SETUP = "A tool is not set up correctly."
STEP_FAILED = "A step failed and the run could not carry on."
REPEATING = "It kept repeating the same step."
UNEXPECTED = "Something went wrong during the run."
CANCELLED = "It was cancelled."
APPROVAL_WAITING = "An action is waiting for your approval."
HAS_QUESTION = "It has a question for you."
REFUSED_CHANGE = "It skipped a change it can only make with you there."
REFUSED_BROWSER = "It could not use the browser without you."
REFUSED_SCHEDULE = "It could not create a schedule without you."
REFUSED_COMMAND = "It skipped a command it can only run with you there."
REFUSED_APPROVAL = "It skipped a step it can only do with you there."
APPROVAL_EXPIRED = "An approval expired, so that copy was not made."
DRAFT_EXPIRED = "A draft expired before it was sent."
ACTION_FAILED = "A copy you approved did not go through."
ACTION_UNCONFIRMED = "A copy you approved could not be confirmed."
PAGE_EXPIRED = "An approval expired, so that page change was not made."
PAGE_FAILED = "A page change you approved did not go through."
PAGE_UNCONFIRMED = "A page change you approved could not be confirmed."
CHANGE_EXPIRED = "An approval expired, so that change was not made."
CHANGE_FAILED = "A change you approved did not go through."
CHANGE_UNCONFIRMED = "A change you approved could not be confirmed."
STEPS_NOT_RUN = "The steps that were waiting did not run."

NEEDS_INPUT = "NEEDS YOUR INPUT"
_REASON_MAX = 160

_REFUSALS = {
    "irreversible_not_allowed_unattended": REFUSED_CHANGE,
    "browser_not_allowed_unattended": REFUSED_BROWSER,
    "schedule_not_allowed_unattended": REFUSED_SCHEDULE,
    "schedule_change_not_allowed_unattended": REFUSED_SCHEDULE,
}

# {call: reason} for the actions this run tried and was refused because nobody was there.
refused_in_run: contextvars.ContextVar[dict | None] = contextvars.ContextVar("refused_in_run", default=None)


class NeedsYou(RuntimeError):
    def __init__(self, message: str, reason: str, later: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.later = later  # what still needs the user once the saved actions are decided


class RunFailed(RuntimeError):
    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.run_reason = reason


def step_limit(iterations) -> str:
    return f"It stopped at the {iterations or 0}-step limit."


def short(text: str) -> str:
    return text if len(text) <= _REASON_MAX else text[: _REASON_MAX - 1] + "…"


def stream_failure(msg: dict) -> str | None:
    """The reason this chunk fails the run, or None."""
    if msg.get("run_error"):
        return msg["run_error"]
    if msg.get("exhausted"):
        return step_limit(msg.get("iterations"))
    if msg.get("stalled") and not msg.get("refusal_only"):
        return STEP_FAILED
    return None


def question_in(text: str) -> str | None:
    """The question of an answer whose first line says it needs input, else None."""
    lines = (text or "").strip().splitlines()
    if not lines:
        return None
    first = lines[0].lstrip("#>*_ ")
    if not first.upper().startswith(NEEDS_INPUT):
        return None
    return short(first[len(NEEDS_INPUT):].strip(" :*_-")) or HAS_QUESTION


def is_refusal(result) -> bool:
    """True for a tool result that only says a person was needed."""
    if not isinstance(result, dict):
        return False
    error = str(result.get("error"))
    return bool(result.get("needs_person")) or error in _REFUSALS or error == "saved_for_approval"


# Tools that write a file and have no entry in the permission table.
_FILE_WRITES = frozenset({
    "update_pptx", "update_docx", "update_excel", "edit_file", "write_file", "append_file",
    "create_pptx", "create_docx", "create_excel", "pptx_write_table_cell", "pptx_add_table_row",
    "pptx_replace_picture", "pptx_add_autoshape", "pptx_set_shape", "pptx_add_hyperlink", "pptx_apply_theme",
})
# The input that names what a change is aimed at, most specific first.
_TARGETS = ("file_path", "path", "local_path", "page_id", "issue_key", "source_item_id", "event_id",
            "contact_id", "to", "chat_id", "channel_id", "user_id", "message_id", "email", "title", "name")


def _changes_something(tool: str, inputs: dict) -> bool:
    if tool in _FILE_WRITES:
        return inputs.get("action") != "introspect_table"
    return tool in actions.BUILTIN_ACTIONS and actions.action_for_call(tool, inputs) != actions.READ


def note_tool_result(tool: str, result, inputs: dict | None = None) -> None:
    """Remember a refusal; only the same call succeeding later means the run did not need it."""
    refused = refused_in_run.get()
    if refused is None:
        return
    call = f"{tool} {json.dumps(inputs, sort_keys=True, default=str)}" if inputs else tool
    answer = result if isinstance(result, dict) else {}
    upload = answer.get("upload")
    if isinstance(upload, dict) and "confirmed" in upload:  # keyed by file: any later confirmed save clears it
        if upload["confirmed"]:
            refused.pop(f"upload {upload.get('file')}", None)
        else:
            refused[f"upload {upload.get('file')}"] = short(upload["reason"])
    # A failed change stays on the run until one aimed at the same thing works, whatever its other inputs.
    if _changes_something(tool, inputs or {}):
        target = next((str(inputs[key]) for key in _TARGETS if (inputs or {}).get(key)), tool)
        change = f"change {tool} {target}"
        # Sent back to name the file by reference: answered once the same tool saves that file for approval.
        if answer.get("pass_reference"):
            refused[f"redirect {tool} {answer.get('open_file') or ''}"] = (
                "Not changed: the file is shared, and nobody was here to approve it.")
            return
        saved = answer.get("error") == "saved_for_approval"
        if saved and answer.get("address"):  # the whole address: a same-named file elsewhere is another file
            from shared_changes import same_file

            prefix = f"redirect {tool} "
            for key in [k for k in refused if k.startswith(prefix) and same_file(k[len(prefix):], answer["address"])]:
                del refused[key]
        if saved or not answer.get("error"):
            refused.pop(change, None)
        elif not (is_refusal(answer) or answer.get("approval_required")):
            from shared_changes import wrote_something

            made = "Partly changed" if wrote_something(answer) else "Not changed"
            refused[change] = short(answer.get("not_saved") or f"{made}: {answer['error']}")
            return
    if answer.get("not_saved"):
        refused[call] = short(answer["not_saved"])
    elif answer.get("needs_person"):
        refused[call] = REFUSED_COMMAND
    elif answer.get("approval_required"):  # a card (command or file access) that reaches nobody
        refused[call] = REFUSED_APPROVAL
    elif not answer.get("error"):
        refused.pop(call, None)
    elif reason := _REFUSALS.get(str(answer["error"])):
        refused[call] = reason


def finished_word(status: str) -> str:
    return {"done": "completed", "needs_you": "needs you", "cancelled": "cancelled"}.get(status, "failed")
