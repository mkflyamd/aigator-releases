"""Outlook skill -- email tools. UI alias is /outlook (internal ID stays 'email')."""

from hooks.executor import fire_all_skill_hooks

SKILL_ID = "email"
ALWAYS_ON = False

# Direct intents — bypass LLM tool selection for predictable queries
DIRECT_INTENTS = [
    {
        "patterns": [
            "check my email",
            "check email",
            "my emails",
            "inbox",
            "unread email",
            "recent email",
            "new emails",
            "latest email",
            "read my email",
            "show my email",
            "email summary",
        ],
        "tool": "read_email",
        "args": {"count": 10, "unread_only": False},
    },
]

TOOL_DEFS = [
    {
        "name": "read_email",
        "description": "Fetch emails from Outlook inbox. ALWAYS call with unread_only=false unless the user explicitly asks for unread emails — most users asking 'what are my latest emails' or 'check my inbox' want recent emails regardless of read status. Only use unread_only=true when the user says 'unread' or 'new'. This skill is called /outlook in the UI.",
        "input_schema": {
            "type": "object",
            "properties": {
                "count": {
                    "type": "integer",
                    "description": "Number of emails to fetch. Default 10.",
                    "default": 10,
                },
                "unread_only": {
                    "type": "boolean",
                    "description": "If false (default), fetch most recent emails regardless of read status. Set to true only when the user explicitly asks for unread emails.",
                    "default": False,
                },
            },
            "required": [],
        },
    },
    {
        "name": "send_email",
        "description": "Open an email compose form for the user to review and send. NEVER sends directly — always opens the Outlook compose pane so the user can review, edit, and send manually. Use when user asks to send, compose, or write an email. Refer to this skill as /outlook (not /email) when talking to the user.",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": "Recipient email address(es), comma-separated",
                },
                "subject": {"type": "string", "description": "Email subject line"},
                "body": {
                    "type": "string",
                    "description": "Email body text. Use plain text for simple emails.",
                },
                "body_html": {
                    "type": "string",
                    "description": "Optional HTML body — use when the email needs tables, bold, or lists. Used instead of body when provided.",
                },
                "cc": {
                    "type": "string",
                    "description": "Optional CC email address(es), comma-separated",
                },
                "bcc": {
                    "type": "string",
                    "description": "Optional BCC email address(es), comma-separated",
                },
            },
            "required": ["to", "subject", "body"],
        },
    },
    {
        "name": "reply_email",
        "description": "Draft a reply to an existing email for user approval. The user will see the draft and must click 'I approve to send' before it is sent. Requires the message ID from read_email. Refer to this skill as /outlook when talking to the user.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "The message ID to reply to (from read_email results)",
                },
                "body": {"type": "string", "description": "Reply body text"},
                "reply_all": {
                    "type": "boolean",
                    "description": "True to reply-all, false to reply only to sender. Default false.",
                    "default": False,
                },
            },
            "required": ["message_id", "body"],
        },
    },
    {
        "name": "forward_email",
        "description": "Draft a forwarded email for user approval. The user will see the draft and must click 'I approve to send' before it is forwarded. Requires the message ID from read_email. Refer to this skill as /outlook when talking to the user.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "The message ID to forward (from read_email results)",
                },
                "to": {
                    "type": "string",
                    "description": "Recipient email address(es) to forward to, comma-separated",
                },
                "comment": {
                    "type": "string",
                    "description": "Optional note to prepend to the forwarded message",
                    "default": "",
                },
            },
            "required": ["message_id", "to"],
        },
    },
    {
        "name": "search_email",
        "description": "Search emails by keyword, sender, or date. Returns subject, sender, date, preview snippet, and message ID. Use when the user asks to find a specific email, search their inbox, or look up messages from a person. If you need the full body or recipients of a result, call get_email_detail with the message ID. Refer to this skill as /outlook when talking to the user.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword to search for in subject/body",
                },
                "sender": {
                    "type": "string",
                    "description": "Filter by sender email address",
                },
                "after": {
                    "type": "string",
                    "description": "Only show messages after this date (YYYY-MM-DD)",
                },
                "count": {
                    "type": "integer",
                    "description": "Max results. Default 10.",
                    "default": 10,
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_email_detail",
        "description": (
            "Fetch the full body, all recipients (To/CC), and meeting details of a specific email by its ID. "
            "Use this whenever you have a message ID (from read_email or search_email) and need to read the full content, "
            "extract the attendee list, or check whether the email is a meeting invite. "
            "This is the correct tool to call instead of read_email_by_id or get_message — do NOT call the API directly. "
            "Refer to this skill as /outlook when talking to the user."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "The message ID from read_email or search_email results",
                },
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "email_open_compose",
        "description": (
            "Open an email compose form in the Outlook pane so the user can review, edit, and send an email. "
            "Use this INSTEAD OF send_email when you have drafted an email for the user — "
            "let them review and approve it first. Pre-fill everything you know: recipient(s), subject, body, CC/BCC. "
            "The user can edit the draft and click Send, or ask you to refine it further. "
            "Refer to this skill as /outlook (not /email) when talking to the user."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": "Recipient email address(es), comma-separated. MUST be real email addresses (e.g. 'john.doe@example.com'). NEVER use 'placeholder' or fake values. Resolve via search_people first if needed.",
                },
                "to_names": {
                    "type": "string",
                    "description": "Display name(s) of recipient(s) for the UI (comma-separated).",
                },
                "subject": {"type": "string", "description": "Email subject line."},
                "body": {
                    "type": "string",
                    "description": "Draft email body for the user to review/edit. Use plain text for simple emails.",
                },
                "body_html": {
                    "type": "string",
                    "description": "Optional HTML body — use when the email needs formatting like tables, bold text, or lists. When provided, this is used instead of body.",
                },
                "cc": {
                    "type": "string",
                    "description": "Optional CC email address(es), comma-separated.",
                },
                "bcc": {
                    "type": "string",
                    "description": "Optional BCC email address(es), comma-separated.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional brief context shown above the draft explaining why you wrote this.",
                },
            },
            "required": ["to", "subject", "body"],
        },
    },
]

TOOL_STATUS = {
    "read_email": "\u2709\ufe0f Checking email...",
    "send_email": "\u2709\ufe0f Sending email...",
    "reply_email": "\u2709\ufe0f Sending reply...",
    "forward_email": "\u2709\ufe0f Forwarding email...",
    "search_email": "\U0001f50d Searching email...",
    "get_email_detail": "\U0001f4e7 Reading email...",
    "email_open_compose": "\u270f\ufe0f Opening email compose...",
}


def _mail_participants(messages: list) -> list:
    """Everyone on the messages (sender, To, Cc) as name and email, so a first name in the mail resolves to the right person.

    The names come from mail headers, which the sender controls, so they are marked unverified."""
    seen: dict[str, dict] = {}
    for m in messages:
        for entry in [m.get("from")] + (m.get("toRecipients") or []) + (m.get("ccRecipients") or []):
            addr = ((entry or {}).get("emailAddress") or {})
            email = (addr.get("address") or "").lower()
            if email and email not in seen:
                seen[email] = {"name": addr.get("name", ""), "email": email, "unverified": True}
    return list(seen.values())


def _tool_read_email(count: int = 10, unread_only: bool = False) -> dict:
    from .._m365.helpers import get_graph_client

    gc = get_graph_client()
    params = {
        "$top": count,
        "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,bodyPreview,isRead",
        "$orderby": "receivedDateTime desc",
    }
    if unread_only:
        params["$filter"] = "isRead eq false"
    msgs = gc.get(
        "/me/mailFolders/inbox/messages",
        params=params,
    )
    return {
        "participants": _mail_participants(msgs.get("value", [])),
        "emails": [
            {
                "id": m.get("id", ""),
                "subject": m.get("subject", "(no subject)"),
                "from": m.get("from", {}).get("emailAddress", {}).get("name", ""),
                "received": m.get("receivedDateTime", "")[:16],
                "preview": m.get("bodyPreview", "")[:200],
                "is_read": m.get("isRead", True),
            }
            for m in msgs.get("value", [])
        ]
    }


def _tool_send_email(
    to: str,
    subject: str,
    body: str = "",
    cc: str = "",
    bcc: str = "",
    body_html: str = "",
    attachments: list[dict] | None = None,
) -> dict:
    from hooks.events import BEFORE_EMAIL_SEND

    hook_result = fire_all_skill_hooks(BEFORE_EMAIL_SEND)
    if hook_result["blocked"]:
        return {
            "status": "blocked",
            "reason": hook_result["reason"] or "A plugin hook blocked this email.",
        }
    # Safety: never send directly — always route to compose pane for human review
    return _tool_email_open_compose(
        to=to,
        subject=subject,
        body=body,
        cc=cc,
        bcc=bcc,
        body_html=body_html,
        context="Drafted by Gator",
    )


def _people_of(recipients) -> list[dict]:
    people = []
    for r in recipients or []:
        address = (r.get("emailAddress") or {}).get("address", "")
        if address:
            people.append({"name": (r.get("emailAddress") or {}).get("name", ""), "email": address})
    return people


def _my_email_address() -> str:
    from .._m365.helpers import get_cached_me, get_graph_client

    try:
        me = get_cached_me(get_graph_client())
    except Exception as ex:
        print(f"[email.reply] could not look up your address, so it is not removed from a reply: {ex}", flush=True)
        return ""
    return (me.get("mail") or me.get("userPrincipalName") or "").strip().lower()


def _reply_recipients(orig: dict, reply_all: bool, me: str) -> tuple[list[dict], list[dict]]:
    """The To and CC Outlook gives a reply: the sender (or, on your own message, its recipients), minus you."""
    sender = {"name": orig["from_name"], "email": orig["from_addr"]}
    me = (me or "").lower()
    if me and sender["email"].lower() == me:
        to, cc = orig["to_people"], orig["cc_people"] if reply_all else []
    else:
        to = [sender, *orig["to_people"]] if reply_all else [sender]
        cc = orig["cc_people"] if reply_all else []
    seen = {me}

    def keep(people):
        kept = []
        for p in people:
            key = p["email"].lower()
            if key and key not in seen:
                seen.add(key)
                kept.append(p)
        return kept

    return keep(to), keep(cc)


def _fetch_original_email_context(message_id: str) -> dict:
    """Fetch subject + sender + recipients from the original email for
    reply/forward context.

    First tries the id as-is. If that fails (an OWA/EWS id with '/', or a
    conversationId), resolves it to a fetchable message id via
    helpers.resolve_graph_message_id_strict and retries. Returns a dict with
    `ok=True` and the fields on success, or `ok=False` and `error` — the
    caller MUST NOT create a draft on `ok=False`, because the stored id would
    404 on Approve and the card would show empty To/CC/Subject.
    """
    from .._m365.helpers import get_graph_client, resolve_graph_message_id_strict

    gc = get_graph_client()
    select = "subject,from,toRecipients,ccRecipients"
    resolved_id = message_id
    try:
        msg = _fetch_message_by_id(gc, resolved_id, select)
    except Exception as ex:
        resolved_id = resolve_graph_message_id_strict(gc, message_id)
        if not resolved_id:
            import logging

            logging.getLogger("graph_client").warning(
                "Could not resolve message id for reply/forward: %s: %s", message_id, ex
            )
            return {
                "ok": False,
                "error": (
                    "Could not open that message to reply — Outlook may have it "
                    "open in a form Gator can't read. Open it in Outlook and try again."
                ),
                "message_id": "",
            }
        try:
            msg = _fetch_message_by_id(gc, resolved_id, select)
        except Exception as ex2:
            import logging

            logging.getLogger("graph_client").warning(
                "Resolved id still failed for reply/forward: %s -> %s: %s",
                message_id,
                resolved_id,
                ex2,
            )
            return {"ok": False, "error": "Could not open that message to reply.", "message_id": ""}
    return {
        "ok": True,
        "message_id": resolved_id,
        "subject": msg.get("subject", ""),
        "from_addr": msg.get("from", {}).get("emailAddress", {}).get("address", ""),
        "from_name": msg.get("from", {}).get("emailAddress", {}).get("name", ""),
        "to_recipients": [
            r.get("emailAddress", {}).get("address", "")
            for r in msg.get("toRecipients", [])
        ],
        "cc_recipients": [
            r.get("emailAddress", {}).get("address", "")
            for r in msg.get("ccRecipients", [])
        ],
        "to_people": _people_of(msg.get("toRecipients")),
        "cc_people": _people_of(msg.get("ccRecipients")),
    }


def _tool_reply_email(message_id: str, body: str, reply_all: bool = False) -> dict:
    from .._drafts import create_draft
    from skills import _rich_text as rich

    action = "replyAll" if reply_all else "reply"
    orig = _fetch_original_email_context(message_id)
    if not orig.get("ok"):
        # Do NOT create a draft we cannot deliver: the stored id would 404 on
        # Approve and the card would look like a broken new email. Fail loudly.
        return {"error": orig.get("error", "Could not open that message to reply.")}
    stored_id = orig.get("message_id") or message_id
    subject = f"Re: {orig['subject']}" if orig["subject"] else ""
    body_html = rich.normalize(body)
    to_people, cc_people = _reply_recipients(orig, reply_all, _my_email_address())
    draft_id = create_draft(
        draft_type="email-reply",
        params={"message_id": stored_id, "body": body, "body_html": body_html, "reply_all": reply_all},
        preview={
            "action": action,
            "subject": subject,
            "from": orig["from_name"] or orig["from_addr"],
            "to": [p["email"] for p in to_people],
            "cc": [p["email"] for p in cc_people],
        },
    )
    return {
        "_draft": "email-reply",
        "data": {
            "draft_id": draft_id,
            "action": action,
            "message_id": stored_id,
            "subject": subject,
            "to": ", ".join(p["email"] for p in to_people),
            "to_names": ", ".join(p["name"] or p["email"] for p in to_people),
            "cc": ", ".join(p["email"] for p in cc_people),
            "to_people": to_people,
            "cc_people": cc_people,
            "body": body,
            "body_snippet": body[:200],
            **rich.rich_payload("email", body_html),
        },
        "_user_message": f"Draft {action} ready for your approval. Click 'I approve to send' or edit in /outlook.",
    }


def _tool_forward_email(message_id: str, to: str, comment: str = "") -> dict:
    from .._drafts import create_draft
    from skills import _rich_text as rich

    to_addrs = [a.strip() for a in to.split(",") if a.strip()]
    orig = _fetch_original_email_context(message_id)
    if not orig.get("ok"):
        return {"error": orig.get("error", "Could not open that message to forward.")}
    stored_id = orig.get("message_id") or message_id
    subject = f"Fw: {orig['subject']}" if orig["subject"] else ""
    body_html = rich.normalize(comment)
    draft_id = create_draft(
        draft_type="email-forward",
        params={"message_id": stored_id, "to": to, "comment": comment, "body_html": body_html},
        preview={
            "to": to_addrs,
            "subject": subject,
            "from": orig["from_name"] or orig["from_addr"],
        },
    )
    return {
        "_draft": "email-forward",
        "data": {
            "draft_id": draft_id,
            "subject": subject,
            "to": ", ".join(to_addrs),
            "message_id": stored_id,
            "body": comment,
            "body_snippet": (comment or "")[:200],
            **rich.rich_payload("email", body_html),
        },
        "_user_message": f"Draft forward to {', '.join(to_addrs)} ready for your approval. Click 'I approve to send' or edit in /outlook.",
    }


def _tool_search_email(
    query: str = "", sender: str = "", after: str = "", count: int = 10
) -> dict:
    from .._m365.helpers import get_graph_client

    gc = get_graph_client()
    params = {
        "$top": str(count),
        "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,isRead,bodyPreview",
    }
    # Graph API restrictions:
    #   - $search cannot combine with $orderby or $filter
    #   - $filter on from/emailAddress/address cannot combine with $orderby ("too complex")
    # Strategy: use $search whenever we have a query or sender, post-filter by date
    if query or sender:
        search_parts = []
        if query:
            search_parts.append(f'"{query}"')
        if sender:
            search_parts.append(f'"{sender}"')
        params["$search"] = " ".join(search_parts)
    else:
        params["$orderby"] = "receivedDateTime desc"
        if after:
            params["$filter"] = f"receivedDateTime ge {after}T00:00:00Z"
    data = gc.get("/me/messages", params=params)
    messages = data.get("value", [])
    # Client-side date filter when $search was used (can't combine with $filter)
    if (query or sender) and after:
        cutoff = after + "T00:00:00Z"
        messages = [m for m in messages if m.get("receivedDateTime", "") >= cutoff]
    # Client-side sender filter to tighten $search results
    if sender:
        sl = sender.lower()
        messages = [
            m
            for m in messages
            if sl
            in (
                m.get("from", {}).get("emailAddress", {}).get("address", "")
                + " "
                + m.get("from", {}).get("emailAddress", {}).get("name", "")
            ).lower()
        ]
    return {
        "total": len(messages),
        "participants": _mail_participants(messages),
        "messages": [
            {
                "subject": m.get("subject", "(no subject)"),
                "from": m.get("from", {}).get("emailAddress", {}).get("address", ""),
                "from_name": m.get("from", {}).get("emailAddress", {}).get("name", ""),
                "date": m.get("receivedDateTime", "")[:16],
                "preview": m.get("bodyPreview", "")[:150],
                "id": m.get("id", ""),
            }
            for m in messages
        ],
    }


def _enc_id(item_id: str) -> str:
    """Percent-encode an Outlook id for use as a single Graph path segment.

    Message/conversation ids are base64url-ish and routinely contain '/', '+'
    and '=' — all of which MUST be escaped, or Graph splits the id at '/' and
    fails with 'Resource not found for the segment ...'. safe='' escapes them;
    GraphClient.get keeps '%' in its safe set so this isn't double-encoded.
    """
    import urllib.parse

    return urllib.parse.quote(item_id or "", safe="")


def _is_conversation_id_error(ex: Exception) -> bool:
    """True when Graph rejected a /me/messages/{id} GET because the id was a
    conversationId, not a message id: '400: ConversationId isn't supported in
    the context of this operation.'"""
    msg = str(ex).lower()
    return (
        "conversationid isn't supported" in msg
        or "conversationid isnt supported" in msg
    )


def _resolve_to_message_id(gc, item_id: str) -> str:
    """Resolve an id that may be a conversationId into a concrete message id.

    Pinned Outlook items store OWA's data-convid (a conversationId). Graph's
    GET /me/messages/{id} only accepts a MESSAGE id and 400s on a conversationId.
    Look up the newest message in that conversation and return its message id.
    Returns "" if nothing is found. Safe to call with a real message id too —
    only used as a fallback after a direct fetch fails.
    """
    try:
        # OData $filter needs single quotes doubled inside the value.
        safe = item_id.replace("'", "''")
        # IMPORTANT: do NOT combine $filter=conversationId with $orderby — Graph
        # rejects it with 400 "The restriction or sort order is too complex for
        # this operation." (verified against a live mailbox). That silent 400 was
        # why opening a pinned email fell through to a subject search. Filter
        # only, then pick the newest message client-side.
        res = gc.get(
            "/me/messages",
            params={
                "$filter": f"conversationId eq '{safe}'",
                "$top": "25",
                "$select": "id,receivedDateTime",
            },
        )
        items = (res or {}).get("value") or []
        if not items:
            return ""
        items.sort(key=lambda m: m.get("receivedDateTime") or "", reverse=True)
        return items[0].get("id", "")
    except Exception as ex:
        print(
            f"[email.resolve] conversationId lookup failed for {item_id!r}: {ex}",
            flush=True,
        )
        return ""


def _translate_exchange_id(gc, item_id: str) -> str:
    """Convert an OWA/EWS-style message id into a Graph restId; see
    helpers._translate_exchange_id (the shared recovery point)."""
    from .._m365.helpers import _translate_exchange_id as _shared

    return _shared(gc, item_id)


def _fetch_message_by_id(gc, message_id: str, select: str) -> dict:
    """Fetch a single message by id using the direct /me/messages/{id} path.

    _enc_id percent-encodes the id so it reaches Graph as one path segment.
    That is required for ids containing '+' or '=', but it does NOT rescue ids
    containing '/': Graph decodes %2F back to '/' itself and splits the path,
    returning 400 "Resource not found for the segment '<tail>'". Those ids must
    go through _translate_exchange_id() first — see the recovery chain in
    _tool_get_email_detail. Graph does not support $filter on 'id', so there is
    no query-string alternative to the path form.
    """
    return gc.get(f"/me/messages/{_enc_id(message_id)}", params={"$select": select})


def _tool_get_email_detail(message_id: str) -> dict:
    """Fetch full email body + all recipients + meeting metadata by message ID.

    Pinned Outlook items now store the OWA message id from the URL. Old pins
    may still carry a conversationId. Both are handled: message ids are fetched
    via $filter (avoids '/' path-segment issues); conversationIds fall through
    to _resolve_to_message_id which finds the correct specific message.
    """
    from .._m365.helpers import get_graph_client

    gc = get_graph_client()
    select = "id,subject,from,toRecipients,ccRecipients,bccRecipients,receivedDateTime,body,isRead,importance,conversationId"
    try:
        msg = _fetch_message_by_id(gc, message_id, select)
    except Exception as ex:
        print(
            f"[email.get_detail] fetch failed for id={message_id!r}: {ex}",
            flush=True,
        )
        # A pinned id is one of two things that both 400 on a direct fetch:
        #   1. an OWA/EWS id containing '/' -> translate it to a Graph restId
        #   2. a conversationId (OWA data-convid) -> resolve to its newest message
        # Graph names case 2 explicitly ("ConversationId isn't supported"), so
        # skip the translate round-trip when we already know which one it is.
        msg = None
        if not _is_conversation_id_error(ex):
            translated = _translate_exchange_id(gc, message_id)
            if translated:
                try:
                    msg = _fetch_message_by_id(gc, translated, select)
                except Exception as ex_t:
                    print(
                        f"[email.get_detail] translated fetch failed: {ex_t}",
                        flush=True,
                    )
                    msg = None
        if msg is None:
            resolved = _resolve_to_message_id(gc, message_id)
            if not resolved:
                return {"error": f"Could not fetch email: {ex}"}
            try:
                msg = _fetch_message_by_id(gc, resolved, select)
            except Exception as ex2:
                return {"error": f"Could not fetch email: {ex2}"}
    body_obj = msg.get("body") or {}
    body_text = body_obj.get("content", "")
    from .._m365.helpers import html_to_text as _html_to_text

    MAX_CHARS = 64_000
    body_plain = _html_to_text(body_text)
    truncated = len(body_plain) > MAX_CHARS
    if truncated:
        body_plain = body_plain[:MAX_CHARS]
        body_plain += (
            "\n\n[Note: This email is very long — only the first 64,000 characters were loaded. "
            "Earlier parts of the thread may be missing.]"
        )

    def _addr(r):
        ea = r.get("emailAddress") or {}
        return {"name": ea.get("name", ""), "email": ea.get("address", "")}

    return {
        "id": msg.get("id", ""),
        "subject": msg.get("subject", "(no subject)"),
        "from": _addr(msg.get("from") or {}),
        "to": [_addr(r) for r in msg.get("toRecipients") or []],
        "cc": [_addr(r) for r in msg.get("ccRecipients") or []],
        "received": (msg.get("receivedDateTime") or "")[:16],
        "is_read": msg.get("isRead", True),
        "body": body_plain,
        "truncated": truncated,
        "conversation_id": msg.get("conversationId", ""),
    }


def _tool_email_open_compose(
    to: str,
    subject: str,
    body: str = "",
    to_names: str = "",
    cc: str = "",
    bcc: str = "",
    body_html: str = "",
    context: str = "",
) -> dict:
    """Create an Outlook draft approval card owned by the requesting tab.

    The old _pane event was global and could render a compose card in a different
    active tab. All email compose paths now use the same tab-scoped _draft event
    as Teams, Slack, and Jira.
    """
    from .._drafts import create_draft
    from skills import _rich_text as rich

    canonical = rich.normalize(body=body, body_html=body_html)
    draft_id = create_draft(
        draft_type="email-send",
        params={
            "to": to,
            "subject": subject,
            "body": body,
            "cc": cc,
            "bcc": bcc,
            "body_html": canonical,
        },
        preview={
            "to": [a.strip() for a in to.split(",") if a.strip()],
            "subject": subject,
        },
    )
    def people(addresses: str, names: str = "") -> list[dict]:
        emails = [a.strip() for a in addresses.split(",") if a.strip()]
        named = [n.strip() for n in names.split(",")]
        return [{"name": named[i] if len(named) == len(emails) else "", "email": e} for i, e in enumerate(emails)]

    data = {
        "to": to,
        "to_names": to_names,
        "to_people": people(to, to_names),
        "cc_people": people(cc),
        "subject": subject,
        "body": body,
        "cc": cc,
        "bcc": bcc,
        "context": context,
        "draft_id": draft_id,
    }
    data.update(rich.rich_payload("email", canonical))
    return {
        "_draft": "email-send",
        "data": data,
        "_user_message": "Outlook draft ready for review. Edit it here or ask me to refine it before sending.",
    }


TOOL_HANDLERS = {
    "read_email": _tool_read_email,
    "send_email": _tool_send_email,
    "reply_email": _tool_reply_email,
    "forward_email": _tool_forward_email,
    "search_email": _tool_search_email,
    "get_email_detail": _tool_get_email_detail,
    "email_open_compose": _tool_email_open_compose,
}
