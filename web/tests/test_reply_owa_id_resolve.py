"""Regression: a reply draft must store a Graph-fetchable message id.

OWA opens a message at /mail/<folder>/id/<id>. That id can be an EWS
'restImmutableEntryId' (AAkALg.../EWg0...) containing a literal '/'. Graph
decodes %2F back to '/' and splits the path, so *every* direct
GET /me/messages/{id} on it returns 400 "Resource not found for the segment
'<tail>'". _tool_reply_email used to swallow that failure and still create a
draft; Approve / Open-in-Outlook later re-verify the id with a direct GET,
swallow the same 400 into a 404, and the user sees "This draft expired..." /
"Original message no longer exists."

Contract under test: whatever _tool_reply_email stores in message_id must be
fetchable by the same Graph client Approve will use. If the raw id can't be
made fetchable, no draft is created (a clear error, not a dead card).
"""
from unittest.mock import patch

OWA_ID = "AAkALgAAAAAAHYQDEapmEc2byACqAC/EWg0AT7y6Lbea4kS0szPMVZWEUQAAp9otaAAA"
REST_ID = "AAMkADrestIdWithoutSlash"
ORIG = {
    "subject": "Project update",
    "from_addr": "someone@example.com",
    "from_name": "Someone",
    "to_recipients": ["me@example.com"],
    "cc_recipients": [],
    "to_people": [{"name": "Someone", "email": "someone@example.com"}],
    "cc_people": [],
}


class FakeGraph:
    """Mimics Graph's %2F path split and translateExchangeIds."""

    def __init__(self):
        self.translated = []

    def get(self, path, params=None, base_url=None):
        import urllib.parse

        if "/me/messages/" in path:
            raw = urllib.parse.unquote(path.split("/me/messages/", 1)[1])
            if "/" in raw:
                tail = raw.split("/", 1)[1]
                raise RuntimeError(
                    f"Graph API 400: Resource not found for the segment '{tail}'."
                )
            if raw != REST_ID:
                raise RuntimeError("Graph API 404: ErrorItemNotFound")
            return {
                "id": raw,
                "subject": ORIG["subject"],
                "from": {"emailAddress": {"address": ORIG["from_addr"], "name": ORIG["from_name"]}},
                "toRecipients": [{"emailAddress": {"address": a}} for a in ORIG["to_recipients"]],
                "ccRecipients": [],
            }
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path, body=None, **kwargs):
        if path == "/me/translateExchangeIds":
            self.translated.append(body["inputIds"][0])
            return {"value": [{"targetId": REST_ID}]}
        raise AssertionError(f"unexpected POST {path}")


def _run_reply():
    from skills.email import tools as email_tools

    fake = FakeGraph()
    with patch("skills._m365.helpers.get_graph_client", return_value=fake), \
         patch.object(email_tools, "_my_email_address", return_value=""):
        return fake, email_tools._tool_reply_email(OWA_ID, "Thanks")


def test_reply_stores_a_fetchable_message_id():
    fake, res = _run_reply()
    assert res.get("_draft") == "email-reply", res
    stored = res["data"]["message_id"]
    # The id Approve will re-verify must survive a direct Graph fetch.
    fake.get(f"/me/messages/{stored}")
    assert "/" not in stored


def test_reply_does_not_store_the_raw_owa_id():
    _, res = _run_reply()
    assert res["data"]["message_id"] != OWA_ID


def test_reply_creates_no_draft_when_id_cannot_be_resolved():
    from skills.email import tools as email_tools

    fake = FakeGraph()
    fake.post = lambda *a, **k: {"value": [{"targetId": ""}]}  # translation fails
    with patch("skills._m365.helpers.get_graph_client", return_value=fake), \
         patch.object(email_tools, "_my_email_address", return_value=""):
        res = email_tools._tool_reply_email(OWA_ID, "Thanks")
    assert "_draft" not in res, "no draft event may be emitted for an unresolvable id"
    assert "error" in res


class RouteGraph(FakeGraph):
    """FakeGraph plus the draft-approve / handoff calls made after resolution."""

    def __init__(self):
        super().__init__()
        self.sent = []

    def get(self, path, params=None, base_url=None):
        if "/me/messages/" in path and "/" not in path.split("/me/messages/", 1)[1]:
            # a created draft: its body read and the verify GET both land here
            return {"id": path.rsplit("/", 1)[-1], "body": {"content": "<p>quoted</p>"}}
        return super().get(path, params=params, base_url=base_url)

    def post(self, path, body=None, **kwargs):
        if path.endswith("/send"):
            self.sent.append(path)
            return {}
        if path.endswith("/createReply") or path.endswith("/createReplyAll") \
                or path.endswith("/createForward"):
            return {"id": REST_ID + "DRAFT"}
        if path == "/me/messages":
            return {"id": REST_ID + "DRAFT"}
        return super().post(path, body, **kwargs)

    def patch(self, path, body=None, **kwargs):
        return {"id": path.rsplit("/", 1)[-1]}


def _approve_legacy(draft_type, params):
    """A draft persisted BEFORE the fix still holds the raw OWA id."""
    from fastapi.testclient import TestClient

    from app import app
    from security import get_csrf_token
    from skills._drafts import create_draft

    draft_id = create_draft(draft_type, dict(params), {})
    fake = RouteGraph()
    client = TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})
    with patch("skills._m365.helpers.get_graph_client", return_value=fake):
        resp = client.post(f"/api/drafts/{draft_id}/approve")
    return fake, resp


def test_approve_resolves_a_legacy_reply_draft_with_a_raw_owa_id():
    fake, resp = _approve_legacy(
        "email-reply", {"message_id": OWA_ID, "body": "Thanks", "reply_all": False}
    )
    assert resp.status_code == 200, resp.text
    # The reply actually went out against the translated restId.
    assert any(REST_ID in p for p in fake.sent), fake.sent


def test_approve_resolves_a_legacy_forward_draft_with_a_raw_owa_id():
    fake, resp = _approve_legacy(
        "email-forward",
        {"message_id": OWA_ID, "to": "bob@contoso.example", "comment": "FYI"},
    )
    assert resp.status_code == 200, resp.text
    assert any(REST_ID in p for p in fake.sent), fake.sent


def test_open_in_outlook_resolves_a_legacy_reply_draft():
    from fastapi.testclient import TestClient

    from app import app
    from security import get_csrf_token
    from skills._drafts import create_draft

    draft_id = create_draft(
        "email-reply", {"message_id": OWA_ID, "body": "Thanks", "reply_all": False}, {}
    )
    fake = RouteGraph()
    client = TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})
    with patch("skills._m365.helpers.get_graph_client", return_value=fake):
        resp = client.post(f"/api/drafts/{draft_id}/open-in-outlook")
    assert resp.status_code == 200, resp.text


# ── RSVP: the /event nav-property lookup must recover from an OWA '/' id ─────


CONV_ID = "AAQkADconvIdWithoutSlash"


def test_rsvp_resolves_a_conversation_id_before_giving_up():
    """A pinned item can carry a conversationId. GET /me/messages/{convid}/event
    returns no event, so the nav-property lookup comes up empty; the route must
    resolve the conversation to its newest message and retry rather than 422."""
    from fastapi.testclient import TestClient

    from app import app
    from security import get_csrf_token

    fake = FakeGraph()
    posted = []

    def _get(path, params=None, base_url=None):
        if path == f"/me/messages/{CONV_ID}/event":
            return {}  # no nav property on a conversation id
        if path == f"/me/messages/{REST_ID}/event":
            return {"id": "EVT1"}
        if path == "/me/messages" and (params or {}).get("$filter", "").startswith(
            "conversationId eq"
        ):
            return {"value": [{"id": REST_ID, "receivedDateTime": "2026-12-02T10:00:00Z"}]}
        try:
            return FakeGraph.get(fake, path, params=params, base_url=base_url)
        except AssertionError:
            raise Exception("Graph API 404: ErrorItemNotFound")

    def _post(path, body=None, **kwargs):
        if path.startswith("/me/events/"):
            posted.append(path)
            return {}
        return FakeGraph.post(fake, path, body, **kwargs)

    fake.get = _get
    fake.post = _post
    client = TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})
    with patch("skills._m365.helpers.get_graph_client", return_value=fake), \
         patch("skills._m365.helpers.get_cal_client", return_value=fake):
        resp = client.post(
            f"/api/email/messages/{CONV_ID}/respond",
            json={"response": "accept", "send_response": True},
        )
    assert resp.status_code == 200, resp.text
    assert posted == ["/me/events/EVT1/accept"], posted


# ── Draft-card kind badge (source-presence, matching this suite's convention) ─

_WEB = __import__("pathlib").Path(__file__).parent.parent
_APP_JS = (_WEB / "static" / "app.js").read_text(encoding="utf-8")
_STYLE_CSS = (_WEB / "static" / "style.css").read_text(encoding="utf-8")


def test_email_draft_card_renders_a_kind_badge():
    """A reply must never read as a brand-new email. The badge is always
    rendered for email drafts (including an empty-recipient reply), so absence
    is never used to mean 'new'."""
    idx = _APP_JS.index("const kindTag =")
    body = _APP_JS[idx: idx + 400]
    for label in ("'Forward'", "'New email'", "'Reply all'", "'Reply'"):
        assert label in body, f"missing kind label {label}"
    assert "${kindTag ? `<span class=\"gcc-kind\">${kindTag}</span>` : ''}" in _APP_JS


def test_kind_badge_follows_design_head_spec():
    header = _STYLE_CSS[_STYLE_CSS.index(".gcc-header {"):]
    header = header[: header.index("}")]
    assert "flex-wrap: wrap;" in header, "long titles must drop the tag to a new line"
    kind = _STYLE_CSS[_STYLE_CSS.index(".gcc-kind {"):]
    kind = kind[: kind.index("}")]
    for decl in ("white-space: nowrap;", "flex: none;", "var(--text-dim)"):
        assert decl in kind, f".gcc-kind missing {decl}"
