"""The Atlassian MCP reports a rejected create as a normal result with no issue key. A missing
required field (e.g. Start date) must come back as a 422 naming the field, the same shape the direct
API's 400 uses, so the card can ask for it instead of showing a bare 500."""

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


def _mcp():
    return JiraTarget(id="atlassian-mcp:conn-1:cloud-1", base_url=SITE, adapter="atlassian-mcp",
                      is_cloud=True, connection_id="conn-1", resource_id="cloud-1")


def setup_function(function):
    _drafts._pending_drafts.clear()


def _approve_with(mcp_result):
    draft_id = _drafts.create_draft(
        "jira-create",
        {"project": "ARQ", "summary": "Borrow nodes", "issue_type": "Request", "description": "d",
         "priority": "", "extra_fields": {}, "parent_key": "", "assignee_account_id": "",
         "jira_target": _mcp().to_dict()}, {})
    with patch("skills.jira.mutations.available_targets", return_value=[_mcp()]), \
         patch("skills.jira.mutations._registered_targets", return_value=[]), \
         patch("skills.jira.mutations.atlassian_mcp_jira_call", return_value=mcp_result):
        return TestClient(app).post(f"/api/drafts/{draft_id}/approve",
                                    headers={"X-CSRF-Token": _csrf()}, json=None)


def test_missing_required_fields_become_a_422_naming_each_field():
    r = _approve_with({"data": {
        "error": "MISSING_REQUIRED_FIELDS",
        "message": "Missing required fields: Start date.",
        "fields": [{"name": "Start date", "id": "customfield_10015"}],
    }})
    assert r.status_code == 422
    assert [f["name"] for f in r.json()["detail"]["fields"]] == ["Start date"]


def test_any_other_mcp_rejection_shows_jiras_message_on_a_500():
    r = _approve_with({"data": {"error": "FORBIDDEN", "message": "No permission to create issues."}})
    assert r.status_code == 500
    assert r.json()["detail"] == "Jira issue creation failed: No permission to create issues."
