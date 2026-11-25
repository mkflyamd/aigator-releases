import pathlib

from app import app
from fastapi.testclient import TestClient

STATIC = pathlib.Path(__file__).parent.parent / "static"


def test_rail_page_is_served():
    r = TestClient(app).get("/static/partner_rail.html")
    assert r.status_code == 200
    assert "/static/partner_rail.js" in r.text


def test_rail_script_renders_text_only():
    js = (STATIC / "partner_rail.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js
    assert "textContent" in js


def test_rail_has_no_chat():
    html = (STATIC / "partner_rail.html").read_text(encoding="utf-8").lower()
    assert "chat" not in html
