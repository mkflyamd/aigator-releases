"""The create-form validator must only report required fields the model still has to supply.

Description is sent by the create path whenever the model provided one, and Jira defaults
Reporter to the authenticated caller, so neither may be reported as missing. Reporting them
made the model stop with "required fields still missing" on a draft that was complete."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import patch

from skills import _drafts
from skills.jira.mutations import JiraTarget

TARGET = JiraTarget(id="builtin:https://jira.example.com", base_url="https://jira.example.com",
                    adapter="builtin-rest", is_cloud=True)


def _meta(*required):
    return {"issue_types": [{"name": "Request", "required_fields": [
        {"key": k, "name": n, "type": "string", "required": True, "allowed": []} for k, n in required]}]}


def setup_function(function):
    _drafts._pending_drafts.clear()


def _open(meta, **kwargs):
    with patch("skills.jira.tools.resolve_target_for_project", return_value=TARGET), \
         patch("skills.jira.tools._tool_jira_get_project_meta", return_value=meta):
        from skills.jira.tools import _tool_jira_open_create_form
        return _tool_jira_open_create_form(project="ARQ", summary="s", issue_type="Request", **kwargs)


def _unfilled_keys(result):
    return [f["key"] for f in result.get("unfilled_required_fields", [])]


def test_provided_description_and_default_reporter_are_not_reported_missing():
    meta = _meta(("description", "Description"), ("reporter", "Reporter"), ("duedate", "Due date"))
    result = _open(meta, description="Need 2 nodes", extra_fields='{"duedate": "2026-12-20"}')
    assert _unfilled_keys(result) == []
    assert "still missing" not in result["_user_message"]


def test_empty_description_is_still_reported_missing():
    meta = _meta(("description", "Description"), ("reporter", "Reporter"))
    result = _open(meta, description="")
    assert _unfilled_keys(result) == ["description"]


def test_other_required_fields_are_still_reported():
    meta = _meta(("description", "Description"), ("reporter", "Reporter"), ("duedate", "Due date"))
    result = _open(meta, description="Need 2 nodes")
    assert _unfilled_keys(result) == ["duedate"]
