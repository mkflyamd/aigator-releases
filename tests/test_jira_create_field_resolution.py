"""Jira create: extra_fields names and values are resolved against the create screen's meta."""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import MagicMock, patch

import pytest

from skills import _drafts
from skills.jira.field_shaping import FieldShapeError, fetch_create_fields, shape_create_fields
from skills.jira.mutations import JiraTarget

FIELDS = {
    "customfield_10101": {"name": "Due date", "schema": {"type": "date"}},
    "fixVersions": {"name": "Fix Version/s", "schema": {"type": "array", "items": "version"},
                    "allowedValues": [{"id": "1", "name": "2026.1"}, {"id": "2", "name": "2026.2"}]},
    "customfield_10105": {"name": "Reviewer", "schema": {"type": "user"}},
}
CLASSIC = {"projects": [{"issuetypes": [{"name": "Request", "fields": FIELDS}, {"name": "Bug", "fields": {}}]}]}


def _rich(text):
    return {"type": "doc", "version": 1, "text": text}


def _shape(extra, meta=FIELDS):
    return shape_create_fields(extra, meta, "a new Request in ARQ", is_cloud=True, to_rich_text=_rich,
                               find_user=MagicMock())


class TestShapeCreateFields:
    def test_names_become_ids_and_shapes(self):
        fields, names, shown = _shape({"Due date": "Dec 31 2026", "Fix Version/s": "2026.2"})
        assert fields == {"customfield_10101": "2026-12-31", "fixVersions": [{"id": "2"}]}
        assert names == {"customfield_10101": "Due date", "fixVersions": "Fix Version/s"}
        assert shown["fixVersions"] == "2026.2"

    def test_ids_on_the_screen_are_shaped_too(self):
        fields, _, _ = _shape({"customfield_10101": "2026/12/31"})
        assert fields == {"customfield_10101": "2026-12-31"}

    def test_an_id_the_screen_lacks_is_sent_as_given(self):
        fields, names, _ = _shape({"customfield_99999": "x", "assignee": {"accountId": "acc-1"}})
        assert fields == {"customfield_99999": "x", "assignee": {"accountId": "acc-1"}}
        assert names == {}

    def test_a_lowercase_human_name_is_not_taken_for_an_id(self):
        with pytest.raises(FieldShapeError) as err:
            _shape({"severity": "High"})
        assert "Due date" in err.value.available
        with pytest.raises(FieldShapeError, match="no field list"):
            _shape({"sprint": "12"}, meta={})

    def test_an_unknown_name_lists_the_screen_fields(self):
        with pytest.raises(FieldShapeError) as err:
            _shape({"Nope": "x"})
        assert "Due date" in err.value.available
        assert "creating a new Request in ARQ" in str(err.value)

    def test_a_bad_value_lists_the_real_choices(self):
        with pytest.raises(FieldShapeError) as err:
            _shape({"Fix Version/s": "2027.9"})
        assert err.value.available == ["2026.1", "2026.2"]

    def test_no_meta_still_sends_ids_but_never_guesses_a_name(self):
        fields, _, _ = _shape({"customfield_10101": "2026-12-31"}, meta={})
        assert fields == {"customfield_10101": "2026-12-31"}
        with pytest.raises(FieldShapeError, match="no field list"):
            _shape({"Due date": "2026-12-31"}, meta={})


class TestFetchCreateFields:
    def test_classic_form_picks_the_issue_type(self):
        get = MagicMock(return_value=CLASSIC)
        assert fetch_create_fields(get, "ARQ", "request") == FIELDS

    def test_paginated_form_when_classic_is_gone(self):
        def get(path):
            if path.startswith("issue/createmeta?"):
                raise RuntimeError("404")
            if path.endswith("/issuetypes"):
                return {"values": [{"id": "7", "name": "Request"}]}
            return {"values": [{"fieldId": "customfield_10101", "name": "Due date", "schema": {"type": "date"}}]}
        found = fetch_create_fields(get, "ARQ", "Request")
        assert list(found) == ["customfield_10101"]

    def test_paginated_form_reads_every_page(self):
        pages = {0: {"values": [{"fieldId": "a", "name": "A"}], "isLast": False},
                 1: {"values": [{"fieldId": "b", "name": "B"}], "isLast": True}}

        def get(path):
            if path.startswith("issue/createmeta?"):
                raise RuntimeError("404")
            if path.endswith("/issuetypes"):
                return {"values": [{"id": "7", "name": "Request"}]}
            return pages[int(path.rsplit("startAt=", 1)[1]) if "startAt=" in path else 0]
        assert list(fetch_create_fields(get, "ARQ", "Request")) == ["a", "b"]

    def test_unknown_issue_type_gives_nothing(self):
        def get(path):
            if path.startswith("issue/createmeta?"):
                return {"projects": []}
            return {"values": [{"id": "7", "name": "Task"}]}
        assert fetch_create_fields(get, "ARQ", "Request") == {}


# ── through the tool ─────────────────────────────────────────────────────────

def _target(cloud=True):
    return JiraTarget(id="builtin:https://jira.example.com", base_url="https://jira.example.com",
                      adapter="builtin-rest", is_cloud=cloud)


def _api(meta=CLASSIC, meta_error=None):
    def fake(method, path, body=None):
        if path.startswith("issue/createmeta"):
            if meta_error:
                raise RuntimeError(meta_error)
            return meta
        return {}
    return MagicMock(side_effect=fake)


def _open(extra, *, api=None, target=None):
    with patch("skills.jira.tools.resolve_target_for_project", return_value=target or _target()), \
         patch("skills.jira.tools.jira_api", api or _api()), \
         patch("skills.jira.tools._tool_jira_get_project_meta", return_value={"issue_types": []}):
        from skills.jira.tools import _tool_jira_open_create_form
        return _tool_jira_open_create_form(project="ARQ", summary="s", issue_type="Request",
                                           extra_fields=json.dumps(extra))


class TestCreateTool:
    def setup_method(self):
        _drafts._pending_drafts.clear()

    def test_names_are_resolved_and_the_card_data_carries_friendly_names(self):
        result = _open({"Due date": "Dec 31 2026", "Fix Version/s": "2026.1"})
        data = result["data"]
        assert data["fields"] == {"customfield_10101": "2026-12-31", "fixVersions": [{"id": "1"}]}
        assert data["field_names"]["fixVersions"] == "Fix Version/s"
        assert data["field_display"]["customfield_10101"] == "2026-12-31"
        draft = _drafts.get_draft(data["draft_id"])
        assert draft["params"]["extra_fields"] == data["fields"]

    def test_a_bad_value_returns_the_choices_and_stages_nothing(self):
        result = _open({"Fix Version/s": "2027.9"})
        assert "_draft" not in result
        assert result["available"] == ["2026.1", "2026.2"]
        assert not _drafts._pending_drafts

    def test_an_unreadable_screen_still_lets_an_id_through(self):
        result = _open({"customfield_10101": "2026-12-31"}, api=_api(meta_error="HTTP 500"))
        assert result["data"]["fields"] == {"customfield_10101": "2026-12-31"}

    def test_an_unreadable_screen_refuses_a_name(self):
        result = _open({"Due date": "2026-12-31"}, api=_api(meta_error="HTTP 500"))
        assert "no field list" in result["error"]
        assert "_draft" not in result

    def test_a_named_field_counts_as_filled_for_required_checks(self):
        meta = {"issue_types": [{"name": "Request", "required_fields": [
            {"key": "customfield_10101", "name": "Due date", "type": "date", "required": True, "allowed": []}]}]}
        with patch("skills.jira.tools.resolve_target_for_project", return_value=_target()), \
             patch("skills.jira.tools.jira_api", _api()), \
             patch("skills.jira.tools._tool_jira_get_project_meta", return_value=meta):
            from skills.jira.tools import _tool_jira_open_create_form
            result = _tool_jira_open_create_form(project="ARQ", summary="s", issue_type="Request",
                                                 extra_fields=json.dumps({"Due date": "2026-12-31"}))
        assert "unfilled_required_fields" not in result

    def test_atlassian_mcp_passes_fields_through_raw(self):
        target = JiraTarget(id="atlassian-mcp:c:r", base_url="https://jira.example.com", adapter="atlassian-mcp",
                            is_cloud=True, connection_id="c", resource_id="r")
        direct = MagicMock(side_effect=AssertionError("direct API must not be used"))
        with patch("skills.jira.tools.resolve_target_for_project", return_value=target), \
             patch("skills.jira.tools.jira_api", direct), \
             patch("skills.jira.mutations.atlassian_mcp_jira_call", return_value=[{"key": "ARQ", "name": "ARQ"}]):
            from skills.jira.tools import _tool_jira_open_create_form
            result = _tool_jira_open_create_form(project="ARQ", summary="s", issue_type="",
                                                 extra_fields=json.dumps({"customfield_10101": "2026-12-31"}))
        assert result["data"]["fields"] == {"customfield_10101": "2026-12-31"}
        assert result["data"]["field_names"] == {}
