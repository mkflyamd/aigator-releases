"""Shared Microsoft 365 helpers — GraphClient, token management, HTML conversion."""

import html as _html
import json
import logging
import os
import re
import sys
import importlib.util
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

_SKILLS_DIR = Path(__file__).parent.parent  # web/skills/_m365 -> web/skills


def _secure_store():

    mod = sys.modules.get("secure_store")
    if mod is None:
        try:
            import secure_store as mod  # frozen build / web/ on sys.path
        except ImportError:
            path = Path(__file__).resolve().parents[2] / "secure_store.py"
            spec = importlib.util.spec_from_file_location("secure_store", path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["secure_store"] = mod
            spec.loader.exec_module(mod)
    return mod


# ── GraphClient import ──────────────────────────────────────────────
# The canonical GraphClient lives in web/skills/m365-email/graph_client.py
# We load it dynamically to avoid sys.path pollution.
def _load_graph_client_class():
    gc_path = _SKILLS_DIR / "m365-email" / "graph_client.py"
    spec = importlib.util.spec_from_file_location("graph_client", str(gc_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.GraphClient


GraphClient = _load_graph_client_class()


_gc_instance: object | None = None
_gc_token: str | None = None


def get_graph_client():
    """Return a cached GraphClient using the M365 OAuth token."""
    global _gc_instance
    if _gc_instance is None:
        _gc_instance = GraphClient()
    return _gc_instance


def reset_graph_client() -> None:
    """Invalidate the cached singleton so the next get_graph_client() call
    constructs a fresh GraphClient that reads the newly stored token.
    Call this after a successful complete_auth() to pick up the new token."""
    global _gc_instance
    _gc_instance = None
    from permissions import actions

    actions.forget_own_drive()


_skill_client_class_cache: dict = {}


def get_skill_client(skills_dir: Path):
    """Load a skill-specific GraphClient from its scripts directory (class cached per dir)."""
    key = str(skills_dir)
    if key not in _skill_client_class_cache:
        spec = importlib.util.spec_from_file_location(
            f"graph_client_{skills_dir.name}", str(skills_dir / "graph_client.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _skill_client_class_cache[key] = mod.GraphClient
    return _skill_client_class_cache[key]()


_teams_token_warned = False


def get_teams_token() -> str:
    """Return a Skype-compatible token for Teams/AMS CDN requests.

    Priority:
      1. Browser-extracted token from secure_store (highest fidelity, captures the
         exact token the Teams web app uses — best for image CDN access).
      2. FOCI-derived Skype token from secure_store (written by read_chats.py's FOCI swap;
         valid Skype token, works for asm.skype.com image fetches).
      3. Graph OAuth Bearer token (fallback — works for Graph CDN endpoints
         but NOT for asm.skype.com, which requires a Skype token header).
    """
    global _teams_token_warned
    import time as _t

    _log = logging.getLogger("graph_client")
    # 1. Browser-extracted token
    try:
        d = _secure_store().get_json("graph/teams_token") or {}
        token = d.get("access_token", "")
        expires_at = d.get("expires_at", 0)
        if token and _t.time() < expires_at:
            _teams_token_warned = False
            return token
        if token and not _teams_token_warned:
            _log.warning(
                "Teams browser token expired (expires_at=%s, now=%s) "
                "— checking FOCI skype_token next",
                expires_at,
                int(_t.time()),
            )
            _teams_token_warned = True
    except Exception as ex:
        _log.warning("Failed to read teams token from secure_store: %s", ex)

    # 2. FOCI-derived Skype token (written by read_chats.py after token swap).
    # This is a genuine Skype token — required for asm.skype.com image CDN
    # requests, where a Graph Bearer token returns 401. get_teams_token() was
    # previously unaware of this token, so image fetches always fell through to
    # the Graph token and 401'd on AMS-hosted Teams images.
    try:
        d = _secure_store().get_json("graph/skype_token") or {}
        token = d.get("skype_token", "")
        expires_at = d.get("expires_at", 0)
        if token and _t.time() < expires_at:
            return token
    except Exception as ex:
        _log.warning("Failed to read skype token from secure_store: %s", ex)

    # 3. Graph OAuth Bearer — works for graph.microsoft.com CDN but not AMS.
    return GraphClient().get_token()


def _get_graph_compatible_teams_token() -> str:
    """Return a Graph-audience token for building a Teams GraphClient.

    This is deliberately NOT get_teams_token(): that function's priority 2
    (the FOCI-derived Skype token) has audience api.spaces.skype.com --
    correct for asm.skype.com CDN requests, but Microsoft Graph
    (graph.microsoft.com) rejects it outright with 401 "Issuer claim is
    malformed", since it isn't a Graph-scoped token at all. make_teams_gc()
    builds a GraphClient used for real Graph calls (/me, /users, /chats, ...),
    so it must never pick up that tier.

    Bug this fixes: get_teams_token() gained the Skype-token tier to fix AMS
    image-CDN 401s, but make_teams_gc() reused that same function for its
    access token. When the browser token is absent/expired and the Skype token
    is present and valid (a common combination -- the Skype token is written
    on every Teams chat read via the FOCI swap, the browser token only when the
    browser extension captures one), every Graph call made through
    make_teams_gc() (e.g. tp_teams_new_chat's /me and /users lookups when
    starting a message to someone with no existing chat_id) started failing
    with that same "Issuer claim is malformed" 401 -- even though the recipient
    may be an existing, previously-messaged contact, because the failure is
    keyed on whether chat_id was already known at draft time, not on recipient
    history.

    Priority (mirrors get_teams_token()'s tiers 1 and 3, skipping tier 2):
      1. Browser-extracted token from secure_store, if not expired.
      2. Graph OAuth Bearer via GraphClient().get_token().
    """
    import time as _t

    _log = logging.getLogger("graph_client")
    try:
        d = _secure_store().get_json("graph/teams_token") or {}
        token = d.get("access_token", "")
        expires_at = d.get("expires_at", 0)
        if token and _t.time() < expires_at:
            return token
    except Exception as ex:
        _log.warning("Failed to read teams token from secure_store: %s", ex)

    return GraphClient().get_token()


_teams_gc_instance: object | None = None
_teams_gc_token: str | None = None


def make_teams_gc():
    """GraphClient pre-loaded with a Graph-audience-safe Teams token (cached,
    refreshed on token change).

    Uses _get_graph_compatible_teams_token(), NOT get_teams_token() -- see
    that function's docstring for why: this GraphClient is used for real
    Microsoft Graph calls, which reject the Skype-audience token that
    get_teams_token() can return for AMS CDN image fetches.
    """
    global _teams_gc_instance, _teams_gc_token
    token = _get_graph_compatible_teams_token()
    if _teams_gc_instance is not None and _teams_gc_token == token:
        return _teams_gc_instance
    gc = GraphClient()
    if token:
        gc._access_token = token
        gc._expires_at = float("inf")
    _teams_gc_instance = gc
    _teams_gc_token = token
    return gc


def get_cal_client():
    """Return a calendar-specific GraphClient."""
    cal_dir = _SKILLS_DIR / "m365-calendar" / "scripts"
    return get_skill_client(cal_dir)


import time as _time

_me_cache: dict = {"data": None, "token": None, "ts": 0}
_ME_CACHE_TTL = 300  # 5 minutes


def get_cached_me(gc) -> dict:
    """Return cached /me profile (id, displayName, mail), invalidating on token change or TTL expiry."""
    token = getattr(gc, "_access_token", None)
    now = _time.time()
    if (
        _me_cache["data"]
        and _me_cache["token"] == token
        and now - _me_cache["ts"] < _ME_CACHE_TTL
    ):
        return _me_cache["data"]
    me = gc.get("/me", {"$select": "id,displayName,mail,userPrincipalName"})
    _me_cache["data"] = me
    _me_cache["token"] = token
    _me_cache["ts"] = now
    return me


def get_current_user_display_name(gc) -> str:
    """Return the signed-in user's display name (cached)."""
    return get_cached_me(gc).get("displayName", "")


def _translate_exchange_id(gc, item_id: str) -> str:
    """Convert an OWA/EWS-style id into a Graph restId; "" if not translatable.

    OWA exposes ids like 'AAkALg.../EWg0...' that contain a literal '/'.
    Percent-encoding them is necessary but NOT sufficient: Graph decodes %2F
    back to '/' server-side and splits the path, so a direct fetch always fails
    with 400 "Resource not found for the segment '<tail>'" no matter how the id
    is escaped. translateExchangeIds converts them to the slash-free restId
    form ('AAMkA...') which fetches normally. A conversationId is rejected here
    (the caller then falls back to resolve_graph_message_id).
    """
    try:
        res = gc.post(
            "/me/translateExchangeIds",
            {
                "inputIds": [item_id],
                "sourceIdType": "restImmutableEntryId",
                "targetIdType": "restId",
            },
        )
        entry = (res.get("value") or [{}])[0]
        if entry.get("errorDetails"):
            return ""
        return entry.get("targetId", "") or ""
    except Exception as ex:
        print(f"[email.translate] id translation failed for {item_id!r}: {ex}", flush=True)
        return ""


def _resolve_conversation_id(gc, item_id: str) -> str:
    """Resolve a conversationId to its newest message id; "" if none.

    A pinned OWA item can carry data-convid (a conversationId). Graph's
    GET /me/messages/{id} only accepts a MESSAGE id and 400s on a
    conversationId. Returns "" if nothing is found; safe to call with a real
    message id too (only used as a fallback after a direct fetch failed).
    """
    try:
        # OData $filter needs single quotes doubled inside the value.
        safe = item_id.replace("'", "''")
        # Do NOT combine $filter=conversationId with $orderby — Graph rejects it
        # with 400 "restriction or sort order is too complex". Filter only,
        # then pick the newest message client-side.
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
        print(f"[email.resolve] conversationId lookup failed for {item_id!r}: {ex}", flush=True)
        return ""


def resolve_graph_message_id(gc, item_id: str) -> str:
    """Return a message id fetchable by GET /me/messages/{id}, else the input unchanged.

    OWA/EWS ids that contain '/', and conversationIds, both 400 on a direct
    fetch. This is the single recovery point for the reply/forward draft path
    and the email routes: try translateExchangeIds (slash-free restId), then
    the conversationId fallback. When nothing resolves, the input is returned
    unchanged (never ""): the caller re-fetches it, so a plain id that already
    works — or one that failed only transiently — round-trips. A caller that
    must treat an unfetchable id as a hard failure uses
    resolve_graph_message_id_strict instead.
    """
    translated = _translate_exchange_id(gc, item_id)
    if translated:
        return translated
    resolved = _resolve_conversation_id(gc, item_id)
    if resolved:
        return resolved
    return item_id  # caller re-fetches; a direct id that already works round-trips


def resolve_graph_message_id_strict(
    gc, item_id: str, *, allow_conversation: bool = True
) -> str:
    """Like resolve_graph_message_id, but "" if the id cannot be made fetchable.

    Verifies the result with a direct $select=id GET so the draft path never
    stores an id that will 404 on Approve. Used where a bad id must fail loudly
    instead of degrading silently.

    With allow_conversation=False the conversationId fallback is skipped: on a
    send path, resolving an ambiguous conversationId to whichever message is
    newest would address a message the approval card never showed, so a
    conversationId is refused (returns "") instead. A real message id and an
    OWA/EWS id are still resolved and verified.
    """
    candidate = (
        resolve_graph_message_id(gc, item_id)
        if allow_conversation
        else (_translate_exchange_id(gc, item_id) or item_id)
    )
    if not candidate:
        return ""
    try:
        gc.get(f"/me/messages/{urllib.parse.quote(candidate, safe='')}", {"$select": "id"})
        return candidate
    except Exception:
        return ""


def html_to_text(html: str, max_len: int = 0) -> str:
    """Convert HTML to readable plain text, preserving links and paragraph breaks.

    Links become [text](url) so the LLM can see and use the actual URLs.
    Inline images (data: URIs and tracking pixels <=1px) are suppressed;
    meaningful images become [image: alt](src).
    """
    # Preserve links: <a href="url">text</a> -> [text](url)
    def _link(m):
        href = re.search(r'href=["\']([^"\']*)["\']', m.group(1), re.IGNORECASE)
        url = _html.unescape(href.group(1)) if href else ""
        inner = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not url or url.startswith("mailto:") or not inner:
            return inner
        if inner == url:
            return url
        return f"[{inner}]({url})"

    text = re.sub(
        r"<a\b([^>]*)>(.*?)</a>",
        _link,
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Teams AMSImage: <img itemtype="http://schema.skype.com/AMSImage" src="" itemid="<id>">
    # src is always empty; the real URL must be constructed from itemid.
    # Use "[image: Teams attachment](url)" not "[image](url)" so the
    # fetch_image skill's ACTIVATES_ON pattern ('[image:') fires and the LLM
    # is given the fetch_image tool for the next turn instead of falling back
    # to run_python (which has no auth tokens for the AMS CDN).
    def _ams_img(m):
        attrs = m.group(1)
        iid_m = re.search(r'itemid=["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        if not iid_m:
            return "[image: Teams attachment]"
        obj_id = iid_m.group(1)
        # imgpsh_fullsize_anim is the full-resolution PNG the Teams app loads.
        # imgo is a small JPEG thumbnail (~20 KB) — too low-res to read text.
        url = f"https://us-api.asm.skype.com/v1/objects/{obj_id}/views/imgpsh_fullsize_anim"
        return f"[image: Teams attachment]({url})"

    text = re.sub(
        r'<img\b([^>]*itemtype=["\']http://schema\.skype\.com/AMSImage["\'][^>]*)>',
        _ams_img,
        text,
        flags=re.IGNORECASE,
    )

    # Preserve meaningful images: skip data: URIs and tracking pixels
    def _img(m):
        attrs = m.group(1)
        src_m = re.search(r'src=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        # Fall back to data-teams-src when src is blanked by the Teams proxy rewrite
        dts_m = re.search(r'data-teams-src=["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        alt_m = re.search(r'alt=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
        w_m = re.search(r'width=["\']?(\d+)', attrs, re.IGNORECASE)
        h_m = re.search(r'height=["\']?(\d+)', attrs, re.IGNORECASE)
        src = (src_m.group(1) if src_m else "") or (dts_m.group(1) if dts_m else "")
        alt = alt_m.group(1).strip() if alt_m else ""
        w = int(w_m.group(1)) if w_m else None
        h = int(h_m.group(1)) if h_m else None
        # Suppress data: URIs and tracking pixels (any declared dimension <= 1)
        _is_tiny = (w is not None and w <= 1) or (h is not None and h <= 1)
        if src.startswith("data:") or _is_tiny:
            return ""
        # cid: is an email inline reference — not a fetchable URL; emit label only
        if src.startswith("cid:") or not src:
            return f"[image: {alt}]" if alt else ""
        # Always include ': ' after 'image' so the fetch_image skill's
        # ACTIVATES_ON pattern ('[image:') fires even when alt text is absent.
        label = f"image: {alt}" if alt else "image:"
        return f"[{label}]({src})"

    text = re.sub(r"<img\b([^>]*)>", _img, text, flags=re.IGNORECASE)

    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>|</div>|</tr>|</li>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("\u00a0", " ")
    text = _html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    return text[:max_len] if max_len else text
