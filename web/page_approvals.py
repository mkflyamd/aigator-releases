"""Confluence changes a background run saves for the user to approve (see task_approvals).

The card shows what the change removes and adds, worked out from the page as it was when saved.
A whole-page rewrite is refused if the page changed since then. A targeted edit keeps other
people's changes, so it is refused only if it would no longer do what the card showed.
"""

import contextlib
import difflib
import hashlib
import html
import json
import logging
import re
from urllib.parse import urlparse

import task_approvals

_log = logging.getLogger(__name__)

PAGE_TOOLS = frozenset({"create_confluence_page", "update_confluence_page", "patch_confluence_page"})

_CHANGES_SHOWN = 200
_LINE_BREAKS = re.compile(r"(?i)</(?:p|li|tr|h[1-6]|div|table|ul|ol|blockquote|pre)\s*>|<br\s*/?>")
_CELL_ENDS = re.compile(r"(?i)</(?:td|th)\s*>")
_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_SHOWN_WITHOUT_TEXT = re.compile(
    r"<(ac:structured-macro|ac:macro|ac:image|ac:emoticon|ri:[\w-]+|img|iframe|hr|time)\b([^<>]*)>", re.IGNORECASE
)
_ATTRIBUTE = re.compile(r"""([\w:-]+)\s*=\s*(["'])(.*?)\2""", re.DOTALL)
_NAMES_IT = (
    "ri:filename", "ri:value", "src", "ri:content-title", "ri:account-id", "ri:userkey", "ri:space-key",
    "datetime", "ac:name",
)
_LINK = re.compile(r"""(?:href|src|ri:value)\s*=\s*(["'])(.*?)\1""", re.DOTALL)


def _marker(tag: re.Match) -> str:
    """What a tag that shows something without any text of its own is called on the card."""
    name, attrs = tag[1].lower(), {k.lower(): v for k, _, v in _ATTRIBUTE.findall(tag[2])}
    kind = f"{attrs.get('ac:name', '')} macro" if name.endswith("macro") else name.split(":")[-1]
    value = "" if name.endswith("macro") else next((attrs[key] for key in _NAMES_IT if key in attrs), "")
    return f" [{kind} {value}] ".replace(" ]", "]") + tag[0]


def _lines(storage: str) -> list[str]:
    """Storage-format HTML as the lines a reader would see."""
    text = _CDATA.sub(lambda m: html.escape(m.group(1)), storage or "")
    text = _SHOWN_WITHOUT_TEXT.sub(_marker, text)
    text = _CELL_ENDS.sub(" | ", _LINE_BREAKS.sub("\n", text))
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = (task_approvals._plain(" ".join(line.split())) for line in text.split("\n"))
    return [line for line in lines if line]


def _changes(before: str, after: str) -> list[dict]:
    """Removed and added lines, each group led by the line it follows."""
    old, new = _lines(before), _lines(after)
    changes: list[dict] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if i1:
            changes.append({"op": "context", "text": old[i1 - 1]})
        changes += [{"op": "remove", "text": line} for line in old[i1:i2]]
        changes += [{"op": "add", "text": line} for line in new[j1:j2]]
    return changes


def _delta(changes: list[dict]) -> str:
    """What is removed and added, without where: other edits move the lines around it."""
    delta = [(c["op"], c["text"]) for c in changes if c["op"] != "context"]
    return hashlib.sha256(json.dumps(delta).encode("utf-8")).hexdigest()


def _new_links(before: str, after: str) -> list[str]:
    old = {html.unescape(m[1]) for m in _LINK.findall(before or "")}
    found = [html.unescape(m[1]) for m in _LINK.findall(after or "")]
    return [task_approvals._plain(url) for url in dict.fromkeys(found) if url not in old]


def _source_text(storage: str) -> str:
    return "\n".join(task_approvals._plain(line) for line in str(storage).split("\n"))


def _details(title: str, before: str, after: str, source: str, **more) -> dict:
    changes = _changes(before, after)
    return {
        "kind": "page",
        "title": title,
        "changes": changes[:_CHANGES_SHOWN],
        "more_changes": max(0, len(changes) - _CHANGES_SHOWN),
        "delta": _delta(changes),
        "links": _new_links(before, after),
        "source": _source_text(source),
        **more,
    }


def prepare(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    """(card details, None) to save the call, (None, answer) to hand back to the model instead,
    or (None, None) when it cannot be saved. Never raises."""
    try:
        return _prepare(tool, inputs)
    except Exception:
        _log.warning("could not describe the %s call", tool, exc_info=True)
        return None, None


def _prepare(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    from skills.confluence import tools as confluence

    title = str(inputs.get("title") or "")
    if task_approvals.has_hidden_characters(title):
        _log.warning("not saving %s for approval: the title has hidden characters", tool)
        return None, None
    if tool == "create_confluence_page":
        body = inputs["body"]
        return _details(
            f"Create {title}", "", body, body, action="create", page_title=title, page_url="",
            space=task_approvals._plain(inputs["space_key"]), new_title="", source_version={},
        ), None

    if tool == "patch_confluence_page":
        preview, before, after = confluence.preview_patch(inputs)
        if inputs.get("dry_run") is True or not preview.get("would_change"):
            return None, preview
        source = inputs.get("content") or ""
    page = confluence.page_snapshot(inputs["page_id"])
    if page.get("error"):
        return None, page
    if tool == "update_confluence_page":
        before, after = page["body"], inputs["body"]
        source = after
    page_title = task_approvals._plain(page["title"])
    return _details(
        f"Update {page_title}", before, after, source, action="update", page_title=page_title,
        page_url=page["url"], space=task_approvals._plain(page["space"]),
        new_title="" if title == page["title"] else title,
        source_version={"version": page["version"], "url": page["url"]},
    ), None


def problem(row: dict) -> str:
    """Why a claimed page change must not run. "" when it still does what the user was shown."""
    from skills.confluence import tools as confluence

    if row["tool"] == "create_confluence_page":
        return ""
    details = json.loads(row["details"])
    saved, inputs = details["source_version"], row["inputs"]
    page = None
    with contextlib.suppress(Exception):
        page = confluence.page_snapshot(inputs["page_id"])
    if page is None or page.get("error"):
        raise task_approvals.SourceUnreadable()
    changed = "The page has changed since Gator saved this request, so nothing was done."
    if urlparse(page["url"]).netloc != urlparse(saved["url"]).netloc:
        return changed
    if page["version"] == saved["version"]:
        return ""
    if row["tool"] == "update_confluence_page" or inputs.get("allow_fuzzy"):
        return changed
    try:
        preview, before, after = confluence.preview_patch(inputs)
    except Exception as exc:
        raise task_approvals.SourceUnreadable() from exc
    if not preview.get("would_change") or _delta(_changes(before, after)) != details["delta"]:
        return changed
    return ""
