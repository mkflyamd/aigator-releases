"""Atlassian Cloud switched off the v1 page, space and attachment addresses (410 Gone)."""

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from routes import confluence as routes
from skills.confluence import api, tools

CLOUD = "https://primary.atlassian.net/wiki"
SERVER = "https://wiki.corp.example.com"
GONE = (410, {"message": "This deprecated endpoint has been removed."})
MISSING = (404, {"errors": [{"status": 404, "title": "Not Found"}]})


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode()
        self.text = json.dumps(payload)
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=self)

    def json(self):
        return self._payload


class _Cloud:
    """One page (12) with one child (13) in space DOCS (id 900), as the v2 API returns them."""

    def __init__(self):
        self.calls = []
        self.version = 4
        self.kind = "pages"

    def request(self, method, url, headers=None, content=None):
        parts = urlsplit(url)
        path = parts.path.removeprefix("/wiki")
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        sent = json.loads(content) if content else None
        self.calls.append((method, path, query, sent))
        return _Resp(*self._answer(method, path, query, sent))

    def _page(self, fmt=""):
        page = {
            "id": "12",
            "title": "Runbook",
            "spaceId": "900",
            "version": {"number": self.version, "authorId": "acc-1", "createdAt": "2026-10-10T06:39:13Z"},
            "_links": {"webui": "/spaces/DOCS/pages/12/Runbook"},
        }
        if fmt:
            page["body"] = {fmt: {"value": f"<h2>Steps</h2><p>{fmt}</p>"}}
        return page

    def _answer(self, method, path, query, sent):
        if path == "/rest/api/user":
            return 200, {"displayName": "Sam Example"}
        if path == "/rest/api/user/current":
            return 200, {"accountId": "a:b-1", "displayName": "Sam Example"}
        if path.startswith("/rest/api/content/search"):
            return 200, {"results": []}
        if path.startswith("/rest/api/"):
            return GONE
        if path == f"/api/v2/{self.kind}/12" and method == "GET":
            return 200, self._page(query.get("body-format", ""))
        if path == f"/api/v2/{self.kind}/12" and method == "PUT":
            self.version = sent["version"]["number"]
            return 200, self._page()
        if path == "/api/v2/pages/12/children":
            return 200, {"results": [{"id": "13", "title": "Child", "spaceId": "900"}]}
        if path == f"/api/v2/{self.kind}/12/attachments":
            if query.get("filename") != "a b.png":
                return 200, {"results": []}
            return 200, {"results": [{"id": "att1", "title": "a b.png",
                                      "downloadLink": "/rest/api/content/12/child/attachment/att1/download"}]}
        if path == "/api/v2/spaces/900":
            return 200, {"id": "900", "key": "DOCS", "name": "Docs"}
        if path == "/api/v2/spaces":
            if query.get("keys") == "NOPE":
                return 200, {"results": []}
            if query.get("keys", "").startswith("~"):
                return 200, {"results": [{"id": "901", "key": query["keys"], "name": "Sam", "type": "personal"}]}
            return 200, {"results": [{"id": "900", "key": "DOCS", "name": "Docs", "type": "global"}]}
        if path == "/api/v2/spaces/900/pages":
            return 200, {"results": [self._page()]}
        if path == "/api/v2/pages" and method == "POST":
            return 200, {"id": "99", "title": sent["title"], "_links": {"webui": "/spaces/DOCS/pages/99"}}
        return MISSING


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_BASE_URL", CLOUD)
    monkeypatch.setenv("CONFLUENCE_EMAIL", "user@example.com")
    monkeypatch.setenv("CONFLUENCE_PAT", "aigator-fake-api-key")
    monkeypatch.setattr("config.load_config", lambda: {})
    fake = _Cloud()
    monkeypatch.setattr(api, "_get_pool", lambda: fake)
    return fake


def _tool(name, **kwargs):
    return tools.TOOL_HANDLERS[name](**kwargs)


def test_reading_a_page(cloud):
    page = _tool("read_confluence_page", page_id="12")

    assert "error" not in page, page
    assert (page["title"], page["space_key"], page["space"], page["version"]) == ("Runbook", "DOCS", "Docs", 4)
    assert page["body_html"] == "<h2>Steps</h2><p>storage</p>"
    assert (page["last_modifier"], page["last_modified"]) == ("Sam Example", "2026-10-10T06:39:13Z")
    assert page["url"] == f"{CLOUD}/spaces/DOCS/pages/12/Runbook"


def test_outline(cloud):
    out = _tool("get_confluence_page_outline", page_id="12")

    assert out["version"] == 4 and [h["text"] for h in out["headings"]] == ["Steps"]


def test_appending_to_a_page_saves_the_next_version(cloud):
    out = _tool("patch_confluence_page", page_id="12", content="<p>test</p>", mode="append")

    assert out.get("patch_applied") is True, out
    (sent,) = [c[3] for c in cloud.calls if c[0] == "PUT"]
    assert sent == {
        "id": "12", "status": "current", "title": "Runbook", "version": {"number": 5},
        "body": {"representation": "storage", "value": "<h2>Steps</h2><p>storage</p><p>test</p>"},
    }


def test_updating_a_page(cloud):
    out = _tool("update_confluence_page", page_id="12", body="<p>new</p>")

    assert (out["version"], out["title"]) == (5, "Runbook")


def test_creating_a_page_under_a_parent(cloud):
    out = _tool("create_confluence_page", space_key="DOCS", title="New", body="<p>x</p>", parent_id="12")

    assert out["url"] == f"{CLOUD}/spaces/DOCS/pages/99"
    (sent,) = [c[3] for c in cloud.calls if c[0] == "POST"]
    assert sent == {
        "spaceId": "900", "status": "current", "title": "New", "parentId": "12",
        "body": {"representation": "storage", "value": "<p>x</p>"},
    }


def test_creating_in_a_space_that_does_not_exist_says_404(cloud):
    with pytest.raises(RuntimeError, match="404.*NOPE"):
        _tool("create_confluence_page", space_key="NOPE", title="New", body="<p>x</p>")
    assert not any(c[0] == "POST" for c in cloud.calls)


def test_child_pages(cloud):
    out = _tool("get_confluence_child_pages", page_id="12")

    assert out["children"][0]["id"] == "13" and out["children"][0]["title"] == "Child"
    assert out["children"][0]["url"] == f"{CLOUD}/pages/viewpage.action?pageId=13"


def test_listing_spaces(cloud):
    out = _tool("list_confluence_spaces")

    assert [(s["key"], s["type"]) for s in out["spaces"]] == [("~ab1", "personal"), ("DOCS", "global")]


def test_side_panel_page_and_space(cloud):
    detail = routes.confluence_page_detail("12")

    assert detail["body_view"] == "<h2>Steps</h2><p>view</p>" and detail["version"] == 4
    assert detail["body_html"] == "<h2>Steps</h2><p>storage</p>"
    assert [c["id"] for c in detail["children"]] == ["13"]
    assert [p["title"] for p in routes.confluence_space_pages("DOCS")["pages"]] == ["Runbook"]
    # Without status=current Confluence answers a large space with a 500 after 30s.
    assert cloud.calls[-1][2] == {"depth": "root", "limit": "30", "status": "current"}


def test_attachment_lookup(cloud):
    out = api.confluence_api("GET", "content/12/child/attachment?filename=a%20b.png&expand=version")

    assert out["results"][0]["_links"]["download"] == "/rest/api/content/12/child/attachment/att1/download"


def test_a_blog_post_is_still_readable_and_writable(cloud):
    cloud.kind = "blogposts"

    assert _tool("read_confluence_page", page_id="12")["title"] == "Runbook"
    assert _tool("update_confluence_page", page_id="12", body="<p>x</p>")["version"] == 5


def test_a_page_that_does_not_exist_says_404(cloud):
    assert "404" in _tool("read_confluence_page", page_id="55")["error"]


def test_self_hosted_confluence_keeps_the_old_addresses(cloud, monkeypatch):
    monkeypatch.setenv("CONFLUENCE_BASE_URL", SERVER)

    _tool("read_confluence_page", page_id="12")

    assert [c[1] for c in cloud.calls] == ["/rest/api/content/12"]


def _errors(status, title, detail=None):
    return status, {"errors": [{"status": status, "title": title, "detail": detail}]}


def _answering(cloud, monkeypatch, matches, reply):
    real = cloud._answer

    def answer(method, path, query, sent):
        return reply if matches(method, path, query) else real(method, path, query, sent)

    monkeypatch.setattr(cloud, "_answer", answer)
    monkeypatch.setattr(api.time, "sleep", lambda seconds: None)


def test_a_rejected_save_says_why(cloud, monkeypatch):
    why = _errors(400, "Error parsing xhtml", "Unexpected close tag at [row,col]: [1,42]")
    _answering(cloud, monkeypatch, lambda m, p, q: m == "PUT", why)

    with pytest.raises(RuntimeError, match=r"400: Error parsing xhtml.*\[row,col\]: \[1,42\]"):
        api.confluence_api("PUT", "content/12", {"title": "T", "version": {"number": 5}, "body": {"storage": {}}})


def test_a_page_still_reads_when_the_name_lookup_is_down(cloud, monkeypatch):
    _answering(cloud, monkeypatch, lambda m, p, q: p == "/rest/api/user", (503, {"message": "busy"}))

    page = _tool("read_confluence_page", page_id="12")

    assert "error" not in page, page
    assert (page["title"], page["last_modifier"]) == ("Runbook", "")


def test_a_broken_blog_post_lookup_is_not_reported_as_missing(cloud, monkeypatch):
    _answering(cloud, monkeypatch, lambda m, p, q: p.startswith("/api/v2/blogposts/"), _errors(403, "Forbidden"))

    with pytest.raises(RuntimeError, match="403"):
        api.confluence_api("GET", "content/55")


@pytest.mark.parametrize("key,found", [("", "DOCS"), ("OPS", "DOCS")])
def test_a_page_is_never_created_in_a_space_that_was_not_asked_for(cloud, monkeypatch, key, found):
    reply = (200, {"results": [{"id": "900", "key": found}]})
    _answering(cloud, monkeypatch, lambda m, p, q: p == "/api/v2/spaces", reply)

    with pytest.raises(RuntimeError, match="404"):
        api.confluence_api("POST", "content", {"space": {"key": key}, "title": "New", "body": {"storage": {}}})
    assert not any(c[0] == "POST" for c in cloud.calls)


@pytest.mark.parametrize("name,kwargs", [
    ("patch_confluence_page", {"content": "<p>x</p>", "mode": "append"}),
    ("update_confluence_page", {"body": "<p>x</p>"}),
])
def test_saving_does_not_depend_on_looking_up_the_space(cloud, monkeypatch, name, kwargs):
    _answering(cloud, monkeypatch, lambda m, p, q: p.startswith("/api/v2/spaces"), _errors(403, "Forbidden"))

    out = _tool(name, page_id="12", **kwargs)

    assert out["version"] == 5 or out.get("new_version") == 5, out


@pytest.mark.parametrize("path", [
    "content/12/child/page?limit=500",
    "space?limit=500",
    "space/DOCS/content/page?limit=500",
])
def test_long_lists_ask_for_no_more_than_cloud_allows(cloud, path):
    api.confluence_api("GET", path)

    assert cloud.calls[-1][2]["limit"] == "250"


def test_a_child_page_link_can_be_read_back(cloud):
    (child,) = _tool("get_confluence_child_pages", page_id="12")["children"]

    assert tools._resolve_page_id_from_url(child["url"]) == "13"


def test_a_capped_child_list_still_says_there_is_more(cloud, monkeypatch):
    reply = (200, {"results": [{"id": "13", "title": "Child"}], "_links": {"next": "/wiki/api/v2/pages/12/children?cursor=x"}})
    _answering(cloud, monkeypatch, lambda m, p, q: p == "/api/v2/pages/12/children", reply)

    out = _tool("get_confluence_child_pages", page_id="12", limit=500)

    assert (out["has_more"], out["next_start"]) == (True, 1)


def test_a_page_still_reads_when_the_space_lookup_is_down(cloud, monkeypatch):
    _answering(cloud, monkeypatch, lambda m, p, q: p == "/api/v2/spaces/900", (503, {"message": "busy"}))

    page = _tool("read_confluence_page", page_id="12")

    assert "error" not in page, page
    assert (page["title"], page["space_key"]) == ("Runbook", "")


def test_an_errors_object_does_not_hide_the_message():
    body = json.dumps({"message": "Title already exists", "errors": {"title": "taken"}})

    assert api._extract_error_message(body, "fallback") == "Title already exists"
