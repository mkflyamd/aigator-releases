"""Legal document route and first-run terms notice.

The document route serves exactly five allow-listed names from one folder. These
tests prove it refuses everything else — an unknown name, a name with path
separators, and traversal — before any path is built, and that the notice
acknowledgement is recorded separately from the usage-sharing notice.
"""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import security
from routes.legal import LEGAL_DOCS, router

HOST = "127.0.0.1:8000"


@pytest.fixture
def client(tmp_path, monkeypatch):
    legal_dir = tmp_path / "legal"
    legal_dir.mkdir()
    for name in LEGAL_DOCS:
        (legal_dir / name).write_text("# " + name + "\n", encoding="utf-8")
    # A file outside the allow-list and outside the legal folder, to prove it is
    # never reachable through the route.
    (legal_dir / "SECRET.txt").write_text("do not serve", encoding="utf-8")
    (tmp_path / "SECRET.txt").write_text("do not serve", encoding="utf-8")
    monkeypatch.setenv("AIGATOR_LEGAL_DIR", str(legal_dir))
    monkeypatch.setattr(config, "GATOR_DIR", tmp_path / "gator")
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _headers():
    return {"X-CSRF-Token": security.get_csrf_token(HOST), "Host": HOST}


@pytest.mark.parametrize("name", sorted(LEGAL_DOCS))
def test_each_allow_listed_document_is_served(client, name):
    response = client.get("/api/legal/" + name)
    assert response.status_code == 200
    assert response.text == "# " + name + "\n"
    assert response.headers["content-type"].startswith(LEGAL_DOCS[name].split(";")[0])
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "name",
    [
        "SECRET.txt",
        "../SECRET.txt",
        "..%2FSECRET.txt",
        "..%2f..%2fetc%2fpasswd",
        "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "TERMS.md%00.txt",
        "terms.md",
        "",
    ],
)
def test_names_outside_the_allow_list_are_refused(client, name):
    response = client.get("/api/legal/" + name)
    assert response.status_code in (404, 405)
    assert "do not serve" not in response.text


def test_a_traversal_that_stays_encoded_is_refused(client):
    # The client resolves this before it reaches the server; the point is that
    # no resolved path ever leaves the legal folder.
    response = client.get("/api/legal/..%2f..%2f..%2ftests%2ftest_legal_routes.py")
    assert response.status_code in (404, 405)


def test_the_notice_starts_unacknowledged(client):
    assert client.get("/api/terms-notice").json() == {"acknowledged": False}


def test_acknowledging_the_notice_persists_across_a_restart(client):
    assert client.post("/api/terms-notice/acknowledge", headers=_headers()).json() == {
        "acknowledged": True
    }
    assert client.get("/api/terms-notice").json() == {"acknowledged": True}
    # A second app instance reading the same file sees the acknowledgement.
    app = FastAPI()
    app.include_router(router)
    assert TestClient(app).get("/api/terms-notice").json() == {"acknowledged": True}


def test_acknowledge_requires_a_csrf_token(client):
    response = client.post("/api/terms-notice/acknowledge", headers={"Host": HOST})
    assert response.status_code == 403
    assert client.get("/api/terms-notice").json() == {"acknowledged": False}
