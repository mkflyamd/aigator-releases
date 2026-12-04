import pathlib
import re

from app import app
from fastapi.testclient import TestClient

STATIC = pathlib.Path(__file__).parent.parent / "static"
UNSAFE = r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function"


def test_pages_are_served():
    client = TestClient(app)
    dock = client.get("/static/partner_rail.html")
    assert dock.status_code == 200 and "/static/partner_rail.js" in dock.text
    context = client.get("/static/partner_context.html")
    assert context.status_code == 200 and "/static/partner_context.js" in context.text


def test_dock_has_context_and_outlook_icons():
    html = (STATIC / "partner_rail.html").read_text(encoding="utf-8")
    assert 'data-app="context"' in html and 'data-app="outlook"' in html
    assert 'class="dock"' in html and "/static/style.css" in html


def test_dock_script_is_text_only_and_csrf_guarded():
    js = (STATIC / "partner_rail.js").read_text(encoding="utf-8")
    assert not re.search(UNSAFE, js)
    calls = re.findall(r"fetch\(([^,)]+)", js)
    assert calls == ["'/api/csrf'", "'/api/sdk' + path"]
    api_body = js[js.index("async function api("):js.index("const items")]
    assert "'X-CSRF-Token': await csrfToken()" in api_body


def test_context_script_renders_text_only():
    js = (STATIC / "partner_context.js").read_text(encoding="utf-8")
    assert not re.search(UNSAFE, js)
    assert "label.textContent = item.label" in js
    assert "meta.textContent =" in js


def test_context_fetches_go_through_csrf_helper():
    js = (STATIC / "partner_context.js").read_text(encoding="utf-8")
    calls = re.findall(r"fetch\(([^,)]+)", js)
    assert calls == ["'/api/csrf'", "'/api/sdk' + path"]
    api_body = js[js.index("async function api("):js.index("function render(")]
    assert "'X-CSRF-Token': await csrfToken()" in api_body


def test_rail_pages_have_no_chat():
    for name in ("partner_rail.html", "partner_context.html"):
        assert "chat" not in (STATIC / name).read_text(encoding="utf-8").lower()


def test_partner_pages_are_not_served_from_a_stale_cache():
    client = TestClient(app)
    for name in ("partner_rail.html", "partner_rail.js", "partner_context.html"):
        assert client.get("/static/" + name).headers["cache-control"] == "no-cache"
