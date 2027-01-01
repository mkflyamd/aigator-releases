"""Draft approval router.

All HITL draft types flow through /api/drafts/{id}/approve here.
Email, Slack, Teams, Jira, and Calendar each have an explicit branch;
there is no dynamic dispatch on model-provided type strings beyond the
safe allowlist at the bottom of the handler.

open_draft_in_outlook is email-specific but lives here alongside approve
so email.py contains only email-read/inbox/send routes.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import logging
import math
import re
import time
from functools import partial
from urllib.parse import quote
_eid = lambda mid: quote(mid, safe="")  # encode Graph resource ID for path segment

from fastapi import APIRouter, Depends, HTTPException

from security import verify_csrf
from skills._sharing import drafts as _sharing_drafts

router = APIRouter()
_log = logging.getLogger(__name__)


_REHYDRATABLE_STATUSES = ("pending", "sending", "handing_off")


async def _ensure_draft_loaded(draft_id: str) -> None:
    """Rehydrate a task-bound draft from durable storage into the live,
    claimable _pending_drafts store if it's missing from memory (issue #54)
    — a backend restart wipes skills._drafts._pending_drafts entirely, but
    a scheduled job's draft may still be sitting, unapproved, in the
    durable task_drafts table hours later. No-op (and cheap: one dict
    lookup) for the overwhelmingly common case of a draft that's either a
    plain interactive-chat draft (never durably recorded at all) or still
    present in memory (no restart happened).

    A durable "sending"/"handing_off" row (not just "pending") is also
    rehydratable: reaching this function at all means get_draft(draft_id)
    was already None in *this* process, so there is no possibility of a
    still-live claimant — a durable non-terminal status here can only mean
    a previous process instance crashed mid-delivery. That's recovered as
    retryable (durable status reset to "pending" below), mirroring this
    codebase's existing precedent for the in-memory-only case ("a draft
    left in 'sending' by a crashed process is treated as retryable... which
    is strictly better than the prior silent loss", skills/_drafts.py:16-18)
    rather than leaving it permanently stuck showing a "check back in a
    moment" message that never resolves.

    CONCURRENCY (issue #54 review, round 1): the `await` below is a real
    suspension point, unlike every other skills/_drafts.py mutation, which
    that file's own docstring notes are safe specifically *because* they
    have no `await` between check and write. Two concurrent callers could
    both observe get_draft(draft_id) is None, both suspend on the DB read,
    and — without the second check immediately below — both then
    unconditionally rehydrate, with the second call's rehydrate_draft()
    clobbering the first's already-"sending"/"handing_off" claim back to
    "pending", enabling a double-claim (double-send / double-native-draft).
    The second get_draft(draft_id) is not None check, with no `await`
    between it and rehydrate_draft's synchronous dict write, restores the
    same no-interleaving-possible guarantee the rest of the file relies on:
    whichever coroutine resumes first and passes this check wins; the
    second observes the first's write and bails.
    """
    from skills._drafts import get_draft, rehydrate_draft

    if get_draft(draft_id) is not None:
        return
    try:
        import task_drafts

        row = await task_drafts.get_for_rehydrate(draft_id)
    except Exception:
        return
    if get_draft(draft_id) is not None:  # re-check after the await -- see docstring
        return
    if row is None or row["status"] not in _REHYDRATABLE_STATUSES or row["expired"]:
        return
    rehydrate_draft(draft_id, row["draft_type"], row["params"])
    if row["status"] != "pending":
        await _sync_task_draft_status(draft_id, "pending")


async def _sync_task_draft_status(draft_id: str, status: str) -> None:
    """Best-effort mirror of a live draft-status transition into the
    durable task_drafts table (issue #54) — see task_drafts.sync_status.
    Never raises: a durability hiccup here must not block the actual
    send/claim/release the user is waiting on."""
    try:
        import task_drafts

        await task_drafts.sync_status(draft_id, status)
    except Exception:
        pass


async def _run_sync(fn, *args, **kwargs):
    """Run a synchronous function in a thread — same pattern as execute_tool in app.py.

    atlassian_mcp_jira_call and MCP client.call() use asyncio.run() internally which
    raises RuntimeError when called from a running event loop (FastAPI async
    handlers). asyncio.to_thread() gives the function its own thread with no
    running event loop, matching how the agent loop dispatches tool calls.
    """
    return await asyncio.to_thread(partial(fn, *args, **kwargs))


async def _resolve_stored_message_id(gc, params: dict) -> str:
    """Make a stored reply/forward message_id fetchable, or "" if it can't be.

    A draft created before the reply-draft fix carries a raw OWA/EWS id or a
    conversationId, which 400s on a direct /me/messages/{id}. Rather than
    telling the user "this draft expired", resolve the id to a slash-free restId
    with the shared recovery chain and rewrite params so this Approve / Open in
    Outlook request can go ahead. Returns "" when the id is genuinely gone.

    The conversationId fallback is refused here: this is the send path, and
    replying to whichever message is newest in the thread would address a
    recipient the approval card never showed. A conversationId that cannot be
    turned into a concrete message id returns "", so the caller 404s instead of
    sending to the wrong person.
    """
    from skills._m365.helpers import resolve_graph_message_id_strict

    resolved = await _run_sync(
        resolve_graph_message_id_strict,
        gc,
        params.get("message_id", ""),
        allow_conversation=False,
    )
    if resolved:
        params["message_id"] = resolved
    return resolved


def _fold_rich_edits(draft_type: str, params: dict, body: dict | None) -> None:
    from skills import _rich_text as rich

    if not body or not rich.service_for(draft_type):
        return
    edited_html = body.get("edited_html")
    if isinstance(edited_html, str):
        params["body_html"] = rich.sanitize(edited_html)
        for key in ("body", "message", "comment"):
            if key in params:
                params[key] = ""
    elif "edited_message" in body:
        params.pop("body_html", None)


def _email_fragment(params: dict, plain_key: str) -> str:
    from skills import _rich_text as rich

    markup = rich.normalize(
        body=params.get(plain_key) or "", body_html=params.get("body_html") or ""
    )
    return rich.render("email", markup).content


def _slack_text(params: dict) -> str:
    from skills import _rich_text as rich

    if params.get("body_html"):
        return rich.render("slack", params["body_html"]).content
    return params.get("message", "")


# â”€â”€ Jira helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Small, operation-specific wrappers that keep the approve handler readable
# without introducing an adapter class hierarchy.  Every helper is explicit
# about which transport it uses and enforces the no-fallback invariant.

def _jira_tab_guard(p: dict, body: dict | None) -> None:
    """Raise 409 if the approve request comes from a different tab than the draft.

    Only enforces the tab check when the draft was created with a context_id.
    Drafts without a context_id (e.g. from tests or legacy clients) are always
    approvable, but if both sides provide a context_id they must match.
    """
    draft_ctx = str(p.get("context_id", ""))
    request_ctx = str((body or {}).get("context_id", ""))
    if draft_ctx and draft_ctx != request_ctx:
        raise HTTPException(
            status_code=409,
            detail="This Jira draft belongs to a different tab. Re-draft the action.",
        )


def _jira_get_target(p: dict, body: dict | None):
    """Rehydrate and revalidate the captured JiraTarget or raise 409."""
    from skills.jira.mutations import JiraTargetResolutionError, target_from_draft
    try:
        return target_from_draft(p.get("jira_target"), str((body or {}).get("context_id", "")))
    except JiraTargetResolutionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_JIRA_EDITABLE_FIELDS = {
    "jira-comment": ("comment",),
    "jira-create": ("summary", "description"),
    "jira-update": ("summary", "description"),
}
_JIRA_EDIT_MAX_LEN = {"summary": 255, "description": 32768, "comment": 32768}


def _apply_jira_edits(draft: dict, body: dict | None) -> None:
    """Apply user edits from the approval card to the staged Jira draft.

    Only the text fields the card exposes are editable (see
    _JIRA_EDITABLE_FIELDS); target, issue, project and every other staged
    field stay exactly as drafted. Raises 400 on anything else.
    """
    edits = (body or {}).get("edited_fields")
    if edits is None:
        return
    dtype = draft["type"]
    allowed = _JIRA_EDITABLE_FIELDS.get(dtype)
    if not isinstance(edits, dict) or allowed is None:
        raise HTTPException(status_code=400, detail=f"Draft type '{dtype}' has no editable fields.")
    unknown = sorted(set(edits) - set(allowed))
    if unknown:
        raise HTTPException(status_code=400, detail=f"Field(s) not editable on this draft: {', '.join(unknown)}.")

    p = draft["params"]
    for name, raw in edits.items():
        if not isinstance(raw, str):
            raise HTTPException(status_code=400, detail=f"Edited {name} must be text.")
        text = raw.strip()
        if len(text) > _JIRA_EDIT_MAX_LEN[name]:
            raise HTTPException(status_code=400, detail=f"Edited {name} is too long.")
        if name in ("summary", "comment") and not text:
            raise HTTPException(status_code=400, detail=f"{name.capitalize()} cannot be empty.")
        if name == "summary" and "\n" in text:
            raise HTTPException(status_code=400, detail="Summary must be a single line.")

        if dtype == "jira-update":
            fields = p.get("fields")
            if not isinstance(fields, dict) or name not in fields:
                raise HTTPException(status_code=400, detail=f"This update does not change {name}.")
            if name == "description":
                if not text:
                    fields[name] = None
                else:
                    target = _jira_get_target(p, body)
                    from skills.jira.tools import _build_adf_doc
                    fields[name] = _build_adf_doc(text) if target.is_cloud else text
            else:
                fields[name] = text
        else:
            p[name] = text


# Fields the card already edits (or Jira sets itself) are never offered as repair inputs.
_REPAIR_EXCLUDED_FIELDS = {"project", "issuetype", "summary", "description"}
_REPAIR_MAX_FIELDS = 20
# Types _coerce_repair_value builds a value for without a list of choices ("" = create-meta unknown).
_REPAIR_INPUT_TYPES = {"", "string", "date", "number", "array", "user"}
_REPAIR_MAX_VALUE_LEN = 255


def _leading_json(text: str) -> dict:
    """The JSON object a 'HTTP 400: {...}' message starts with, ignoring any text after it."""
    start = text.find("{")
    if start < 0:
        return {}
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


_SCREEN_REJECTION = re.compile(r"cannot be set|not on the appropriate screen", re.I)
# Only fields that are safe to set after the ticket exists. Never `security` (a restricted ticket
# would sit visible to everyone first) or `parent` (a sub-task cannot be created without it).
_DEFERRABLE_FIELDS = {"assignee", "reporter", "priority", "labels", "components", "fixVersions",
                      "versions", "duedate", "environment"}
_DEFER_BUDGET_SECONDS = 20

_FIELD_LABELS = {
    "assignee": "Assignee", "reporter": "Reporter", "priority": "Priority", "labels": "Labels",
    "components": "Components", "fixVersions": "Fix versions", "versions": "Affects versions",
    "duedate": "Due date", "environment": "Environment", "security": "Security level",
    "parent": "Parent",
}


def _field_label(fid: str, name: str = "") -> str:
    """What the card calls a field: Jira's own name, else a small map, else a generic phrase.
    Field ids never reach the user."""
    return name or _FIELD_LABELS.get(fid) or ("a custom field" if fid.startswith("customfield_") else "a field")


def _blocked_sentence(fid: str, label: str, message: str) -> str:
    """Our plain sentence, then Jira's own words with the field id and quotes taken out."""
    said = " ".join(str(message or "").replace(fid, label).split())
    said = re.sub(r"customfield_\d+", "a custom field", said)
    said = re.sub(r"^Field\s+", "", said)
    said = re.sub(r"'([^']+)'", lambda m: m.group(1), said).replace('"', "")[:_REJECTION_LINE_MAX]
    needed = label if label.startswith("a ") else ("an " if label[:1] in "AEIOU" else "a ") + label
    return f"Jira needs {needed} that Gator can't set yet. Jira says: \"{said}\""


def _screen_restricted_fields(failure: str, sent: dict) -> list[str]:
    """Fields we sent that Jira refused only because the create screen does not carry them
    ("Field 'assignee' cannot be set. It is not on the appropriate screen, or unknown.").
    No value the user types can fix these, so they are set after the issue exists instead."""
    errors = _leading_json(failure).get("errors")
    if not isinstance(errors, dict):
        return []
    return [fid for fid, message in errors.items()
            if fid in sent and (fid in _DEFERRABLE_FIELDS or fid.startswith("customfield_"))
            and _SCREEN_REJECTION.search(str(message))]


def _field_detail(fdata: dict, fid: str) -> dict:
    allowed = []
    for v in fdata.get("allowedValues") or []:
        vid = str(v.get("id") or v.get("value") or "")
        vname = str(v.get("name") or v.get("value") or "")
        if vid and vname:
            allowed.append({"id": vid, "name": vname})
    return {
        "name": str(fdata.get("name") or fid),
        "type": str((fdata.get("schema") or {}).get("type") or ""),
        "items": str((fdata.get("schema") or {}).get("items") or ""),
        "allowed": allowed,
        "required": fdata.get("required") is True,
    }


def _create_field_details(target, project: str, issue_type: str) -> dict[str, dict]:
    """Field id -> {name, type, allowed} from create-meta for one issue type, or {} when the
    site cannot say."""
    from skills.jira.api import jira_api_for_target
    from skills.jira.field_shaping import fetch_create_fields

    raw = fetch_create_fields(lambda path: jira_api_for_target(target, "GET", path), project, issue_type)
    user_key = "accountId" if target.is_cloud else "name"
    return {fid: {**_field_detail(fdata, fid), "user_key": user_key} for fid, fdata in raw.items()}


def _find_created_issue(target, p: dict, since: float) -> dict | None:
    """The issue an earlier, uncertain create attempt already made: same project, same reporter,
    exact same summary, created after `since`. Best effort; None when the search cannot tell."""
    window = min(1440, int((time.time() - since) // 60) + 3)
    project = str(p["project"]).replace("\\", "\\\\").replace('"', '\\"')
    jql = f'project = "{project}" AND reporter = currentUser() AND created >= -{window}m ORDER BY created DESC'
    wanted = str(p.get("summary", "")).strip().casefold()
    try:
        if target.adapter == "atlassian-mcp":
            from skills.jira.mutations import atlassian_mcp_jira_call
            data = atlassian_mcp_jira_call(
                target, "search_issues", {"jql": jql, "maxResults": 20, "fields": ["summary", "created"]})
        else:
            from skills.jira.api import jira_api_for_target
            path = "search/jql" if target.is_cloud else "search"
            data = jira_api_for_target(
                target, "POST", path, {"jql": jql, "maxResults": 20, "fields": ["summary", "created"]})
    except Exception as exc:
        _log.warning("duplicate check after an uncertain create failed: %s", exc)
        return None
    for issue in (data.get("issues") if isinstance(data, dict) else None) or []:
        fields = issue.get("fields") or {}
        created = str(fields.get("created") or "")
        if len(created) > 5 and created[-5] in "+-" and created[-3] != ":":
            created = created[:-2] + ":" + created[-2:]
        try:
            made_at = datetime.datetime.fromisoformat(created).timestamp()
        except ValueError:
            continue
        if issue.get("key") and str(fields.get("summary", "")).strip().casefold() == wanted and made_at >= since - 60:
            return {"key": issue["key"]}
    return None


def _rejected_fields(rest_errors: dict, mcp_missing: list, details: dict[str, dict],
                     messages: list | None = None, blocked: list | None = None) -> list[dict]:
    """Merge the fields Jira named by field id: the REST `errors` map, the Atlassian MCP `fields`
    list, and any create-meta field whose name appears in a REST `errorMessages` line (workflow
    validators report there, e.g. "Field Start date is required.")."""
    by_name = {d["name"].casefold(): fid for fid, d in details.items()}
    merged: dict[str, dict] = {}

    def _add_rejected(key: str, label: str, message: str, is_id: bool = True) -> None:
        fid = key if key in details else by_name.get(key.casefold())
        if fid is None:
            if not is_id:
                return  # Jira gave only a name we cannot map to an id; never send a name as a key
            fid = key
        if fid in _REPAIR_EXCLUDED_FIELDS or fid in merged or len(merged) >= _REPAIR_MAX_FIELDS:
            return
        info = details.get(fid, {})
        if _SCREEN_REJECTION.search(message) or not (
                info.get("allowed") or info.get("type", "") in _REPAIR_INPUT_TYPES):
            if blocked is not None:  # no typed value can fix it, or the form cannot build one
                blocked.append(_blocked_sentence(fid, _field_label(fid, info.get("name") or label), message))
            return
        merged[fid] = {"id": fid, "name": info.get("name") or label or fid, "message": message,
                       "type": info.get("type", ""), "allowed": info.get("allowed", [])}
        if "user" in (info.get("type"), info.get("items")):
            merged[fid].update(items=info.get("items", ""), user_key=info.get("user_key", ""))

    for key, message in rest_errors.items():
        _add_rejected(str(key), "", str(message))
    by_length = sorted(((fid, d["name"].casefold()) for fid, d in details.items() if d.get("name")),
                       key=lambda pair: -len(pair[1]))
    for line in (messages or [])[:_REPAIR_MAX_FIELDS]:
        if not isinstance(line, str):
            continue
        remaining = line.casefold()
        for fid, name in by_length:
            pattern = rf"(?<!\w){re.escape(name)}(?!\w)"
            if re.search(pattern, remaining):
                _add_rejected(fid, "", line)
                remaining = re.sub(pattern, " ", remaining)
    for item in mcp_missing:
        if isinstance(item, dict) and (item.get("id") or item.get("name")):
            _add_rejected(str(item.get("id") or item["name"]), str(item.get("name") or ""),
                "Required by this Jira project.", is_id=bool(item.get("id")))
    return list(merged.values())


def _coerce_repair_value(field: dict, raw) -> object:
    """Turn what the user typed into the value Jira expects for this field, or raise 400."""
    name = field["name"]
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail=f"{name} needs a value.")
    text = raw.strip()
    if len(text) > _REPAIR_MAX_VALUE_LEN:
        raise HTTPException(status_code=400, detail=f"{name} is too long.")
    ftype, allowed = field.get("type", ""), field.get("allowed") or []
    if allowed:
        def pick(value: str):
            return next((a for a in allowed if value == a["id"] or value.casefold() == a["name"].casefold()), None)

        whole = pick(text)
        parts = [whole] if whole or ftype != "array" else [pick(x.strip()) for x in text.split(",") if x.strip()]
        if not parts or None in parts:
            options = ", ".join(a["name"] for a in allowed)
            raise HTTPException(status_code=400, detail=f"{name} must be one of: {options}.")
        return [{"id": m["id"]} for m in parts] if ftype == "array" else {"id": parts[0]["id"]}
    if ftype == "user" or (ftype == "array" and field.get("items") == "user"):
        who = {field.get("user_key") or "accountId": text}
        return [who] if ftype == "array" else who
    if ftype == "date":
        try:
            datetime.date.fromisoformat(text)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} must be a date like 2026-12-31.") from None
        return text
    if ftype == "number":
        try:
            number = float(text)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} must be a number.") from None
        if not math.isfinite(number):
            raise HTTPException(status_code=400, detail=f"{name} must be a number.")
        return int(number) if number.is_integer() else number
    if ftype == "array":
        return [part.strip() for part in text.split(",") if part.strip()]
    return text


def _apply_jira_field_values(draft: dict, body: dict | None) -> None:
    """Fold the values the user entered for fields Jira rejected into the staged create.

    Only ids Jira named in the previous rejection (stored as rejected_fields) are accepted; the
    summary, description and every other staged field stay exactly as drafted.
    """
    values = (body or {}).get("field_values")
    if values is None:
        return
    p = draft["params"]
    if draft["type"] != "jira-create" or not isinstance(values, dict):
        raise HTTPException(status_code=400, detail=f"Draft type '{draft['type']}' takes no extra field values.")
    named = {f["id"]: f for f in p.get("rejected_fields") or []}
    if not named:
        raise HTTPException(status_code=400, detail="Jira has not asked for extra fields on this draft. Click Create again.")
    unknown = sorted(set(values) - set(named))
    if unknown:
        raise HTTPException(status_code=400, detail=f"Jira did not ask for: {', '.join(unknown)}.")
    coerced = {fid: _coerce_repair_value(named[fid], raw) for fid, raw in values.items()}
    extra = p.get("extra_fields")
    p["extra_fields"] = {**(extra if isinstance(extra, dict) else {}), **coerced}


def _sent_field_ids(fields: dict, p: dict) -> set[str]:
    return set(fields) | set(p.get("deferred_ids") or [])


async def _field_repair_error(p: dict, direct_target, rest_errors: dict, mcp_missing: list,
                              messages: list | None = None, target=None,
                              sent: set[str] = frozenset()) -> HTTPException | None:
    """A 422 listing the fields Jira named, or None when it named none we can offer. Every required
    field of the create screen that the draft does not send is listed too, when the card can type it."""
    details: dict[str, dict] = {}
    if direct_target is not None:
        try:
            details = await _run_sync(_create_field_details, direct_target, p["project"], p["issue_type"])
        except Exception as exc:
            _log.warning("create-meta lookup for the repair card failed: %s", exc)
    blocked: list[str] = []
    fields = _rejected_fields(rest_errors, mcp_missing, details, messages, blocked)
    p.pop("blocked_sentences", None)
    if blocked:
        # One field the card cannot fill means no partial form can succeed: say so, finish in Jira.
        p["blocked_sentences"] = blocked
        return None
    named = {f["id"] for f in fields}
    # Jira sets the reporter to the signed-in user when the draft names none.
    unsent = [{"id": fid, "name": info["name"]} for fid, info in details.items()
              if info.get("required") and fid not in sent and fid not in named and fid != "reporter"]
    # Silent when the card cannot type it: Jira may fill it by default, and Jira's own refusal still blocks.
    fields += _rejected_fields({}, unsent, details, None, None)
    if not fields:
        return None
    p["rejected_fields"] = fields
    finish_url = await _prefilled_finish_url(p, target, direct_target) if target is not None else None
    return HTTPException(status_code=422, detail={
        "fields": fields, "messages": [], "finish_url": finish_url, "blocked": False})


async def _create_failure(p: dict, target, direct_target, message: str) -> HTTPException:
    """A create that failed without Jira naming a field: the message, and the same finish link."""
    return HTTPException(status_code=500, detail={
        "message": message, "finish_url": await _prefilled_finish_url(p, target, direct_target)})


_REJECTION_FALLBACK = "Jira could not create this ticket."
_REJECTION_LINE_MAX = 300


def _rejection_lines(values) -> list[str]:
    """Jira's own sentences, minus empties, field ids and raw page dumps, each kept short."""
    lines: list[str] = []
    for value in values:
        text = re.sub(r"^Field (?=[A-Z])", "", " ".join(str(value or "").split()))
        if not text or "customfield_" in text or text.startswith("<"):
            continue
        lines.append(text[:_REJECTION_LINE_MAX])
    return lines or [_REJECTION_FALLBACK]


async def _rejection_error(p: dict, target, values, direct_target=None) -> HTTPException:
    """The same body every rejected create carries: what Jira said, and where to finish by hand."""
    p["rejected_fields"] = []
    blocked = p.pop("blocked_sentences", None) or []
    return HTTPException(status_code=422, detail={
        "fields": [], "messages": blocked or _rejection_lines(values),
        "finish_url": await _prefilled_finish_url(p, target, direct_target),
        "blocked": bool(blocked),
    })


def _finish_in_jira_url(target, page: str = "CreateIssue!default.jspa") -> str | None:
    """Jira's own create page on the draft's site, for when the card cannot ask for what Jira
    wants. Built from the stored target, never from anything Jira replied."""
    base = str(getattr(target, "base_url", "") or "").rstrip("/")
    return f"{base}/secure/{page}" if base.startswith("https://") else None


_FINISH_LOOKUP_SECONDS = 5


def _project_and_type_ids(direct_target, project: str, issue_type: str) -> tuple[str, str]:
    """The numeric project id and issue type id Jira's create page takes, or "" for any it cannot
    say. Digits only: the ids go straight into a link."""
    from skills.jira.api import jira_api_for_target

    data = jira_api_for_target(direct_target, "GET", f"project/{quote(project, safe='')}")
    project_id = str(data.get("id") or "")
    type_id = next((str(t.get("id") or "") for t in data.get("issueTypes") or []
                    if isinstance(t, dict) and str(t.get("name", "")).casefold() == issue_type.casefold()), "")
    return (project_id if project_id.isdigit() else "", type_id if type_id.isdigit() else "")


_FINISH_URL_MAX = 1800


def _query_url(url: str, params: list[tuple[str, str]]) -> str:
    return url + "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params)


_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<![\w*])\*(?!\s)([^*]+?)(?<!\s)\*(?![\w*])")


def _plain_text(text: str) -> str:
    """Markdown as readable plain text: the create page shows a URL-prefilled description as typed text,
    so markup would show through as raw symbols. Fenced code keeps its lines as written."""
    out: list[str] = []
    in_code = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            out.append(line)
            continue
        line = _MD_HEADING_RE.sub("", line, count=1)
        line = _MD_LINK_RE.sub(r"\1 (\2)", line)
        line = _MD_CODE_RE.sub(r"\1", line)
        line = _MD_BOLD_RE.sub(r"\1", line)
        out.append(_MD_ITALIC_RE.sub(r"\1", line))
    return "\n".join(out)


def _priority_id(direct_target, project: str, issue_type: str, name: str) -> str:
    """The id of the priority this project's create screen offers under that name, or "" if none."""
    from skills.jira.api import jira_api_for_target
    from skills.jira.field_shaping import fetch_create_fields

    meta = fetch_create_fields(lambda path: jira_api_for_target(direct_target, "GET", path), project, issue_type)
    allowed = (meta.get("priority") or {}).get("allowedValues") or []
    found = next((str(a.get("id") or "") for a in allowed if isinstance(a, dict)
                  and str(a.get("name", "")).casefold() == name.casefold()), "")
    return found if found.isdigit() else ""


def _prefill_pairs(key: str, value) -> list[tuple[str, str]]:
    """One parameter per value: text, numbers and dates as they are; options and users by id."""
    pairs: list[tuple[str, str]] = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            text = str(item.get("id") or item.get("accountId") or "")
        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
            text = str(item).strip()
        else:
            text = ""
        if text:
            pairs.append((key, text))
    return pairs


def _cloud_extra_params(p: dict, priority_id: str = "") -> list[tuple[str, str]]:
    extra = p.get("extra_fields") if isinstance(p.get("extra_fields"), dict) else {}
    out: list[tuple[str, str]] = []
    if priority_id:
        out.append(("priority", priority_id))
    if p.get("assignee_account_id"):
        out.append(("assignee", str(p["assignee_account_id"])))
    for key, value in extra.items():
        if key == "labels" and isinstance(value, list):
            out += [("labels", label) for label in value if isinstance(label, str) and label.strip()]
        elif key == "components" and isinstance(value, list):
            out += [("components", str(c["id"])) for c in value
                    if isinstance(c, dict) and str(c.get("id", "")).isdigit()]
        else:
            out += _prefill_pairs(key, value)
    return out


async def _prefilled_finish_url(p: dict, target, direct_target=None) -> str | None:
    """The finish link with the draft filled in. Cloud gets Jira's create-details form, which takes
    the summary, description and the draft's other fields; any lookup that fails leaves it out."""
    plain = _finish_in_jira_url(target)  # host from the draft's target; ids from its REST target
    if plain is None:
        return None
    params: list[tuple[str, str]] = []
    if direct_target is not None and p.get("project") and p.get("issue_type"):
        try:
            project_id, type_id = await asyncio.wait_for(
                _run_sync(_project_and_type_ids, direct_target, str(p["project"]), str(p["issue_type"])),
                _FINISH_LOOKUP_SECONDS)
        except Exception as exc:
            _log.info("project lookup for the finish link failed: %s", exc)
        else:
            if project_id:
                params.append(("pid", project_id))
                if type_id:
                    params.append(("issuetype", type_id))
    if not params:
        return plain
    if p.get("summary"):
        params.append(("summary", " ".join(str(p["summary"]).split())))
    if not target.is_cloud:
        return _query_url(plain, params)
    details = _finish_in_jira_url(target, "CreateIssueDetails!init.jspa")
    priority_id = ""
    if direct_target is not None and p.get("priority") and p.get("project") and p.get("issue_type"):
        try:
            priority_id = await asyncio.wait_for(
                _run_sync(_priority_id, direct_target, str(p["project"]), str(p["issue_type"]), str(p["priority"])),
                _FINISH_LOOKUP_SECONDS)
        except Exception as exc:
            _log.info("priority lookup for the finish link failed: %s", exc)
    extras = _cloud_extra_params(p, priority_id)
    if p.get("description"):
        full = _query_url(details, params + [("description", _plain_text(str(p["description"])))] + extras)
        if len(full) <= _FINISH_URL_MAX:
            return full
    return _query_url(details, params + extras)


@router.post("/api/jira/adf-preview", dependencies=[Depends(verify_csrf)])
async def jira_adf_preview(body: dict):
    from skills.jira.adf import markdown_to_adf

    text = body.get("text")
    if not isinstance(text, str) or len(text) > 32768:
        raise HTTPException(status_code=400, detail="text must be a string of at most 32768 characters")
    return {"adf": markdown_to_adf(text)}


_CALENDAR_EDIT_MAX_LEN = {"subject": 255, "body": 32768}

_REPLY_RECIPIENT_MAX = 50
_EMAIL_ADDRESS_RE = re.compile(r"^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$")


def _reply_recipient_edits(body: dict | None) -> dict:
    """Validates the To and CC edits made on a reply card and returns them as to_override / cc_override."""
    edits = (body or {}).get("edited_recipients")
    if edits is None:
        return {}
    if not isinstance(edits, dict):
        raise HTTPException(status_code=400, detail="Edited recipients must be an object.")
    unknown = sorted(set(edits) - {"to", "cc"})
    if unknown:
        raise HTTPException(status_code=400, detail=f"Field(s) not editable here: {', '.join(unknown)}.")
    out: dict = {}
    for field, raw in edits.items():
        if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
            raise HTTPException(status_code=400, detail=f"Edited {field} must be a list of email addresses.")
        addresses: list[str] = []
        for address in (a.strip() for a in raw):
            if not _EMAIL_ADDRESS_RE.match(address):
                raise HTTPException(status_code=400, detail=f"'{address}' is not a valid email address.")
            if address.lower() not in (a.lower() for a in addresses):
                addresses.append(address)
        if len(addresses) > _REPLY_RECIPIENT_MAX:
            raise HTTPException(status_code=400, detail=f"An email can have up to {_REPLY_RECIPIENT_MAX} {field.upper()} recipients.")
        if field == "to" and not addresses:
            raise HTTPException(status_code=400, detail="An email needs at least one To recipient.")
        out[f"{field}_override"] = addresses
    return out


_SUBJECT_MAX = 255


def _send_subject_edit(body: dict | None) -> dict:
    """Validates a subject edited on a new-email card and returns it as the subject param."""
    subject = (body or {}).get("edited_subject")
    if subject is None:
        return {}
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(status_code=400, detail="The subject can't be empty.")
    subject = subject.strip()
    if len(subject) > _SUBJECT_MAX or "\n" in subject or "\r" in subject:
        raise HTTPException(status_code=400, detail=f"The subject must be one line of up to {_SUBJECT_MAX} characters.")
    return {"subject": subject}


def _fold_send_recipients(params: dict) -> None:
    """A new email sends from comma-separated to/cc strings, so the people edited on the card replace them."""
    for field in ("to", "cc"):
        override = params.pop(f"{field}_override", None)
        if override is not None:
            params[field] = ", ".join(override)


_HEADER_KEYS = ("to", "cc", "subject")


def _reset_header_edits(draft: dict) -> None:
    """Puts To/CC/Subject back to what the draft was created with, so each attempt applies only the edits it carries.

    A failed send keeps the stored draft, and the card sends no edit once the user reverts one, so an
    edit applied by an earlier attempt must not outlive it."""
    p = draft["params"]
    baseline = draft.setdefault("header_baseline", {k: p[k] for k in _HEADER_KEYS if k in p})
    p.pop("to_override", None)
    p.pop("cc_override", None)
    for key in _HEADER_KEYS:
        if key in baseline:
            p[key] = baseline[key]
        else:
            p.pop(key, None)


def _reply_recipient_patch(params: dict) -> dict:
    """Graph fields for the To/CC the user changed on the card; empty when they left the recipients alone."""
    patch: dict = {}
    for field, graph_field in (("to", "toRecipients"), ("cc", "ccRecipients")):
        if f"{field}_override" in params:
            patch[graph_field] = [{"emailAddress": {"address": a}} for a in params[f"{field}_override"]]
    return patch


def _calendar_edits(body: dict | None) -> dict:
    """Validates the title and message edits made on a meeting draft card and returns them as params."""
    edits = (body or {}).get("edited_fields")
    if edits is None:
        return {}
    if not isinstance(edits, dict):
        raise HTTPException(status_code=400, detail="Edited fields must be an object.")
    unknown = sorted(set(edits) - set(_CALENDAR_EDIT_MAX_LEN))
    if unknown:
        raise HTTPException(status_code=400, detail=f"Field(s) not editable on a meeting draft: {', '.join(unknown)}.")
    out: dict = {}
    for name, raw in edits.items():
        if not isinstance(raw, str):
            raise HTTPException(status_code=400, detail=f"Edited {name} must be text.")
        text = raw.strip()
        if len(text) > _CALENDAR_EDIT_MAX_LEN[name]:
            raise HTTPException(status_code=400, detail=f"Edited {name} is too long.")
        if name == "subject" and (not text or "\n" in text):
            raise HTTPException(status_code=400, detail="Title must be a single line and cannot be empty.")
        out[name] = text
        if name == "body":
            out["body_plain"] = True
    return out


def _direct_read_issue(target, issue_key: str, fields: str = "*all") -> dict:
    from skills.jira.api import jira_api_for_target
    return jira_api_for_target(target, "GET", f"issue/{issue_key}?fields={fields}")


async def _atlassian_mcp_read_issue(target, issue_key: str) -> dict:
    from skills.jira.mutations import atlassian_mcp_jira_call
    raw = await _run_sync(atlassian_mcp_jira_call, target, "get_issue", {
        "issueIdOrKey": issue_key,
        "fields": ["*all"],
        "responseContentFormat": "adf",
    })
    if isinstance(raw, dict):
        return raw.get("data", raw)
    return {}


async def _read_issue(target, issue_key: str, fields: str = "*all") -> dict:
    """Read an issue from whichever transport owns the target. No fallback."""
    if target.adapter == "builtin-rest":
        return await _run_sync(_direct_read_issue, target, issue_key, fields)
    if target.adapter == "atlassian-mcp":
        return await _atlassian_mcp_read_issue(target, issue_key)
    raise HTTPException(status_code=409, detail=f"Unknown adapter {target.adapter!r} on Jira target.")


async def _write_with_atlassian_mcp_fallback(target, rest_write, atlassian_mcp_write):
    """Run a direct-REST write; if Jira rejects its fields, retry once through
    Atlassian MCP on the same site. Returns (result, target_used, fallback_note|None)."""
    from skills.jira.mutations import atlassian_mcp_write_fallback
    try:
        return await _run_sync(rest_write), target, None
    except RuntimeError as exc:
        fallback = await _run_sync(atlassian_mcp_write_fallback, target, exc)
        if fallback is None:
            raise
        try:
            result = await atlassian_mcp_write(fallback)
        except Exception as atlassian_mcp_exc:
            raise RuntimeError(f"{exc} (retried through Atlassian MCP, which also failed: {atlassian_mcp_exc})") from exc
        return result, fallback, {"from": target.adapter, "to": fallback.adapter, "reason": str(exc)[:300]}


# â”€â”€ approve_draft â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@router.post("/api/drafts/{draft_id}/approve", dependencies=[Depends(verify_csrf)])
async def approve_draft(draft_id: str, body: dict = None):
    """Execute a previously-drafted outbound message after user approval.

    Guarded by verify_csrf so only the UI (which receives the per-process
    token at page load) can invoke this. The in-process agent loop has no
    path to read window.__CSRF_TOKEN__ and cannot forge the header.

    Optional body: { "edited_message": "user-edited text" } â€” overrides the
    draft's message with the user's edits from the textarea.

    Fix (PR #10 review): the draft was pop'd BEFORE any delivery attempt, so
    a transient Graph/Slack/Teams error permanently consumed it (retry ->
    404). Now: claim_for_sending atomically transitions the draft to
    "sending" (preventing a concurrent double-send from a duplicate Approve
    click); on delivery failure release_claim_for_retry releases the claim
    back to "pending" so the user can retry (without disturbing a
    "handed_off" draft -- see PR #58 review below); the draft is only pop'd
    on confirmed success. If the process crashes mid-delivery the draft is
    left in "sending" -- a retry will see status=="sending" and treat it as
    already-in-flight (claim returns None -> 409). That's strictly better
    than the prior silent loss; a future "stuck sending" reset could be
    added if it becomes a problem.

    PR #58 review: open_draft_in_outlook can concurrently claim this same
    draft for a native-Outlook handoff. claim_for_sending and claim_for_handoff
    both atomically transition from "pending", so whichever claims first
    locks the other out. If this draft is currently "handed_off" or
    "handing_off", say so explicitly rather than a generic 409.
    """
    from skills._drafts import claim_for_sending, pop_draft, release_claim_for_retry

    await _ensure_draft_loaded(draft_id)
    draft = claim_for_sending(draft_id)
    if draft is not None:
        await _sync_task_draft_status(draft_id, "sending")
    if draft is None:
        from skills._drafts import get_draft
        existing = get_draft(draft_id)
        if existing is not None and existing.get("status") == "sending":
            raise HTTPException(
                status_code=409,
                detail="This draft is already being sent. Wait for the in-flight send to finish.",
            )
        if existing is not None and existing.get("status") == "handed_off":
            raise HTTPException(
                status_code=409,
                detail="This draft was opened in Outlook. Send or discard it there — approving here is disabled to avoid a duplicate send.",
            )
        if existing is not None and existing.get("status") == "handing_off":
            raise HTTPException(
                status_code=409,
                detail="A native draft is being created for this message in Outlook. Try again in a moment.",
            )
        raise HTTPException(
            status_code=404,
            detail="Draft not found or expired. Please ask Gator to re-draft.",
        )
    original_params = copy.deepcopy(draft["params"]) if draft.get("share_digest") else None
    # Apply user edits if provided. email-reply/email-forward store their
    # editable text under "body"/"comment" (not "message"), so the edit must
    # land in the same key the draft type branch below reads.
    if body is not None and "edited_message" in body:
        if draft["type"] == "email-reply":
            draft["params"]["body"] = body["edited_message"]
        elif draft["type"] == "email-forward":
            draft["params"]["comment"] = body["edited_message"]
        else:
            draft["params"]["message"] = body["edited_message"]
    if body and isinstance(body.get("mentions"), list):
        draft["params"]["mentions"] = body["mentions"]
    _fold_rich_edits(draft["type"], draft["params"], body)

    delivery_result: dict | None = None
    try:
        dtype = draft["type"]
        p = draft["params"]
        if dtype == "calendar-event":
            p.update(_calendar_edits(body))
        elif dtype not in ("calendar-update", "calendar-cancel"):
            await _run_sync(_apply_jira_edits, draft, body)
            _apply_jira_field_values(draft, body)
        if dtype in ("email-reply", "email-send"):
            _reset_header_edits(draft)
            p.update(_reply_recipient_edits(body))
        if dtype == "email-send":
            p.update(_send_subject_edit(body))
            _fold_send_recipients(p)
            if original_params is not None and _sharing_drafts.content_digest(p) != draft["share_digest"]:
                p.clear()
                p.update(original_params)
                raise HTTPException(
                    status_code=409,
                    detail="This message was approved as shown and can't be edited here. Share the skill again to change it.",
                )

        # â”€â”€ Emailâ”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        if dtype == "email-reply":
            from skills._m365.helpers import get_graph_client

            gc = get_graph_client()
            try:
                await _run_sync(gc.get, f"/me/messages/{_eid(p['message_id'])}", {"$select": "id"})
                print(
                    f"[draft-approve] VERIFIED email-reply message_id={p['message_id'][:20]}...",
                    flush=True,
                )
            except Exception:
                resolved = await _resolve_stored_message_id(gc, p)
                if not resolved:
                    raise HTTPException(
                        status_code=404,
                        detail="Original message no longer exists -- cannot reply",
                    )
            action = "createReplyAll" if p.get("reply_all") else "createReply"
            draft_msg = await _run_sync(gc.post, f"/me/messages/{_eid(p['message_id'])}/{action}", {})
            draft_msg_id = draft_msg.get("id", "")
            body_html = _email_fragment(p, "body")
            quoted_msg = await _run_sync(gc.get, f"/me/messages/{_eid(draft_msg_id)}", {"$select": "body"})
            quoted = (quoted_msg.get("body") or {}).get("content", "")
            await _run_sync(
                gc.patch,
                f"/me/messages/{_eid(draft_msg_id)}",
                {"body": {"contentType": "HTML", "content": body_html + quoted}, **_reply_recipient_patch(p)},
            )
            await _run_sync(gc.post, f"/me/messages/{_eid(draft_msg_id)}/send", {})
            delivery_result = {"ok": True, "action": action.replace("create", "").lower()}

        elif dtype == "email-forward":
            from skills._m365.helpers import get_graph_client

            gc = get_graph_client()
            try:
                await _run_sync(gc.get, f"/me/messages/{_eid(p['message_id'])}", {"$select": "id"})
                print(
                    f"[draft-approve] VERIFIED email-forward message_id={p['message_id'][:20]}... to={p.get('to', '')}",
                    flush=True,
                )
            except Exception:
                resolved = await _resolve_stored_message_id(gc, p)
                if not resolved:
                    raise HTTPException(
                        status_code=404,
                        detail="Original message no longer exists -- cannot forward",
                    )
            draft_msg = await _run_sync(gc.post, f"/me/messages/{_eid(p['message_id'])}/createForward", {})
            draft_msg_id = draft_msg.get("id", "")
            to_addrs = [a.strip() for a in p["to"].split(",") if a.strip()]
            if not to_addrs:
                raise HTTPException(status_code=400, detail="No recipients specified for forward")
            update: dict = {"toRecipients": [{"emailAddress": {"address": a}} for a in to_addrs]}
            comment_html = _email_fragment(p, "comment")
            if comment_html:
                forwarded_msg = await _run_sync(gc.get, f"/me/messages/{_eid(draft_msg_id)}", {"$select": "body"})
                forwarded = (forwarded_msg.get("body") or {}).get("content", "")
                update["body"] = {"contentType": "HTML", "content": comment_html + forwarded}
            await _run_sync(gc.patch, f"/me/messages/{_eid(draft_msg_id)}", update)
            await _run_sync(gc.post, f"/me/messages/{_eid(draft_msg_id)}/send", {})
            delivery_result = {"ok": True, "forwarded_to": to_addrs}

        elif dtype == "email-send":
            from skills._m365.helpers import get_graph_client

            gc = get_graph_client()
            body_content = _email_fragment(p, "message" if "message" in p else "body")
            to_addrs = [a.strip() for a in p.get("to", "").split(",") if a.strip()]
            if not to_addrs:
                raise HTTPException(status_code=400, detail="No recipients specified")
            body_content = (
                "<!DOCTYPE html><html><head>"
                '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
                "</head><body>" + body_content + "</body></html>"
            )
            msg: dict = {
                "subject": p.get("subject", ""),
                "body": {"contentType": "HTML", "content": body_content},
                "toRecipients": [{"emailAddress": {"address": a}} for a in to_addrs],
            }
            if p.get("cc"):
                msg["ccRecipients"] = [{"emailAddress": {"address": a.strip()}} for a in p["cc"].split(",") if a.strip()]
            if p.get("bcc"):
                msg["bccRecipients"] = [{"emailAddress": {"address": a.strip()}} for a in p["bcc"].split(",") if a.strip()]
            await _run_sync(gc.post, "/me/sendMail", {"message": msg, "saveToSentItems": True})
            delivery_result = {"ok": True, "sent_to": to_addrs}

        # â”€â”€ Slack â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        elif dtype == "slack-post":
            from routes.slack import _slack_web_api
            from skills.slack.mcp_client import _load_token

            active_team_id = _load_token().get("team_id", "")
            if not p.get("team_id") or not active_team_id or active_team_id != p["team_id"]:
                raise HTTPException(
                    status_code=409,
                    detail="Slack workspace changed after this draft was created. Reselect the destination and draft again.",
                )
            channel_info = await _run_sync(_slack_web_api, "conversations.info", {"channel": p["channel_id"]})
            channel = channel_info.get("channel", {}) if channel_info.get("ok") else {}
            if not channel_info.get("ok") or channel.get("is_archived"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Slack channel is unavailable: {channel_info.get('error', 'archived_or_not_accessible')}",
                )
            if channel.get("is_private") and channel.get("is_member") is False:
                raise HTTPException(
                    status_code=409,
                    detail="You are not a member of this private Slack channel. Join it, then create a new draft.",
                )
            payload = {"channel": p["channel_id"], "text": _slack_text(p)}
            if p.get("thread_ts"):
                payload["thread_ts"] = p["thread_ts"]
            data = await _run_sync(_slack_web_api, "chat.postMessage", payload, method="POST")
            if not data.get("ok"):
                raise HTTPException(status_code=503, detail=f"Slack error: {data.get('error', 'unknown')}")
            delivery_result = {"ok": True, "ts": data.get("ts"), "channel_id": p["channel_id"], "thread_ts": p.get("thread_ts", "")}

        elif dtype == "slack-dm":
            from routes.slack import _slack_web_api
            from skills.slack.mcp_client import _load_token

            active_team_id = _load_token().get("team_id", "")
            if not p.get("team_id") or not active_team_id or active_team_id != p["team_id"]:
                raise HTTPException(
                    status_code=409,
                    detail="Slack workspace changed after this draft was created. Reselect the destination and draft again.",
                )
            opened = await _run_sync(_slack_web_api, "conversations.open", {"users": p["user_id"]}, method="POST")
            if not opened.get("ok") or not (opened.get("channel") or {}).get("id"):
                raise HTTPException(status_code=503, detail=f"Slack could not open the DM: {opened.get('error', 'unknown')}")
            dm_channel_id = opened["channel"]["id"]
            data = await _run_sync(_slack_web_api, "chat.postMessage", {"channel": dm_channel_id, "text": _slack_text(p)}, method="POST")
            if not data.get("ok"):
                raise HTTPException(status_code=503, detail=f"Slack error: {data.get('error', 'unknown')}")
            delivery_result = {"ok": True, "ts": data.get("ts"), "channel_id": dm_channel_id}

        # â”€â”€ Teams â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        elif dtype == "teams-message":
            from routes.teams import tp_teams_send_message, TeamsSendMessageRequest

            if p.get("body_html"):
                from skills import _rich_text as rich

                rendered = rich.render("teams", p["body_html"])
                message, html_flag, mentions = rendered.content, True, rendered.mentions
            else:
                message, html_flag, mentions = p.get("message", ""), p.get("html", False), p.get("mentions", [])
            send_req = TeamsSendMessageRequest(
                to=p.get("to", ""),
                message=message,
                html=html_flag,
                chat_id=p.get("chat_id", ""),
                recipients=p.get("recipients", []),
                mentions=mentions,
            )
            delivery_result = await tp_teams_send_message(send_req)

        # â”€â”€ Jira â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        elif dtype == "jira-create":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                compare_jira_fields,
                atlassian_mcp_jira_call,
                verified_result,
            )
            from skills.jira.tools import _build_adf_doc

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            is_cloud = target.is_cloud

            p.pop("blocked_sentences", None)
            p.pop("deferred_ids", None)
            deferred: dict = {}

            def _create_fields(for_target) -> dict:
                built: dict = {
                    "project": {"key": p["project"]},
                    "summary": p["summary"],
                    "issuetype": {"name": p["issue_type"]},
                }
                if p.get("description"):
                    if for_target.adapter == "atlassian-mcp":
                        built["description"] = p["description"]
                    else:
                        try:
                            built["description"] = _build_adf_doc(p["description"]) if for_target.is_cloud else p["description"]
                        except Exception:
                            built["description"] = p["description"]
                if p.get("priority"):
                    built["priority"] = {"name": p["priority"]}
                if p.get("assignee_account_id"):
                    built["assignee"] = (
                        {"accountId": p["assignee_account_id"]} if for_target.is_cloud
                        else {"name": p["assignee_account_id"]}
                    )
                if p.get("parent_key"):
                    if for_target.is_cloud:
                        built["parent"] = {"key": p["parent_key"]}
                    else:
                        built["customfield_10008"] = {"key": p["parent_key"]}
                if p.get("extra_fields") and isinstance(p["extra_fields"], dict):
                    built.update(p["extra_fields"])
                for fid in deferred:
                    built.pop(fid, None)
                return built

            async def _atlassian_mcp_create(atlassian_mcp_target, atlassian_mcp_fields: dict):
                additional = {k: v for k, v in atlassian_mcp_fields.items()
                              if k not in {"project", "issuetype", "summary", "description", "parent", "assignee"}}
                atlassian_mcp_args: dict = {
                    "projectKey": p["project"],
                    "issueTypeName": p["issue_type"],
                    "summary": p["summary"],
                    "contentFormat": "markdown",
                }
                if p.get("description"):
                    atlassian_mcp_args["description"] = p["description"]
                if p.get("parent_key") and "parent" not in deferred:
                    atlassian_mcp_args["parent"] = p["parent_key"]
                if p.get("assignee_account_id") and "assignee" not in deferred:
                    atlassian_mcp_args["assignee_account_id"] = p["assignee_account_id"]
                if additional:
                    atlassian_mcp_args["additional_fields"] = additional
                raw = await _run_sync(atlassian_mcp_jira_call, atlassian_mcp_target, "create_issue", atlassian_mcp_args)
                return raw.get("data", raw) if isinstance(raw, dict) else {}

            fields = _create_fields(target)
            fallback_note = None
            direct_target = target if target.adapter == "builtin-rest" else None
            rest_failures: list[str] = []

            def _rest_create():
                try:
                    return jira_api_for_target(target, "POST", "issue", {"fields": fields})
                except RuntimeError as rest_exc:
                    screen = _screen_restricted_fields(str(rest_exc), fields)
                    if not screen:
                        rest_failures.append(str(rest_exc))
                        raise
                    for fid in screen:
                        deferred[fid] = fields.pop(fid)
                    p["deferred_ids"] = sorted(set(p.get("deferred_ids") or []) | set(screen))
                try:
                    return jira_api_for_target(target, "POST", "issue", {"fields": fields})
                except RuntimeError as retry_exc:
                    if str(retry_exc).startswith(("HTTP 400:", "HTTP 422:")):
                        # A definite refusal: dropping them did not help, and the Atlassian MCP
                        # fallback must still see them. Any other outcome is unknown, so keep
                        # them deferred for when the issue turns out to exist.
                        fields.update(deferred)
                        deferred.clear()
                    rest_failures.append(str(retry_exc))
                    raise

            def _apply_deferred(for_target, key: str) -> tuple[dict, list[str], list[str]]:
                """Set each field the create screen refused, one at a time so one bad field
                cannot take the others down. Returns (applied, one warning per failure)."""
                applied: dict = {}
                warnings_: list[str] = []
                not_set: list[str] = []
                deadline = time.monotonic() + _DEFER_BUDGET_SECONDS
                for fid, value in deferred.items():
                    try:
                        if time.monotonic() > deadline:
                            raise RuntimeError("Jira did not answer in time.")
                        if for_target.adapter == "atlassian-mcp":
                            from skills.jira.mutations import atlassian_mcp_jira_call as _mcp_call
                            _mcp_call(for_target, "update_issue", {"issueIdOrKey": key, "fields": {fid: value}})
                        elif fid == "assignee":
                            # Permission-based, not screen-based, so it works where the edit screen would not.
                            jira_api_for_target(for_target, "PUT", f"issue/{key}/assignee", value)
                        else:
                            jira_api_for_target(for_target, "PUT", f"issue/{key}", {"fields": {fid: value}})
                        applied[fid] = value
                    except Exception as exc:
                        _log.warning("setting %s on new issue %s failed: %s", fid, key, exc)
                        errs = _leading_json(str(exc)).get("errors")
                        said = errs.get(fid) if isinstance(errs, dict) else None
                        reason = _rejection_lines([said or exc])[0]
                        label = _field_label(fid)
                        not_set.append(label)
                        detail = "" if reason == _REJECTION_FALLBACK else f" {reason}"
                        warnings_.append(
                            f"{key} was created, but {label[:1].lower() + label[1:]} could not be set.{detail} Set it in Jira.")
                return applied, warnings_, not_set

            attempt_start = time.time()
            recovered = False

            async def _recover_created():
                # The attempt's outcome is unknown (timeout, 5xx, odd reply): Jira may have made the
                # issue. Remember when we first tried and look for it before any second create.
                p.setdefault("create_uncertain_since", attempt_start)
                return await _run_sync(_find_created_issue, target, p, p["create_uncertain_since"])

            created_obj = None
            if p.get("create_uncertain_since"):
                created_obj = await _run_sync(_find_created_issue, target, p, p["create_uncertain_since"])
                recovered = created_obj is not None
            if created_obj is None:
                try:
                    if target.adapter == "atlassian-mcp":
                        created_obj = await _atlassian_mcp_create(target, fields)
                    else:
                        async def _atlassian_mcp_create_for(atlassian_mcp_target):
                            return await _atlassian_mcp_create(atlassian_mcp_target, _create_fields(atlassian_mcp_target))

                        created_obj, target, fallback_note = await _write_with_atlassian_mcp_fallback(
                            target,
                            _rest_create,
                            _atlassian_mcp_create_for,
                        )
                        if fallback_note:
                            fields = _create_fields(target)
                except JiraTargetResolutionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except RuntimeError as exc:
                    msg = str(exc)
                    # Jira 400 = missing/invalid fields â€” surface the field errors so
                    # the frontend can relay them to the model for re-drafting.
                    if msg.startswith("HTTP 400:"):
                        jira_err = _leading_json(msg)
                        field_errors = jira_err.get("errors") or {}
                        messages = jira_err.get("errorMessages") or []
                        repair = await _field_repair_error(
                            p, direct_target, field_errors if isinstance(field_errors, dict) else {}, [],
                            messages if isinstance(messages, list) else [], target,
                            sent=_sent_field_ids(fields, p))
                        if repair is not None:
                            raise repair from exc
                        if isinstance(field_errors, dict) and field_errors:
                            values = list(field_errors.values())
                        elif isinstance(messages, list) and messages:
                            values = messages
                        else:
                            values = [msg.removeprefix("HTTP 400:")]
                        raise await _rejection_error(p, target, values, direct_target) from exc
                    _log.error("jira-create approve failed (adapter=%s site=%s project=%s): %s",
                               target.adapter, target.base_url, p.get("project"), msg)
                    created_obj = await _recover_created()
                    if created_obj is None:
                        raise await _create_failure(p, target, direct_target,
                                                    f"Jira issue creation failed: {msg}") from exc
                    recovered = True
                except Exception as exc:
                    _log.exception("jira-create approve failed (adapter=%s site=%s project=%s): %s",
                                   target.adapter, target.base_url, p.get("project"), exc)
                    created_obj = await _recover_created()
                    if created_obj is None:
                        raise await _create_failure(p, target, direct_target,
                                                    f"Jira issue creation failed: {exc}") from exc
                    recovered = True

            issue_key = str(created_obj.get("key") or created_obj.get("issueKey") or "")
            if not issue_key and isinstance(created_obj, dict) and "error" not in created_obj:
                found = await _recover_created()
                if found is not None:
                    created_obj, issue_key, recovered = found, found["key"], True
            if not issue_key:
                # The Atlassian MCP reports a rejected create as a normal result, not an exception.
                missing = created_obj.get("fields") if isinstance(created_obj, dict) else None
                if not (isinstance(missing, list) and created_obj.get("error") == "MISSING_REQUIRED_FIELDS"):
                    missing = []
                rest_body = _leading_json(rest_failures[0]) if rest_failures else {}
                rest_errors = rest_body.get("errors")
                rest_messages = rest_body.get("errorMessages")
                if missing or isinstance(rest_errors, dict) or rest_messages:
                    repair = await _field_repair_error(
                        p, direct_target, rest_errors if isinstance(rest_errors, dict) else {}, missing,
                        rest_messages if isinstance(rest_messages, list) else [], target,
                        sent=_sent_field_ids(fields, p))
                    if repair is not None:
                        raise repair
                reason = created_obj.get("message") if isinstance(created_obj, dict) else None
                _log.error("jira-create approve returned no issue key (adapter=%s site=%s project=%s): %s",
                           target.adapter, target.base_url, p.get("project"), created_obj)
                if isinstance(rest_messages, list) and rest_messages:
                    values = rest_messages
                elif isinstance(rest_errors, dict) and rest_errors:
                    values = list(rest_errors.values())
                else:
                    values = [reason]
                raise await _rejection_error(p, target, values, direct_target)

            # A failed read-back below must not let a retry create the ticket a second time.
            p.setdefault("create_uncertain_since", attempt_start)
            late_warnings: list[str] = []
            not_set: list[str] = []
            if recovered and p.get("deferred_ids") and not deferred:
                full = _create_fields(target)
                deferred.update({fid: full[fid] for fid in p["deferred_ids"] if fid in full})
            if deferred:
                applied_late, late_warnings, not_set = await _run_sync(_apply_deferred, target, issue_key)
                fields.update(applied_late)

            try:
                read_back = await _read_issue(target, issue_key)
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Jira issue verification read failed: {exc}") from exc
            cf = read_back.get("fields", {}) if isinstance(read_back, dict) else {}
            confirmed, rejected = compare_jira_fields(fields, cf)
            field_labels = {"description": "Description", "summary": "Summary"}
            warnings = late_warnings + [
                f"Jira did not confirm {field_labels.get(f, f)} matches the draft. Check the issue."
                for f in rejected
            ]
            if recovered:
                warnings.insert(0, "An earlier attempt had already created this ticket, so it was not created again.")
            issue_url = target.issue_url(issue_key)
            delivery_result = verified_result(
                target,
                requested={"operation": "create_issue", "project": p["project"], "summary": p["summary"],
                           "issue_type": p["issue_type"], "parent_key": p.get("parent_key", ""),
                           "assignee_account_id": p.get("assignee_account_id", "")},
                applied={"issue_key": issue_key},
                verified={"issue_key": issue_key, "fields": confirmed, "not_verified": rejected},
            )
            delivery_result.update({
                "ok": True if not warnings else "partial",
                "issue_key": issue_key,
                "issue_url": issue_url,
                "warnings": warnings,
                "not_verified": rejected,
                "not_set": not_set,
                "navigate_to": {"app": "jira", "url": issue_url},
            })
            if fallback_note:
                delivery_result["fallback"] = fallback_note

        elif dtype == "jira-update":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                compare_jira_fields,
                atlassian_mcp_jira_call,
                verified_result,
            )

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            issue_key = str(p.get("issue_key", ""))
            fields = p.get("fields") or {}
            if not issue_key or not isinstance(fields, dict) or not fields:
                raise HTTPException(status_code=400, detail="Jira update draft is missing its verified issue or fields.")

            try:
                # Pre-read: confirms issue still exists on this target before writing.
                await _read_issue(target, issue_key)
                fallback_note = None
                if target.adapter == "atlassian-mcp":
                    await _run_sync(atlassian_mcp_jira_call, target, "update_issue", {"issueIdOrKey": issue_key, "fields": fields})
                else:
                    async def _atlassian_mcp_update(atlassian_mcp_target):
                        return await _run_sync(atlassian_mcp_jira_call, atlassian_mcp_target, "update_issue", {"issueIdOrKey": issue_key, "fields": fields})

                    _, target, fallback_note = await _write_with_atlassian_mcp_fallback(
                        target,
                        lambda: jira_api_for_target(target, "PUT", f"issue/{issue_key}", {"fields": fields}),
                        _atlassian_mcp_update,
                    )
                read_back = await _read_issue(target, issue_key)
            except JiraTargetResolutionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Jira update could not be verified: {exc}") from exc

            actual = read_back.get("fields", {}) if isinstance(read_back, dict) else {}
            confirmed, rejected = compare_jira_fields(fields, actual)
            delivery_result = verified_result(
                target,
                requested={"operation": "update_issue", "issue_key": issue_key, "fields": fields},
                applied={"issue_key": issue_key},
                verified={"issue_key": issue_key, "confirmed": confirmed, "not_verified": rejected},
            )
            delivery_result.update({
                "ok": True if not rejected else "partial",
                "issue_key": issue_key,
                "not_verified": rejected,
                "navigate_to": {"app": "jira", "url": target.issue_url(issue_key)},
            })
            if fallback_note:
                delivery_result["fallback"] = fallback_note

        elif dtype == "jira-watcher":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                verified_result,
            )

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            issue_key = str(p.get("issue_key", ""))
            account_id = str(p.get("account_id", ""))
            if not issue_key or not account_id:
                raise HTTPException(status_code=400, detail="Jira watcher draft is missing the issue or account ID.")

            if target.adapter == "atlassian-mcp":
                # Atlassian MCP schema does not expose a watcher API â€” refuse explicitly.
                delivery_result = verified_result(
                    target,
                    requested={"operation": "add_watcher", "issue_key": issue_key, "account_id": account_id},
                    applied={},
                    verified={"unavailable": True, "reason": "Atlassian MCP does not expose a watcher API."},
                )
                delivery_result.update({
                    "ok": False,
                    "issue_key": issue_key,
                    "error": "Watcher management is not available for Atlassian MCP-connected Jira sites.",
                    "navigate_to": {"app": "jira", "url": target.issue_url(issue_key)},
                })
            else:
                try:
                    await _run_sync(jira_api_for_target, target, "GET", f"issue/{issue_key}?fields=watcher")
                    await _run_sync(jira_api_for_target, target, "POST", f"issue/{issue_key}/watchers", account_id)
                    watchers = await _run_sync(jira_api_for_target, target, "GET", f"issue/{issue_key}/watchers")
                except JiraTargetResolutionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"Jira watcher change could not be verified: {exc}") from exc
                users = watchers.get("watchers", []) if isinstance(watchers, dict) else []
                found = any(
                    str(u.get("accountId") or u.get("name") or "") == account_id
                    for u in users if isinstance(u, dict)
                )
                delivery_result = verified_result(
                    target,
                    requested={"operation": "add_watcher", "issue_key": issue_key, "account_id": account_id},
                    applied={"issue_key": issue_key, "account_id": account_id},
                    verified={"issue_key": issue_key, "watcher_present": found},
                )
                delivery_result.update({
                    "ok": True if found else "partial",
                    "issue_key": issue_key,
                    "navigate_to": {"app": "jira", "url": target.issue_url(issue_key)},
                })
                if not found:
                    delivery_result["warning"] = (
                        "Jira accepted the watcher request but the exact account was not present on read-back."
                    )

        elif dtype == "jira-attachment":
            from skills.jira.api import jira_api_for_target, jira_upload_attachment_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                staged_attachment,
                verified_result,
            )

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)

            if target.adapter == "atlassian-mcp":
                # Atlassian MCP schema does not expose a file attachment API â€” refuse explicitly.
                delivery_result = verified_result(
                    target,
                    requested={"operation": "attach_file", "issue_key": p.get("issue_key", "")},
                    applied={},
                    verified={"unavailable": True, "reason": "Atlassian MCP does not expose a file attachment API."},
                )
                delivery_result.update({
                    "ok": False,
                    "error": "File attachment is not available for Atlassian MCP-connected Jira sites.",
                })
            else:
                try:
                    attachment = staged_attachment(str(p.get("upload_id", "")))
                    await _run_sync(jira_api_for_target, target, "GET", f"issue/{p['issue_key']}?fields=attachment")
                    uploaded = await _run_sync(
                        jira_upload_attachment_for_target,
                        target, p["issue_key"],
                        attachment["_content"], attachment["filename"], attachment["content_type"],
                    )
                except JiraTargetResolutionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"Jira attachment upload could not be verified: {exc}") from exc
                matched = next(
                    (item for item in uploaded
                     if item.get("filename") == attachment["filename"]
                     and int(item.get("size", -1)) == attachment["size"]),
                    None,
                )
                delivery_result = verified_result(
                    target,
                    requested={"operation": "attach_file", "issue_key": p["issue_key"],
                               "filename": attachment["filename"], "size": attachment["size"],
                               "sha256": attachment["sha256"]},
                    applied={"issue_key": p["issue_key"], "attachment_id": (matched or {}).get("id", "")},
                    verified={"attachment_id": (matched or {}).get("id", ""), "filename": attachment["filename"],
                              "size": attachment["size"], "sha256": attachment["sha256"],
                              "metadata_match": bool(matched)},
                )
                delivery_result["ok"] = True if matched else "partial"
                if not matched:
                    delivery_result["warning"] = (
                        "Jira returned no attachment metadata matching the approved filename and size."
                    )

        elif dtype == "jira-comment":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                atlassian_mcp_jira_call,
                verified_result,
            )
            from skills.jira.tools import _build_adf_comment

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            issue_key = str(p.get("issue_key", ""))
            comment_text = str(p.get("comment", ""))

            fallback_note = None

            async def _atlassian_mcp_comment(atlassian_mcp_target):
                raw = await _run_sync(atlassian_mcp_jira_call, atlassian_mcp_target, "add_comment", {
                    "issueIdOrKey": issue_key,
                    "commentBody": comment_text,
                    "contentFormat": "markdown",
                })
                return raw.get("data", raw) if isinstance(raw, dict) else {}

            try:
                if target.adapter == "atlassian-mcp":
                    created = await _atlassian_mcp_comment(target)
                else:
                    body_value = _build_adf_comment(comment_text) if target.is_cloud else comment_text
                    created, target, fallback_note = await _write_with_atlassian_mcp_fallback(
                        target,
                        lambda: jira_api_for_target(target, "POST", f"issue/{issue_key}/comment", {"body": body_value}),
                        _atlassian_mcp_comment,
                    )
                comment_id = str(created.get("id") or created.get("commentId") or "")
                if target.adapter == "atlassian-mcp":
                    read_back = await _read_issue(target, issue_key)
                else:
                    read_back = await _run_sync(jira_api_for_target, target, "GET", f"issue/{issue_key}?fields=comment")
            except JiraTargetResolutionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Jira comment could not be verified: {exc}") from exc

            comments = ((read_back.get("fields") or {}).get("comment") or {}).get("comments", [])
            found = bool(comment_id) and any(
                str(item.get("id", "")) == comment_id for item in comments if isinstance(item, dict)
            )
            delivery_result = verified_result(
                target,
                requested={"operation": "add_comment", "issue_key": issue_key, "comment": comment_text},
                applied={"issue_key": issue_key, "comment_id": comment_id},
                verified={"comment_id": comment_id, "present": found},
            )
            delivery_result["ok"] = True if found else "partial"
            delivery_result["navigate_to"] = {"app": "jira", "url": target.issue_url(issue_key)}
            if fallback_note:
                delivery_result["fallback"] = fallback_note

        elif dtype == "jira-transition":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                atlassian_mcp_jira_call,
                verified_result,
            )

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            issue_key = str(p.get("issue_key", ""))
            comment_warning = ""

            try:
                if target.adapter == "atlassian-mcp":
                    payload = p["payload"]
                    transition_id = str((payload.get("transition") or {}).get("id") or "")
                    if not transition_id:
                        raise HTTPException(status_code=400, detail="Jira transition draft is missing the transition ID.")
                    arguments = {"issueIdOrKey": issue_key, "transitionId": transition_id}
                    if payload.get("fields"):
                        arguments["fields"] = payload["fields"]
                    await _read_issue(target, issue_key)
                    await _run_sync(atlassian_mcp_jira_call, target, "transition_issue", arguments)
                    # Atlassian MCP may drop a comment sent inside the transition, so it goes through the comment tool.
                    comments = (payload.get("update") or {}).get("comment") or []
                    comment_body = str(((comments[0] if comments else {}).get("add") or {}).get("body") or "")
                    if comment_body:
                        try:
                            await _run_sync(atlassian_mcp_jira_call, target, "add_comment", {
                                "issueIdOrKey": issue_key, "commentBody": comment_body, "contentFormat": "markdown",
                            })
                        except Exception as exc:
                            _log.warning("Atlassian MCP comment on %s failed after its transition: %s", issue_key, exc)
                            comment_warning = f"The status changed, but the comment could not be added: {exc}"
                else:
                    await _run_sync(jira_api_for_target, target, "GET", f"issue/{issue_key}?fields=status")
                    await _run_sync(jira_api_for_target, target, "POST", f"issue/{issue_key}/transitions", p["payload"])
                read_back = await _read_issue(target, issue_key)
            except JiraTargetResolutionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except HTTPException:
                raise
            except Exception as exc:
                _log.warning("Jira transition on %s could not be verified: %s", issue_key, exc)
                raise HTTPException(status_code=502, detail=f"Jira transition could not be verified: {exc}") from exc

            status = ((read_back.get("fields") or {}).get("status") or {}).get("name", "")
            expected_status = str(p.get("expected_status") or p.get("transition_name", ""))
            matched = status.lower() == expected_status.lower()
            delivery_result = verified_result(
                target,
                requested={"operation": "transition", "issue_key": issue_key,
                           "transition": p.get("transition_name", ""), "expected_status": expected_status},
                applied={"issue_key": issue_key, "transition": p.get("transition_name", "")},
                verified={"status": status, "expected_status": expected_status, "matched": matched},
            )
            delivery_result["ok"] = True if matched and not comment_warning else "partial"
            delivery_result["navigate_to"] = {"app": "jira", "url": target.issue_url(issue_key)}
            if comment_warning:
                delivery_result["warning"] = comment_warning

        elif dtype == "jira-link":
            from skills.jira.api import jira_api_for_target
            from skills.jira.mutations import (
                JiraTargetResolutionError,
                atlassian_mcp_jira_call,
                verified_result,
            )

            _jira_tab_guard(p, body)
            target = await _run_sync(_jira_get_target, p, body)
            issue_key = str(p.get("issue_key", ""))
            other_key = str(p.get("other_key", ""))
            link_type = str(p.get("link_type", ""))

            try:
                await _read_issue(target, issue_key)   # pre-read confirms issue exists
                fallback_note = None

                async def _atlassian_mcp_link(atlassian_mcp_target):
                    payload_raw = p.get("payload") or {}
                    atlassian_mcp_inward = str((payload_raw.get("inwardIssue") or {}).get("key", "") or other_key)
                    atlassian_mcp_outward = str((payload_raw.get("outwardIssue") or {}).get("key", "") or issue_key)
                    return await _run_sync(atlassian_mcp_jira_call, atlassian_mcp_target, "create_link", {
                        "inwardIssue": atlassian_mcp_inward,
                        "outwardIssue": atlassian_mcp_outward,
                        "type": link_type,
                    })

                if target.adapter == "atlassian-mcp":
                    await _atlassian_mcp_link(target)
                else:
                    _, target, fallback_note = await _write_with_atlassian_mcp_fallback(
                        target,
                        lambda: jira_api_for_target(target, "POST", "issueLink", p["payload"]),
                        _atlassian_mcp_link,
                    )
                read_back = await _read_issue(target, issue_key)
            except JiraTargetResolutionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Jira link could not be verified: {exc}") from exc

            links = ((read_back.get("fields") or {}).get("issuelinks") or [])
            before_ids = {str(lid) for lid in p.get("before_link_ids", [])}
            matched_link = next(
                (lnk for lnk in links if
                 isinstance(lnk, dict)
                 and str(lnk.get("id", "")) not in before_ids
                 and lnk.get("type", {}).get("name", "").lower() == link_type.lower()
                 and (lnk.get("inwardIssue", {}).get("key") == other_key
                      or lnk.get("outwardIssue", {}).get("key") == other_key)),
                None,
            )
            delivery_result = verified_result(
                target,
                requested={"operation": "link_issues", "issue_key": issue_key,
                           "other_key": other_key, "link_type": link_type},
                applied={"issue_key": issue_key, "other_key": other_key,
                         "link_id": (matched_link or {}).get("id", "")},
                verified={"link_id": (matched_link or {}).get("id", ""), "link_present": bool(matched_link)},
            )
            delivery_result["ok"] = True if matched_link else "partial"
            delivery_result["navigate_to"] = {"app": "jira", "url": target.issue_url(issue_key)}
            if fallback_note:
                delivery_result["fallback"] = fallback_note

        elif dtype == "calendar-event":
            from skills.calendar.events import NoAttendeesError, create_meeting

            try:
                result = await _run_sync(create_meeting, p, deliver=True)
            except NoAttendeesError as e:
                raise HTTPException(status_code=400, detail=str(e))
            delivery_result = {
                "ok": True,
                "sent_to": (p.get("attendees") or []) + (p.get("optional_attendees") or []),
                "event_id": (result or {}).get("id", ""),
            }

        elif dtype == "calendar-update":
            from skills.calendar.tools import EventChangedError, apply_calendar_update

            try:
                applied = await _run_sync(
                    apply_calendar_update,
                    p["event_id"],
                    p["payload"],
                    p.get("notify", "All"),
                    p.get("timezone", ""),
                    p.get("fingerprint"),
                )
            except EventChangedError as e:
                raise HTTPException(status_code=409, detail=str(e))
            delivery_result = {"ok": True, **applied}

        elif dtype == "calendar-cancel":
            from skills.calendar.tools import apply_calendar_cancel

            cancelled = await _run_sync(
                apply_calendar_cancel, p["event_id"], p.get("comment", ""), p.get("delete_series", False)
            )
            if not cancelled.get("deleted"):
                refused = cancelled.get("not_found") or cancelled.get("organizer_required")
                raise HTTPException(
                    status_code=409 if refused else 502,
                    detail=cancelled.get("error") or "The meeting was not cancelled.",
                )
            delivery_result = {"ok": True, **cancelled}

        # â”€â”€ Calendar (Google Workspace MCP) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        elif dtype in ("calendar-write", "jira-mcp-write"):
            from mcp.manager import _load_connections, _client_for

            conn_id = p.get("connection_id", "")
            tool_name = p.get("tool", "")
            tool_args = p.get("arguments", {}) or {}
            if not conn_id or not tool_name:
                raise HTTPException(status_code=400, detail="Draft missing connection_id or tool")
            conn = next((c for c in _load_connections() if c.get("id") == conn_id), None)
            if conn is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Connection '{conn_id}' no longer exists â€” reconnect and try again.",
                )
            client = None
            try:
                # HTTP MCP clients call asyncio.run() internally, which fails on this event loop.
                client = await _run_sync(_client_for, conn, pooled=False)
                raw = await _run_sync(client.call, tool_name, tool_args)
                delivery_result = {"ok": True, "result": raw if raw else "ok", "tool": tool_name}
            finally:
                if client is not None:
                    close = getattr(client, "close", None)
                    if close:
                        try:
                            close()
                        except Exception:
                            pass

        else:
            raise HTTPException(status_code=400, detail=f"Unknown draft type: {dtype}")

    except HTTPException:
        # release_claim_for_retry (not mark_status) so a concurrent
        # open_draft_in_outlook that already flipped this draft to
        # "handed_off" isn't clobbered back to "pending" (PR #58 review).
        # Only mirror "pending" durably if the release actually happened —
        # release_claim_for_retry no-ops (returns False) when a concurrent
        # handoff already claimed the draft, and the durable status must
        # reflect that real "handed_off" state, not be clobbered to "pending".
        if release_claim_for_retry(draft_id):
            await _sync_task_draft_status(draft_id, "pending")
        raise
    except Exception as e:
        if release_claim_for_retry(draft_id):
            await _sync_task_draft_status(draft_id, "pending")
        raise HTTPException(status_code=500, detail=str(e))

    pop_draft(draft_id)
    # "sent" is written only here, durably — pop_draft() just deleted the
    # only in-memory record, so this durable row becomes the sole remaining
    # evidence of what happened when the task is opened again later (issue #54).
    await _sync_task_draft_status(draft_id, "sent")

    _nav_app = {
        "email-reply": "outlook",
        "email-forward": "outlook",
        "email-send": "outlook",
        "slack-post": "slack",
        "slack-dm": "slack",
        "slack-announce": "slack",
        "teams-message": "teams",
    }.get(dtype)
    if _nav_app:
        _nav: dict = {"app": _nav_app}
        if _nav_app == "slack":
            _channel_id = delivery_result.get("channel_id") or p.get("channel_id")
            if _channel_id:
                _nav["channel_id"] = _channel_id
            if delivery_result.get("thread_ts"):
                _nav["thread_ts"] = delivery_result["thread_ts"]
        elif _nav_app == "teams":
            _chat_id = delivery_result.get("chat_id") or p.get("chat_id")
            if _chat_id:
                _nav["chat_id"] = _chat_id
        delivery_result["navigate_to"] = _nav

    return delivery_result


# â”€â”€ open_draft_in_outlook â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _calendar_compose_url(params: dict) -> str:
    query = {
        "path": "/calendar/action/compose",
        "rru": "addevent",
        "subject": params.get("subject", ""),
        "startdt": params.get("start", ""),
        "enddt": params.get("end", ""),
        "body": params.get("body", ""),
        "location": params.get("location", ""),
        "online": "1" if params.get("teams") else "",
        "to": ";".join((params.get("attendees") or []) + (params.get("optional_attendees") or [])),
    }
    qs = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in query.items() if v)
    return f"https://outlook.office.com/calendar/0/deeplink/compose?{qs}"


@router.post("/api/drafts/{draft_id}/skip", dependencies=[Depends(verify_csrf)])
async def skip_draft(draft_id: str):
    """The user decided not to send a draft. It can never be sent after this."""
    from skills._drafts import claim_for_sending, get_draft, pop_draft, release_claim_for_retry

    await _ensure_draft_loaded(draft_id)
    # The same claim Approve takes, so a draft is either sent or skipped, never both.
    if claim_for_sending(draft_id) is None:
        if get_draft(draft_id) is None:
            raise HTTPException(status_code=404, detail="This draft is no longer available.")
        raise HTTPException(status_code=409, detail="This draft is already being sent or was opened elsewhere.")
    try:
        import task_drafts

        await task_drafts.sync_status(draft_id, "skipped")
    except Exception:
        release_claim_for_retry(draft_id)
        raise HTTPException(status_code=500, detail="Gator could not skip this draft. Try again.")
    pop_draft(draft_id)
    return {"ok": True}


@router.post("/api/drafts/{draft_id}/open-in-outlook", dependencies=[Depends(verify_csrf)])
async def open_draft_in_outlook(draft_id: str, body: dict = None):
    """Create a real OWA draft from a pending Gator draft and return its URL.

    Optional body: { "edited_message": "user-edited text" } uses the same
    per-draft routing as approve_draft so approval-card edits survive handoff.

    claim_for_handoff reserves the draft (pending -> handing_off) BEFORE any
    Graph call is made, exactly mirroring how approve_draft's
    claim_for_sending reserves "sending" before its own Graph call. This is
    what makes the two operations mutually exclusive: whichever claims first
    locks the other out before either has created its external side effect,
    not after. Once the OWA draft is created, complete_handoff finalizes the
    Gator draft as "handed_off": it stays visible so the UI can explain why,
    but is now permanently unclaimable by approve_draft. Without claiming
    first, a concurrent Approve could slip in and deliver via Gator in the
    gap before the native draft's creation was ever recorded, producing both
    a sent Gator message and an independently sendable OWA draft (PR #58
    review, round 2).

    PR #58 review, round 3: reply/forward create the native draft first and
    only patch its body afterward (to quote/forward the original content). If
    that later GET/PATCH fails, the native draft still exists -- releasing
    the claim back to "pending" would let Approve deliver a second,
    independent message via Gator. So the except blocks below must not
    blindly abort: once msg_id has been assigned from a successful create
    call, the native draft is known to exist and the claim must resolve to
    "handed_off" (terminal), never back to "pending".

    PR #58 review, round 4: the same ambiguity applies to the *creation* call
    itself failing with a bare network error (no HTTP response ever received,
    e.g. a timeout -- GraphAPIError.status_code left at its 0 default, see
    graph_client.py's _request retry loop) or with a 5xx/gateway status. In
    both cases Graph, or a proxy in front of it, may have processed the
    request before the client saw the failure, and the retries _request
    already performed only widen that window. Only a definitive client-side
    rejection (a real, non-5xx status -- the request was refused before Graph
    did anything) is safe to release back to "pending"; status_code == 0 or
    >= 500 is treated as "maybe created" and resolved as a terminal handoff
    instead, same as a known msg_id.
    """
    from skills._drafts import get_draft, claim_for_handoff, abort_handoff, complete_handoff

    msg_id = ""

    await _ensure_draft_loaded(draft_id)
    draft = get_draft(draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Draft not found or expired.")

    dtype = draft["type"]

    if dtype not in ("email-send", "email-reply", "email-forward", "calendar-event", "calendar-update"):
        raise HTTPException(
            status_code=400,
            detail=f"Open-in-Outlook not supported for draft type '{dtype}'.",
        )

    calendar_edits = _calendar_edits(body) if dtype == "calendar-event" else {}
    recipient_edits = _reply_recipient_edits(body) if dtype in ("email-reply", "email-send") else {}
    subject_edit = _send_subject_edit(body) if dtype == "email-send" else {}

    claimed = claim_for_handoff(draft_id)
    if claimed is not None:
        await _sync_task_draft_status(draft_id, "handing_off")
    if claimed is None:
        existing = get_draft(draft_id)
        status = existing.get("status") if existing else None
        if status == "sending":
            raise HTTPException(
                status_code=409,
                detail="This draft is currently being sent from Gator. Wait for it to finish first.",
            )
        if status in ("handing_off", "handed_off"):
            raise HTTPException(
                status_code=409,
                detail="This draft has already been opened in Outlook.",
            )
        raise HTTPException(status_code=404, detail="Draft not found or expired.")
    p = claimed["params"]
    if dtype in ("email-reply", "email-send"):
        _reset_header_edits(claimed)
    p.update(calendar_edits)
    p.update(recipient_edits)
    p.update(subject_edit)
    if dtype == "email-send":
        _fold_send_recipients(p)

    if dtype == "calendar-update":
        link = p.get("web_link") or ""
        if complete_handoff(draft_id):
            await _sync_task_draft_status(draft_id, "handed_off")
        return {"url": link if link.startswith("https://") else "https://outlook.office.com/calendar"}

    if dtype == "calendar-event" and (p.get("recurrence") or p.get("optional_attendees")):
        # Outlook's compose link cannot carry a recurrence or mark attendees optional,
        # so the event is created as an unsent draft (isDraft) and opened from its webLink.
        try:
            from skills.calendar.events import NoAttendeesError, NotHeldAsDraftError, create_meeting

            created = await _run_sync(create_meeting, p)
        except NotHeldAsDraftError:
            if complete_handoff(draft_id):
                await _sync_task_draft_status(draft_id, "handed_off")
            raise HTTPException(
                status_code=502,
                detail=(
                    "The meeting was created, but Outlook did not keep it as an unsent draft, so "
                    "invites may have gone out. Check your Outlook calendar — Gator will not open it."
                ),
            )
        except NoAttendeesError as e:
            if abort_handoff(draft_id):
                await _sync_task_draft_status(draft_id, "pending")
            raise HTTPException(status_code=400, detail="A recurring meeting needs at least one attendee to open in Outlook as a draft.")
        except Exception as e:
            status_code = getattr(e, "status_code", None)
            if isinstance(status_code, int) and (status_code == 0 or status_code >= 500):
                if complete_handoff(draft_id):
                    await _sync_task_draft_status(draft_id, "handed_off")
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"Outlook may already have created a draft for this meeting, "
                        f"but Gator could not confirm it ({e}). Check your Outlook "
                        "calendar — Send invite is disabled for this meeting to avoid a duplicate."
                    ),
                )
            if abort_handoff(draft_id):
                await _sync_task_draft_status(draft_id, "pending")
            raise HTTPException(status_code=500, detail=str(e))
        if complete_handoff(draft_id):
            await _sync_task_draft_status(draft_id, "handed_off")
        return {"url": (created or {}).get("webLink") or "https://outlook.office.com/calendar"}

    if dtype == "calendar-event":
        url = _calendar_compose_url(p)
        if complete_handoff(draft_id):
            await _sync_task_draft_status(draft_id, "handed_off")
        return {"url": url}

    if body is not None and "edited_message" in body:
        if dtype == "email-reply":
            p["body"] = body["edited_message"]
        elif dtype == "email-forward":
            p["comment"] = body["edited_message"]
        else:
            p["message"] = body["edited_message"]
    _fold_rich_edits(dtype, p, body)

    try:
        from skills._m365.helpers import get_graph_client

        gc = get_graph_client()

        if dtype == "email-send":
            to_addrs = [a.strip() for a in p.get("to", "").split(",") if a.strip()]
            if not to_addrs:
                raise HTTPException(status_code=400, detail="No recipients in draft.")
            body_content = _email_fragment(p, "message" if "message" in p else "body")
            msg: dict = {
                "subject": p.get("subject", ""),
                "body": {"contentType": "HTML", "content": body_content},
                "toRecipients": [{"emailAddress": {"address": a}} for a in to_addrs],
            }
            if p.get("cc"):
                msg["ccRecipients"] = [{"emailAddress": {"address": a.strip()}} for a in p["cc"].split(",") if a.strip()]
            if p.get("bcc"):
                msg["bccRecipients"] = [{"emailAddress": {"address": a.strip()}} for a in p["bcc"].split(",") if a.strip()]
            created = await _run_sync(gc.post, "/me/messages", msg)
            msg_id = created.get("id", "")

        elif dtype == "email-reply":
            try:
                await _run_sync(gc.get, f"/me/messages/{_eid(p['message_id'])}", {"$select": "id"})
            except Exception:
                if not await _resolve_stored_message_id(gc, p):
                    raise HTTPException(status_code=404, detail="Original message no longer exists.")
            action = "createReplyAll" if p.get("reply_all") else "createReply"
            reply_draft = await _run_sync(gc.post, f"/me/messages/{_eid(p['message_id'])}/{action}", {})
            msg_id = reply_draft.get("id", "")
            body_html = _email_fragment(p, "body")
            quoted_msg = await _run_sync(gc.get, f"/me/messages/{_eid(msg_id)}", {"$select": "body"})
            quoted = (quoted_msg.get("body") or {}).get("content", "")
            await _run_sync(
                gc.patch,
                f"/me/messages/{_eid(msg_id)}",
                {"body": {"contentType": "HTML", "content": body_html + quoted}, **_reply_recipient_patch(p)},
            )

        else:  # email-forward
            try:
                await _run_sync(gc.get, f"/me/messages/{_eid(p['message_id'])}", {"$select": "id"})
            except Exception:
                if not await _resolve_stored_message_id(gc, p):
                    raise HTTPException(status_code=404, detail="Original message no longer exists.")
            fwd_draft = await _run_sync(gc.post, f"/me/messages/{_eid(p['message_id'])}/createForward", {})
            msg_id = fwd_draft.get("id", "")
            to_addrs = [a.strip() for a in p.get("to", "").split(",") if a.strip()]
            update: dict = {"toRecipients": [{"emailAddress": {"address": a}} for a in to_addrs]}
            comment_html = _email_fragment(p, "comment")
            if comment_html:
                forwarded_msg = await _run_sync(gc.get, f"/me/messages/{_eid(msg_id)}", {"$select": "body"})
                forwarded = (forwarded_msg.get("body") or {}).get("content", "")
                update["body"] = {"contentType": "HTML", "content": comment_html + forwarded}
            await _run_sync(gc.patch, f"/me/messages/{_eid(msg_id)}", update)

    except HTTPException:
        if msg_id:
            if complete_handoff(draft_id):
                await _sync_task_draft_status(draft_id, "handed_off")
            raise HTTPException(
                status_code=502,
                detail=(
                    "A native Outlook draft was created, but Gator could not "
                    "finish preparing it. Check Outlook directly — Approve is "
                    "disabled for this message to avoid a duplicate send."
                ),
            )
        if abort_handoff(draft_id):
            await _sync_task_draft_status(draft_id, "pending")
        raise
    except Exception as e:
        status_code = getattr(e, "status_code", None)
        side_effect_uncertain = bool(msg_id) or (
            isinstance(status_code, int) and (status_code == 0 or status_code >= 500)
        )
        if side_effect_uncertain:
            if complete_handoff(draft_id):
                await _sync_task_draft_status(draft_id, "handed_off")
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Outlook may already have created a native draft for this "
                    f"message, but Gator could not confirm or finish it ({e}). "
                    "Check Outlook directly — Approve is disabled for this "
                    "message to avoid a duplicate send."
                ),
            )
        if abort_handoff(draft_id):
            await _sync_task_draft_status(draft_id, "pending")
        raise HTTPException(status_code=500, detail=str(e))

    if complete_handoff(draft_id):
        await _sync_task_draft_status(draft_id, "handed_off")
    enc = quote(msg_id, safe="")
    return {"url": f"https://outlook.office.com/mail/drafts/id/{enc}"}
