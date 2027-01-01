"""Atlassian Cloud switched off these v1 addresses (410 Gone).

Serve them from v2 and hand back the v1 shape the callers read. Self-hosted
Confluence has no v2, so only Cloud comes through here.
"""

import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit


class ConfluenceError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Confluence API {status}: {message}")
        self.status = status


def translate(send, method: str, path: str, body: dict | None):
    """The reply to a removed v1 call, or None when `path` still works as it is.

    `send(method, path, body)` makes one request; `path` starts at the site root.
    """
    parts = urlsplit(path.lstrip("/"))
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    for verb, pattern, handler in _ROUTES:
        match = re.fullmatch(pattern, parts.path)
        if verb == method and match:
            return handler(send, *match.groups(), query=query, body=body)
    return None


def _content(send, method: str, page_id: str, suffix: str = "", body: dict | None = None):
    """v1 "content" covered blog posts too; v2 keeps them at their own address."""
    try:
        return send(method, f"api/v2/pages/{page_id}{suffix}", body), "page"
    except ConfluenceError as missing:
        if missing.status != 404:
            raise
        try:
            return send(method, f"api/v2/blogposts/{page_id}{suffix}", body), "blogpost"
        except ConfluenceError as other:
            raise missing if other.status == 404 else other


def _summary(item: dict) -> dict:
    webui = item.get("_links", {}).get("webui") or f"/pages/viewpage.action?pageId={item.get('id', '')}"
    out = {"id": item.get("id", ""), "title": item.get("title", ""), "_links": {"webui": webui}}
    number = item.get("version", {}).get("number")
    if number is not None:
        out["version"] = {"number": number}
    return out


def _display_name(send, account_id: str) -> str:
    if not account_id:
        return ""
    try:
        return send("GET", f"rest/api/user?{urlencode({'accountId': account_id})}", None).get("displayName", "")
    except RuntimeError:
        return ""  # a name is not worth failing the read over


def _limit(value) -> int:
    return min(int(value), 250)  # v2 answers 400 above this; v1 took any size


def _children(send, page_id: str, limit) -> dict:
    reply = send("GET", f"api/v2/pages/{page_id}/children?{urlencode({'limit': _limit(limit)})}", None)
    return {"results": [_summary(child) for child in reply.get("results", [])], "_links": reply.get("_links", {})}


def _read(send, page_id, *, query, body):
    expand = query.get("expand", "").split(",")
    suffix = "?body-format=storage" if "body.storage" in expand else ""
    page, kind = _content(send, "GET", page_id, suffix)
    out = {**_summary(page), "type": kind, "body": page.get("body", {})}
    if "body.view" in expand:
        viewed, _ = _content(send, "GET", page_id, "?body-format=view")
        out["body"] = {**out["body"], **viewed.get("body", {})}
    if "space" in expand and page.get("spaceId"):
        try:
            space = send("GET", f"api/v2/spaces/{page['spaceId']}", None)
            out["space"] = {"key": space.get("key", ""), "name": space.get("name", "")}
        except RuntimeError:
            pass  # like the author's name, not worth failing the read over
    if "history.lastUpdated" in expand:
        version = page.get("version", {})
        by = {"displayName": _display_name(send, version.get("authorId", ""))}
        out["version"] = {**out.get("version", {}), "by": by}
        out["history"] = {"lastUpdated": {"when": version.get("createdAt", ""), "by": by}}
    if "children.page" in expand and kind == "page":
        out["children"] = {"page": _children(send, page_id, 25)}
    return out


def _update(send, page_id, *, query, body):
    page, _ = _content(send, "PUT", page_id, body={
        "id": page_id,
        "status": "current",
        "title": body["title"],
        "version": body["version"],
        "body": body["body"]["storage"],
    })
    return _summary(page)


def _space(send, key: str) -> dict:
    found = send("GET", f"api/v2/spaces?{urlencode({'keys': key})}", None).get("results", []) if key else []
    for space in found:
        if space.get("key", "").lower() == key.lower():
            return space
    raise ConfluenceError(404, f"No space with key {key}")


def _create(send, *, query, body):
    payload = {
        "spaceId": _space(send, body["space"]["key"])["id"],
        "status": "current",
        "title": body["title"],
        "body": body["body"]["storage"],
    }
    if body.get("ancestors"):
        payload["parentId"] = str(body["ancestors"][-1]["id"])
    return _summary(send("POST", "api/v2/pages", payload))


def _child_pages(send, page_id, *, query, body):
    return _children(send, page_id, query.get("limit", 25))


def _attachments(send, page_id, *, query, body):
    suffix = f"/attachments?{urlencode({'filename': query['filename']}, quote_via=quote)}"
    reply, _ = _content(send, "GET", page_id, suffix)
    return {"results": [
        {"id": a.get("id", ""), "title": a.get("title", ""), "_links": {"download": a.get("downloadLink", "")}}
        for a in reply.get("results", [])
    ]}


def _one_space(send, key, *, query, body):
    space = _space(send, key)
    return {"key": space.get("key", ""), "name": space.get("name", ""), "type": space.get("type", "")}


def _spaces(send, *, query, body):
    wanted = {k: query[k] for k in ("type", "limit") if k in query}
    if "limit" in wanted:
        wanted["limit"] = _limit(wanted["limit"])
    return send("GET", f"api/v2/spaces?{urlencode(wanted)}", None)


def _space_pages(send, key, *, query, body):
    wanted = {k: query[k] for k in ("depth", "limit") if k in query}
    if "limit" in wanted:
        wanted["limit"] = _limit(wanted["limit"])
    wanted["status"] = "current"  # without it a large space answers 500 after 30s
    reply = send("GET", f"api/v2/spaces/{_space(send, key)['id']}/pages?{urlencode(wanted)}", None)
    return {"results": [_summary(page) for page in reply.get("results", [])]}


_ROUTES = (
    ("GET", r"content/(\d+)", _read),
    ("PUT", r"content/(\d+)", _update),
    ("POST", r"content", _create),
    ("GET", r"content/(\d+)/child/page", _child_pages),
    ("GET", r"content/(\d+)/child/attachment", _attachments),
    ("GET", r"space", _spaces),
    ("GET", r"space/([^/]+)", _one_space),
    ("GET", r"space/([^/]+)/content/page", _space_pages),
)
