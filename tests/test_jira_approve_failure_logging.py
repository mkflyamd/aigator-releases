"""When approving a Jira create fails with a 500, the server log must say why and which
Jira site/adapter the draft was bound to. Before this, the exception text only reached
the HTTP response and nothing was logged, so a failed approval could not be diagnosed."""

import logging
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import patch

from app import app
from fastapi.testclient import TestClient
from skills import _drafts
from skills.jira.mutations import JiraTarget

SITE = "https://jira.example.com"


def _csrf():
    from security import get_csrf_token
    return get_csrf_token("testserver")


def _direct():
    return JiraTarget(id=f"builtin:{SITE}", base_url=SITE, adapter="builtin-rest", is_cloud=True)


def setup_function(function):
    _drafts._pending_drafts.clear()


def _create_draft():
    return _drafts.create_draft(
        "jira-create",
        {"project": "PROJ", "summary": "Fix it", "issue_type": "Task", "description": "d", "priority": "",
         "extra_fields": {}, "parent_key": "", "assignee_account_id": "",
         "jira_target": _direct().to_dict()}, {})


def _approve_with(rest):
    client = TestClient(app)
    with patch("skills.jira.mutations.available_targets", return_value=[_direct()]), \
         patch("skills.jira.mutations._registered_targets", return_value=[]), \
         patch("skills.jira.api.jira_browse_url", return_value=SITE), \
         patch("skills.jira.api.jira_api_for_target", side_effect=rest):
        return client.post(f"/api/drafts/{_create_draft()}/approve",
                           headers={"X-CSRF-Token": _csrf()}, json=None)


def test_runtime_error_from_jira_is_logged_with_the_target(caplog):
    def _rest(target, verb, path, body=None):
        raise RuntimeError('HTTP 403: {"errorMessages": ["You do not have permission to create issues"]}')

    with caplog.at_level(logging.ERROR, logger="routes.drafts"):
        r = _approve_with(_rest)
    assert r.status_code == 500
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "jira-create" in logged
    assert "HTTP 403" in logged
    assert "builtin-rest" in logged and SITE in logged


def test_unexpected_exception_is_logged_with_traceback(caplog):
    def _rest(target, verb, path, body=None):
        raise ValueError("boom")

    with caplog.at_level(logging.ERROR, logger="routes.drafts"):
        r = _approve_with(_rest)
    assert r.status_code == 500
    assert any(rec.exc_info and "boom" in rec.getMessage() + str(rec.exc_info[1]) for rec in caplog.records)
    assert SITE in "\n".join(rec.getMessage() for rec in caplog.records)
