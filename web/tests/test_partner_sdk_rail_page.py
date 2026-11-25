import pathlib
import re

from app import app
from fastapi.testclient import TestClient

STATIC = pathlib.Path(__file__).parent.parent / "static"


def test_rail_page_is_served():
    r = TestClient(app).get("/static/partner_rail.html")
    assert r.status_code == 200
    assert "/static/partner_rail.js" in r.text


def test_rail_script_renders_text_only():
    js = (STATIC / "partner_rail.js").read_text(encoding="utf-8")
    assert not re.search(
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function", js
    )
    assert "label.textContent = item.label" in js
    assert "meta.textContent =" in js


def test_rail_fetches_go_through_csrf_helper():
    js = (STATIC / "partner_rail.js").read_text(encoding="utf-8")
    calls = re.findall(r"fetch\(([^,)]+)", js)
    assert calls == ["'/api/csrf'", "'/api/sdk' + path"]
    api_body = js[js.index("async function api("):js.index("function render(")]
    assert "'X-CSRF-Token': await csrfToken()" in api_body


def test_rail_has_no_chat():
    html = (STATIC / "partner_rail.html").read_text(encoding="utf-8").lower()
    assert "chat" not in html
