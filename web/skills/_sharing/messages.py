"""The ai-gator-skill:// share link and the one message text used by every draft channel."""

import base64
import binascii
import html
import json
import re
from urllib.parse import parse_qs, urlparse

from .errors import ShareError

_MAX_LINK = 2048
_MAX_ID = 512
_MAX_DESCRIPTION = 300
SCHEME = "ai-gator-skill"
_LEGACY_SCHEME = "aigator"
_OPAQUE = re.compile(r"^[A-Za-z0-9_-]+$")
RESERVED_KINDS = ("gdrive",)


def _invalid() -> ShareError:
    return ShareError("invalid_link", "This is not a valid AI Gator share link.")


def _encode(doc: dict) -> str:
    payload = json.dumps(doc, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _decode(encoded: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        doc = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError):
        raise _invalid() from None
    if not isinstance(doc, dict):
        raise _invalid()
    return doc


def _ids(doc: dict, keys: tuple[str, ...]) -> dict:
    if set(doc) != {"v", *keys} or doc["v"] != 1:
        raise _invalid()
    for key in keys:
        value = doc[key]
        if not isinstance(value, str) or not value or len(value) > _MAX_ID:
            raise _invalid()
    return {key: doc[key] for key in keys}


def _onedrive_fields(doc: dict) -> dict:
    return _ids(doc, ("drive_id", "folder_id"))


REPO_PREFIX = "ai-gator-skill-"
_GITHUB_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def _github_fields(doc: dict) -> dict:
    found = _ids(doc, ("owner", "repo"))
    if not _GITHUB_NAME.match(found["owner"]) or not _GITHUB_NAME.match(found["repo"]) or not found["repo"].startswith(REPO_PREFIX):
        raise _invalid()
    return found


_KIND_FIELDS = {"onedrive": _onedrive_fields, "github": _github_fields}


def make_share_link(location: dict, kind: str = "onedrive") -> str:
    if kind not in _KIND_FIELDS:
        raise ShareError("unsupported_provider", "This version of AI Gator cannot make that kind of share link.")
    keys = ("owner", "repo") if kind == "github" else ("drive_id", "folder_id")
    return f"{SCHEME}://{kind}/" + _encode({"v": 1, **{key: location[key] for key in keys}})


def _parse_legacy(parts, query) -> dict:
    if parts.scheme != _LEGACY_SCHEME or parts.netloc != "share" or parts.path not in ("", "/"):
        raise _invalid()
    values = query.get("d") or []
    if len(values) != 1 or not values[0]:
        raise _invalid()
    return {"kind": "onedrive", **_onedrive_fields(_decode(values[0]))}


def parse_share_link(url: str) -> dict:
    """The share link as {"kind", ...location fields}. Links made before providers existed are OneDrive links."""
    if not isinstance(url, str) or len(url) > _MAX_LINK:
        raise _invalid()
    try:
        parts = urlparse(url)
        query = parse_qs(parts.query)
    except ValueError:
        raise _invalid() from None
    if parts.scheme == _LEGACY_SCHEME:
        return _parse_legacy(parts, query)
    if parts.scheme != SCHEME or parts.query or parts.fragment or parts.params:
        raise _invalid()
    kind, opaque = parts.netloc, parts.path[1:]
    if kind in RESERVED_KINDS:
        raise ShareError("unsupported_provider", "This share link needs a provider this version of AI Gator does not support.")
    if kind not in _KIND_FIELDS or not _OPAQUE.match(opaque):
        raise _invalid()
    return {"kind": kind, **_KIND_FIELDS[kind](_decode(opaque))}


def _flat(text: str, limit: int = 0) -> str:
    out = " ".join(str(text or "").split())
    return out[:limit] if limit else out


# [[Name]] marks a label the reader will see in the app: quoted in text, bold in HTML.
_STEPS = (
    ("Copy the link", "Copy the whole link below, starting with ai-gator-skill://."),
    (
        "Open AI Gator",
        "Click the [[Skill Marketplace]] button (a hammer-and-screwdriver icon, in the row just above the box where you "
        "type your prompt). Then click the [[+ Add]] tab and choose [[Import from URL]].",
    ),
    (
        "Paste it to review the skill",
        "Paste the link into [[Share link]] and click [[Review]]. Nothing installs until you click [[Install]].",
    ),
)
_HEADING_COLOR = "#1f8f4e"

# Stands in for the link and OneDrive address in the preview shown before the folder exists.
LINK_PLACEHOLDER = "(link added when you send)"


def _labels(detail: str, left: str, right: str) -> str:
    return detail.replace("[[", left).replace("]]", right)


def share_message(title: str, author: str, description: str, link: str, web_url: str = "", where: str = "OneDrive") -> str:
    lines = [f'{_flat(author)} shared the AI Gator skill "{_flat(title)}" with you.']
    summary = _flat(description, _MAX_DESCRIPTION)
    if summary:
        lines += ["", summary]
    lines += ["", "To add it in AI Gator:"]
    for n, (head, detail) in enumerate(_STEPS, 1):
        lines.append(f"{n}. {head}. {_labels(detail, '"', '"')}")
        if n == 1:
            lines.append(f"   {link}")
    if web_url:
        lines += ["", f"If you cannot open AI Gator, the skill is in {where}: {web_url}"]
    return "\n".join(lines)


def share_message_html(
    title: str, author: str, description: str, link: str, web_url: str = "", where: str = "OneDrive"
) -> str:
    """Same content as share_message, as headings and paragraphs using only tags and styles the draft sanitizer keeps."""
    def esc(text: str) -> str:
        return html.escape(text, quote=False)

    parts = [f'<p>{esc(_flat(author))} shared the AI Gator skill <b>"{esc(_flat(title))}"</b> with you.</p>']
    summary = _flat(description, _MAX_DESCRIPTION)
    if summary:
        parts.append(f"<p>{esc(summary)}</p>")
    parts.append("<p><b>To add it in AI Gator:</b></p>")
    for n, (head, detail) in enumerate(_STEPS, 1):
        parts.append(f'<h2 style="color: {_HEADING_COLOR}">{n}. {esc(head)}</h2><p>{_labels(esc(detail), "<b>", "</b>")}</p>')
        if n == 1:
            parts.append(f"<p><b>{esc(link)}</b></p>")
    if web_url:
        link_attr = html.escape(web_url, quote=True)
        parts.append(f'<p>If you cannot open AI Gator, the skill is in {esc(where)}: <a href="{link_attr}">{esc(web_url)}</a></p>')
    return "".join(parts)
