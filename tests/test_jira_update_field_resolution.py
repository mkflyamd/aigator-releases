"""Jira update: extra_fields names and values are resolved against the issue's editmeta."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import MagicMock, patch

import pytest

from skills import _drafts
from skills.jira.field_shaping import (
    FieldShapeError,
    make_user_finder,
    resolve_field,
    shape_extra_fields,
    shape_value,
)
from skills.jira.mutations import JiraTarget

EDITMETA = {
    "fields": {
        "customfield_10100": {"name": "Additional comments", "operations": ["set"],
                              "schema": {"type": "string", "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textarea"}},
        "customfield_10101": {"name": "Due date", "operations": ["set"], "schema": {"type": "date"}},
        "customfield_10102": {"name": "Story points", "operations": ["set"], "schema": {"type": "number"}},
        "customfield_10103": {"name": "Team", "operations": ["set"], "schema": {"type": "option"},
                              "allowedValues": [{"id": "1", "value": "Compilers"}, {"id": "2", "value": "Runtime"}]},
        "customfield_10104": {"name": "Platforms", "operations": ["add", "set", "remove"],
                              "schema": {"type": "array", "items": "option"},
                              "allowedValues": [{"id": "5", "value": "Linux"}, {"id": "6", "value": "Windows"}]},
        "customfield_10105": {"name": "Reviewer", "operations": ["set"], "schema": {"type": "user"}},
        "customfield_10106": {"name": "Locked", "operations": ["add"], "schema": {"type": "array", "items": "string"}},
        "customfield_10107": {"name": "Plain note", "operations": ["set"], "schema": {"type": "string"}},
        "customfield_10108": {"name": "Starts", "operations": ["set"], "schema": {"type": "datetime"}},
        "priority": {"name": "Priority", "operations": ["set"], "schema": {"type": "priority"},
                     "allowedValues": [{"id": "1", "name": "P0"}, {"id": "2", "name": "P1"}, {"id": "3", "name": "P2"}]},
        "description": {"name": "Description", "operations": ["set"], "schema": {"type": "string", "system": "description"}},
    }
}


def _rich(text):
    return {"type": "doc", "version": 1, "text": text}


def _user_finder(people):
    return make_user_finder(lambda q: people, True)


def _shape(extra, *, is_cloud=True, people=None):
    return shape_extra_fields(
        extra, EDITMETA, "ARQ-1", is_cloud=is_cloud, to_rich_text=_rich,
        find_user=make_user_finder(lambda q: people or [], is_cloud),
    )


class TestResolveField:
    def test_by_name_is_case_insensitive(self):
        assert resolve_field("additional COMMENTS", EDITMETA["fields"], "ARQ-1") == "customfield_10100"

    def test_by_id_passes_through(self):
        assert resolve_field("customfield_10101", EDITMETA["fields"], "ARQ-1") == "customfield_10101"

    def test_unknown_lists_editable_names(self):
        with pytest.raises(FieldShapeError) as err:
            resolve_field("Nonexistent", EDITMETA["fields"], "ARQ-1")
        assert "Additional comments" in err.value.available
        assert "not an editable field" in str(err.value)

    def test_ambiguous_name_asks_for_id(self):
        meta = {"a": {"name": "Notes"}, "b": {"name": "notes"}}
        with pytest.raises(FieldShapeError, match="More than one"):
            resolve_field("Notes", meta, "ARQ-1")


class TestShapeValues:
    def test_date_formats_become_iso(self):
        fields, _, shown = _shape({"Due date": "Dec 31 2026"})
        assert fields["customfield_10101"] == "2026-12-31"
        assert shown["customfield_10101"] == "2026-12-31"

    def test_bad_date_is_rejected(self):
        with pytest.raises(FieldShapeError, match="YYYY-MM-DD"):
            _shape({"Due date": "next tuesday"})

    def test_datetime_keeps_its_offset_and_gets_millis(self):
        fields, _, _ = _shape({"Starts": "2026-12-31T09:30-08:00"})
        assert fields["customfield_10108"] == "2026-12-31T09:30:00.000-0800"
        fields, _, _ = _shape({"Starts": "2026-12-31T17:30Z"})
        assert fields["customfield_10108"] == "2026-12-31T17:30:00.000+0000"

    def test_datetime_without_timezone_is_not_guessed(self):
        with pytest.raises(FieldShapeError, match="no timezone"):
            _shape({"Starts": "2026-12-31T09:30"})

    def test_datetime_read_back_matches_the_same_instant_in_another_offset(self):
        from skills.jira.mutations import compare_jira_fields
        ok, bad = compare_jira_fields({"f": "2026-12-31T17:30:00.000+0000"}, {"f": "2026-12-31T09:30:00.000-0800"})
        assert ok and not bad
        ok, bad = compare_jira_fields({"f": "2026-12-31T17:30:00.000+0000"}, {"f": "2026-12-31T09:30:00.000+0000"})
        assert bad and not ok

    def test_sprint_ids_stay_numbers(self):
        meta = {"fields": {"customfield_10020": {"name": "Sprint", "operations": ["set"],
                                                 "schema": {"type": "array", "items": "json"}}}}
        for given in (123, "123", [123], ["123"]):
            fields, _, _ = shape_extra_fields({"Sprint": given}, meta, "ARQ-1", is_cloud=True,
                                              to_rich_text=_rich, find_user=None)
            assert fields["customfield_10020"] == [123]

    def test_option_array_without_allowed_values_uses_value(self):
        meta = {"fields": {"customfield_1": {"name": "Tags", "operations": ["set"],
                                             "schema": {"type": "array", "items": "option"}}}}
        fields, _, _ = shape_extra_fields({"Tags": "a, b"}, meta, "ARQ-1", is_cloud=True,
                                          to_rich_text=_rich, find_user=None)
        assert fields["customfield_1"] == [{"value": "a"}, {"value": "b"}]

    def test_cascading_parent_keeps_a_slash(self):
        meta = {"fields": {"customfield_2": {"name": "Area", "operations": ["set"],
                                             "schema": {"type": "option-with-child"},
                                             "allowedValues": [{"id": "9", "value": "CI/CD"}]}}}
        fields, _, _ = shape_extra_fields({"Area": "CI/CD"}, meta, "ARQ-1", is_cloud=True,
                                          to_rich_text=_rich, find_user=None)
        assert fields["customfield_2"] == {"id": "9"}

    def test_number_parsed(self):
        fields, _, _ = _shape({"Story points": "5"})
        assert fields["customfield_10102"] == 5
        fields, _, _ = _shape({"Story points": "2.5"})
        assert fields["customfield_10102"] == 2.5

    def test_bad_number_is_rejected(self):
        with pytest.raises(FieldShapeError, match="not a number"):
            _shape({"Story points": "lots"})

    def test_single_choice_by_label_becomes_id(self):
        fields, _, shown = _shape({"Team": "runtime"})
        assert fields["customfield_10103"] == {"id": "2"}
        assert shown["customfield_10103"] == "Runtime"

    def test_priority_by_name_becomes_id(self):
        fields, names, _ = _shape({"Priority": "P1"})
        assert fields["priority"] == {"id": "2"}
        assert names["priority"] == "Priority"

    def test_unknown_choice_lists_real_ones(self):
        with pytest.raises(FieldShapeError) as err:
            _shape({"Team": "Marketing"})
        assert err.value.available == ["Compilers", "Runtime"]
        assert "Compilers" in str(err.value)

    def test_multi_choice_from_comma_list(self):
        fields, _, shown = _shape({"Platforms": "Linux, Windows"})
        assert fields["customfield_10104"] == [{"id": "5"}, {"id": "6"}]
        assert shown["customfield_10104"] == "Linux, Windows"

    def test_already_structured_value_passes_through(self):
        fields, _, _ = _shape({"Team": {"id": "1"}})
        assert fields["customfield_10103"] == {"id": "1"}

    def test_textarea_is_rich_text_on_cloud(self):
        fields, _, shown = _shape({"Additional comments": "hello"})
        assert fields["customfield_10100"] == _rich("hello")
        assert shown["customfield_10100"] == "hello"

    def test_textarea_is_plain_on_server(self):
        fields, _, _ = _shape({"Additional comments": "hello"}, is_cloud=False)
        assert fields["customfield_10100"] == "hello"

    def test_single_line_string_stays_plain_on_cloud(self):
        fields, _, _ = _shape({"Plain note": "hello"})
        assert fields["customfield_10107"] == "hello"

    def test_description_is_rich_on_cloud(self):
        fields, _, _ = _shape({"description": "hello"})
        assert fields["description"] == _rich("hello")

    def test_operation_without_set_is_refused(self):
        with pytest.raises(FieldShapeError, match="only allows add"):
            _shape({"Locked": "x"})


class TestUsers:
    PEOPLE = [{"accountId": "acc-1", "displayName": "Wasim Bachani", "emailAddress": "wasim@example.com"}]

    def test_cloud_user_resolved_to_account_id(self):
        fields, _, shown = _shape({"Reviewer": "Wasim"}, people=self.PEOPLE)
        assert fields["customfield_10105"] == {"accountId": "acc-1"}
        assert shown["customfield_10105"] == "Wasim Bachani"

    def test_server_user_resolved_to_name(self):
        people = [{"name": "wbachani", "displayName": "Wasim Bachani"}]
        fields, _, _ = _shape({"Reviewer": "Wasim"}, is_cloud=False, people=people)
        assert fields["customfield_10105"] == {"name": "wbachani"}

    def test_two_people_are_not_guessed(self):
        people = self.PEOPLE + [{"accountId": "acc-2", "displayName": "Wasim Khan"}]
        with pytest.raises(FieldShapeError, match="more than one person"):
            _shape({"Reviewer": "Wasim"}, people=people)

    def test_exact_name_wins_over_prefix_matches(self):
        people = self.PEOPLE + [{"accountId": "acc-2", "displayName": "Wasim Bachani Jr"}]
        fields, _, _ = _shape({"Reviewer": "Wasim Bachani"}, people=people)
        assert fields["customfield_10105"] == {"accountId": "acc-1"}

    def test_no_match_is_an_error(self):
        with pytest.raises(FieldShapeError, match="No Jira user"):
            _shape({"Reviewer": "Nobody"}, people=[])

    def test_account_id_skips_the_search(self):
        search = MagicMock(side_effect=AssertionError("search must not run for an account id"))
        found = make_user_finder(search, True)("5b10ac8d82e05b22cc7d4ef5")
        assert found["field_value"] == {"accountId": "5b10ac8d82e05b22cc7d4ef5"}  # pragma: allowlist secret


def test_shape_value_none_passes_through():
    assert shape_value({"name": "X"}, None, is_cloud=True, to_rich_text=_rich, find_user=None) == (None, "")


# ── through the tool ─────────────────────────────────────────────────────────

def _target(cloud=True):
    return JiraTarget(id="builtin:https://jira.example.com", base_url="https://jira.example.com",
                      adapter="builtin-rest", is_cloud=cloud)


def _api(editmeta=EDITMETA, users=None, editmeta_error=None):
    def fake(method, path, body=None):
        if path.endswith("/editmeta"):
            if editmeta_error:
                raise RuntimeError(editmeta_error)
            return editmeta
        if path.startswith("user/search"):
            return users or []
        return {"fields": {}}
    return MagicMock(side_effect=fake)


def _run(extra, *, api=None, target=None):
    import json
    with patch("skills.jira.tools.resolve_target_for_context", return_value=target or _target()), \
         patch("skills.jira.tools.jira_api", api or _api()):
        from skills.jira.tools import _tool_jira_update_issue
        return _tool_jira_update_issue("ARQ-1", extra_fields=json.dumps(extra))


class TestUpdateTool:
    def setup_method(self):
        _drafts._pending_drafts.clear()

    def test_names_are_resolved_and_draft_carries_friendly_names(self):
        result = _run({"Due date": "Dec 31 2026", "Priority": "P1"})
        data = result["data"]
        assert data["fields"] == {"customfield_10101": "2026-12-31", "priority": {"id": "2"}}
        assert data["field_names"] == {"customfield_10101": "Due date", "priority": "Priority"}
        assert data["field_display"]["customfield_10101"] == "2026-12-31"
        draft = _drafts.get_draft(data["draft_id"])
        assert draft["params"]["fields"] == data["fields"]

    def test_user_value_is_searched_on_the_target(self):
        api = _api(users=[{"accountId": "acc-1", "displayName": "Wasim Bachani"}])
        result = _run({"Reviewer": "Wasim"}, api=api)
        assert result["data"]["fields"] == {"customfield_10105": {"accountId": "acc-1"}}
        assert any(c.args[1].startswith("user/search?query=Wasim") for c in api.call_args_list)

    def test_server_searches_by_username(self):
        api = _api(users=[{"name": "wb", "displayName": "Wasim Bachani"}])
        result = _run({"Reviewer": "Wasim"}, api=api, target=_target(cloud=False))
        assert result["data"]["fields"] == {"customfield_10105": {"name": "wb"}}
        assert any(c.args[1].startswith("user/search?username=Wasim") for c in api.call_args_list)

    def test_unknown_field_returns_error_and_available_names(self):
        result = _run({"Nope": "x"})
        assert "error" in result and "_draft" not in result
        assert "Additional comments" in result["available"]

    def test_bad_value_returns_the_real_choices(self):
        result = _run({"Team": "Marketing"})
        assert result["available"] == ["Compilers", "Runtime"]

    def test_editmeta_failure_fails_closed(self):
        result = _run({"Due date": "2026-12-31"}, api=_api(editmeta_error="HTTP 500"))
        assert "Not guessing field ids" in result["error"]
        assert "_draft" not in result

    def test_editmeta_is_fetched_once_with_issue_type(self):
        import json
        api = _api()
        with patch("skills.jira.tools.resolve_target_for_context", return_value=_target()), \
             patch("skills.jira.tools.jira_api", api):
            from skills.jira.tools import _tool_jira_update_issue
            result = _tool_jira_update_issue("ARQ-1", issue_type="Task", extra_fields=json.dumps({"Due date": "2026-12-31"}))
        # issuetype is not editable in EDITMETA, so the type guard answers first.
        assert "issuetype" in result["error"]
        editmeta_calls = [c for c in api.call_args_list if c.args[1].endswith("/editmeta")]
        assert len(editmeta_calls) == 1

    def test_atlassian_mcp_passes_fields_through_raw(self):
        target = JiraTarget(id="atlassian-mcp:c:r", base_url="https://jira.example.com", adapter="atlassian-mcp",
                            is_cloud=True, connection_id="c", resource_id="r")
        direct = MagicMock(side_effect=AssertionError("direct API must not be used"))
        with patch("skills.jira.tools.resolve_target_for_context", return_value=target), \
             patch("skills.jira.tools.jira_api", direct), \
             patch("skills.jira.mutations.atlassian_mcp_jira_call", return_value={"data": {"key": "ARQ-1"}}):
            import json
            from skills.jira.tools import _tool_jira_update_issue
            result = _tool_jira_update_issue("ARQ-1", extra_fields=json.dumps({"customfield_10101": "2026-12-31"}))
        assert result["data"]["fields"] == {"customfield_10101": "2026-12-31"}
        assert result["data"]["field_names"] == {}
