"""When Jira rejects a create over fields the project requires, the approve answers 422 with the
fields Jira named (id, name, type, allowed values). The user fills them on the card and the same
approve retries with ``field_values``. Only fields Jira named are accepted, coerced by type."""

import asyncio
import json
import pathlib
import time
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import patch

from app import app
from fastapi.testclient import TestClient
from skills import _drafts
from skills.jira.mutations import JiraTarget

SITE = "https://jira.example.com"
START = "customfield_10015"
TEAM = "customfield_10040"

CREATE_META = {"projects": [{"key": "ARQ", "issuetypes": [
    {"name": "Bug", "fields": {"customfield_99999": {"name": "Other", "schema": {"type": "string"}}}},
    {"name": "Request", "fields": {
        START: {"name": "Start date", "required": False, "schema": {"type": "date"}},
        TEAM: {"name": "Team", "required": True, "schema": {"type": "option"},
               "allowedValues": [{"id": "11", "value": "Red"}, {"id": "12", "value": "Blue"}]},
        "summary": {"name": "Summary", "required": True, "schema": {"type": "string"}},
    }},
]}]}


OPTIONAL_TEAM_META = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
    START: {"name": "Start date", "required": False, "schema": {"type": "date"}},
    TEAM: {"name": "Team", "required": False, "schema": {"type": "option"},
           "allowedValues": [{"id": "11", "value": "Red"}, {"id": "12", "value": "Blue"}]},
    "summary": {"name": "Summary", "required": True, "schema": {"type": "string"}},
}}]}]}


def _csrf():
    from security import get_csrf_token
    return get_csrf_token("testserver")


def _direct():
    return JiraTarget(id=f"builtin:{SITE}", base_url=SITE, adapter="builtin-rest", is_cloud=True)


def _mcp():
    return JiraTarget(id="atlassian-mcp:conn-1:cloud-1", base_url=SITE, adapter="atlassian-mcp",
                      is_cloud=True, connection_id="conn-1", resource_id="cloud-1")


def setup_function(function):
    _drafts._pending_drafts.clear()


def _draft(target=None, **extra):
    params = {"project": "ARQ", "summary": "Borrow nodes", "issue_type": "Request", "description": "d",
              "priority": "", "extra_fields": {}, "parent_key": "", "assignee_account_id": "",
              "jira_target": (target or _direct()).to_dict()}
    params.update(extra)
    return _drafts.create_draft("jira-create", params, {})


def _rest(errors, posted, meta=CREATE_META, always=False):
    """Direct REST: create-meta answers ``meta``, the first create is rejected with ``errors``
    unless the posted fields already carry them, then it succeeds."""
    def _call(target, verb, path, body=None):
        if verb == "GET" and "createmeta" in path:
            if meta is None:
                raise RuntimeError("HTTP 404: no create-meta")
            return meta
        if verb == "POST" and path == "issue":
            posted.append(body["fields"])
            if errors and (always or not all(k in body["fields"] for k in errors)):
                raise RuntimeError("HTTP 400: " + json.dumps({"errorMessages": [], "errors": errors}))
            return {"key": "ARQ-9"}
        return {"key": "ARQ-9", "fields": {"summary": "Borrow nodes"}}
    return _call


def _approve(draft_id, rest, body=None, mcp_targets=(), mcp=None, targets=None):
    with patch("skills.jira.mutations.available_targets", return_value=targets or [_direct()]), \
         patch("skills.jira.mutations._registered_targets", return_value=list(mcp_targets)), \
         patch("skills.jira.api.jira_browse_url", return_value=SITE), \
         patch("skills.jira.api.jira_api_for_target", side_effect=rest), \
         patch("skills.jira.mutations.atlassian_mcp_jira_call", side_effect=mcp or (lambda *a, **k: {})):
        return TestClient(app).post(f"/api/drafts/{draft_id}/approve",
                                    headers={"X-CSRF-Token": _csrf()}, json=body)


def test_rejection_names_each_field_with_its_type_and_allowed_values():
    errors = {START: "Start date is required.", TEAM: "Team is required."}
    r = _approve(_draft(), _rest(errors, []))
    assert r.status_code == 422
    by_id = {f["id"]: f for f in r.json()["detail"]["fields"]}
    assert by_id[START] == {"id": START, "name": "Start date", "message": "Start date is required.",
                            "type": "date", "allowed": []}
    assert by_id[TEAM]["type"] == "option"
    assert by_id[TEAM]["allowed"] == [{"id": "11", "name": "Red"}, {"id": "12", "name": "Blue"}]


def test_without_create_meta_the_field_is_still_offered_as_plain_text():
    r = _approve(_draft(), _rest({START: "Start date is required."}, [], meta=None))
    assert r.status_code == 422
    assert r.json()["detail"]["fields"] == [
        {"id": START, "name": START, "message": "Start date is required.", "type": "", "allowed": []}]


def test_summary_and_description_errors_are_not_repair_fields():
    r = _approve(_draft(), _rest({"summary": "Summary is too long."}, [], meta=OPTIONAL_TEAM_META, always=True))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["fields"] == [] and detail["messages"] == ["Summary is too long."]
    assert detail["finish_url"] == f"{SITE}/secure/CreateIssue!default.jspa"


def test_the_retry_sends_the_coerced_values_and_creates_the_issue():
    errors = {START: "Start date is required.", TEAM: "Team is required."}
    posted = []
    draft_id = _draft()
    rest = _rest(errors, posted)
    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {START: "2026-12-31", TEAM: "blue"}})
    assert r.status_code == 200, r.text
    assert posted[-1][START] == "2026-12-31"
    assert posted[-1][TEAM] == {"id": "12"}
    assert posted[-1]["summary"] == "Borrow nodes"


def test_a_field_jira_did_not_name_is_refused_and_nothing_is_sent():
    posted = []
    draft_id = _draft()
    rest = _rest({START: "Start date is required."}, posted)
    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {"customfield_77777": "x"}})
    assert r.status_code == 400
    assert len(posted) == 1


def test_field_values_before_any_rejection_are_refused():
    r = _approve(_draft(), _rest({}, []), body={"field_values": {START: "2026-12-31"}})
    assert r.status_code == 400


def test_a_bad_value_is_a_plain_400_and_the_draft_stays_retryable():
    posted = []
    draft_id = _draft()
    rest = _rest({START: "Start date is required."}, posted)
    assert _approve(draft_id, rest).status_code == 422
    for bad in ("next friday", "", "2026-13-40"):
        r = _approve(draft_id, rest, body={"field_values": {START: bad}})
        assert r.status_code == 400, bad
    assert len(posted) == 1
    r = _approve(draft_id, rest, body={"field_values": {START: "2026-12-31"}})
    assert r.status_code == 200


def test_an_option_outside_the_allowed_list_is_refused():
    draft_id = _draft()
    rest = _rest({TEAM: "Team is required."}, [])
    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {TEAM: "Green"}})
    assert r.status_code == 400
    assert "Red" in r.json()["detail"] and "Blue" in r.json()["detail"]


def test_a_second_rejection_rebuilds_the_list_from_what_jira_now_names():
    posted = []
    draft_id = _draft()
    first = {START: "Start date is required."}
    calls = {"n": 0}
    base = _rest(first, posted)

    def rest(target, verb, path, body=None):
        if verb == "POST" and path == "issue":
            calls["n"] += 1
            if calls["n"] == 2:
                posted.append(body["fields"])
                raise RuntimeError("HTTP 400: " + json.dumps({"errors": {TEAM: "Team is required."}}))
        return base(target, verb, path, body)

    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {START: "2026-12-31"}})
    assert r.status_code == 422
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [TEAM]
    r = _approve(draft_id, rest, body={"field_values": {TEAM: "Red"}})
    assert r.status_code == 200
    assert posted[-1][START] == "2026-12-31" and posted[-1][TEAM] == {"id": "11"}


def _rest_messages(messages, posted):
    """Create is rejected with a bare `errorMessages` list (a workflow validator) until START is sent."""
    base = _rest({}, posted, meta=OPTIONAL_TEAM_META)

    def _call(target, verb, path, body=None):
        if verb == "POST" and path == "issue" and START not in body["fields"]:
            posted.append(body["fields"])
            raise RuntimeError("HTTP 400: " + json.dumps({"errorMessages": messages, "errors": {}}))
        return base(target, verb, path, body)
    return _call


def test_a_field_named_only_in_error_messages_becomes_a_repair_field():
    posted = []
    draft_id = _draft()
    rest = _rest_messages(["Field Start date is required."], posted)
    r = _approve(draft_id, rest)
    assert r.status_code == 422
    assert r.json()["detail"]["fields"] == [
        {"id": START, "name": "Start date", "message": "Field Start date is required.",
         "type": "date", "allowed": []}]
    r = _approve(draft_id, rest, body={"field_values": {START: "2026-12-31"}})
    assert r.status_code == 200, r.text
    assert START not in posted[0] and posted[-1][START] == "2026-12-31"


def test_error_messages_naming_no_field_keep_the_plain_error():
    r = _approve(_draft(), _rest_messages(["Something else went wrong."], []))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["fields"] == [] and detail["messages"] == ["Something else went wrong."]
    assert detail["finish_url"].startswith("https://")


def test_every_rejection_carries_the_same_envelope():
    r = _approve(_draft(), _rest({"priority": "The priority selected is invalid."}, [], always=True))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert set(detail) == {"fields", "messages", "finish_url", "blocked"}
    assert detail["messages"] == [] and detail["fields"]


def test_a_field_id_or_page_dump_is_never_shown_as_jiras_words():
    from routes import drafts
    assert drafts._rejection_lines(["customfield_10042", "<html>oops</html>", "", None]) == [drafts._REJECTION_FALLBACK]
    assert drafts._rejection_lines(["Start date is required.", "x" * 900]) == [
        "Start date is required.", "x" * 300]
    assert drafts._rejection_lines(["Field Start date is required.", "Field owner missing"]) == [
        "Start date is required.", "Field owner missing"]


def test_an_mcp_error_with_no_key_ends_with_jiras_words_and_a_link():
    mcp_result = {"data": {"error": "FORBIDDEN", "message": "No permission to create issues."}}
    draft_id = _draft(_mcp())
    r = _approve(draft_id, _rest({}, []), mcp=lambda *a, **k: mcp_result, targets=[_mcp()])
    detail = r.json()["detail"]
    assert r.status_code == 422
    assert detail["fields"] == [] and detail["messages"] == ["No permission to create issues."]
    assert _drafts.get_draft(draft_id)["status"] == "pending"
    assert detail["finish_url"] == f"{SITE}/secure/CreateIssue!default.jspa"


def test_a_rejection_that_names_no_field_forgets_the_earlier_rejected_fields():
    from routes import drafts
    p = {"rejected_fields": [{"id": START}]}
    asyncio.run(drafts._rejection_error(p, _direct(), ["Something else."]))
    assert p["rejected_fields"] == []


def test_a_site_that_is_not_https_gets_no_finish_link():
    from routes import drafts
    http_target = JiraTarget(id="builtin:x", base_url="http://jira.local", adapter="builtin-rest", is_cloud=False)
    assert drafts._finish_in_jira_url(http_target) is None
    assert drafts._finish_in_jira_url(None) is None
    assert drafts._finish_in_jira_url(_direct()) == f"{SITE}/secure/CreateIssue!default.jspa"


PROJECT = {"id": "10042", "key": "ARQ", "issueTypes": [{"id": "10001", "name": "Bug"},
                                                       {"id": "10007", "name": "Request"}]}


def _rest_with_project(project, calls):
    """A rejected create whose ``project/ARQ`` lookup answers ``project`` (or raises it)."""
    base = _rest_messages(["A workflow rule blocked this."], [])

    def _call(target, verb, path, body=None):
        if verb == "GET" and path.startswith("project/"):
            calls.append(path)
            if isinstance(project, Exception):
                raise project
            if callable(project):
                return project()
            return project
        return base(target, verb, path, body)
    return _call


def _finish_url(project, draft=None, targets=None, **extra):
    calls: list[str] = []
    r = _approve(draft or _draft(**extra), _rest_with_project(project, calls), targets=targets)
    assert r.status_code == 422, r.text
    return r.json()["detail"]["finish_url"], calls


def test_the_finish_link_opens_the_create_page_with_the_project_type_and_summary_filled_in():
    url, calls = _finish_url(PROJECT)
    assert url == f"{SITE}/secure/CreateIssueDetails!init.jspa?pid=10042&issuetype=10007&summary=Borrow%20nodes&description=d"
    assert calls == ["project/ARQ"]


def test_the_summary_is_encoded_and_kept_to_one_line():
    url, _ = _finish_url(PROJECT, summary="Fix & ship #1" + chr(10) + "  now=100%")
    assert "&summary=Fix%20%26%20ship%20%231%20now%3D100%25&description=d" in url


def test_an_issue_type_jira_does_not_list_still_fills_the_project_and_summary():
    url, _ = _finish_url(PROJECT, issue_type="Epic")
    assert url == f"{SITE}/secure/CreateIssueDetails!init.jspa?pid=10042&summary=Borrow%20nodes&description=d"


def test_a_failed_project_lookup_leaves_the_plain_link():
    plain = f"{SITE}/secure/CreateIssue!default.jspa"
    assert _finish_url(RuntimeError("HTTP 403: nope"))[0] == plain
    assert _finish_url({})[0] == plain
    assert _finish_url({"id": "10042; rm", "issueTypes": []})[0] == plain
    assert _finish_url({"id": None, "issueTypes": "x"})[0] == plain


def test_a_slow_project_lookup_gives_up_and_leaves_the_plain_link(monkeypatch):
    from routes import drafts
    monkeypatch.setattr(drafts, "_FINISH_LOOKUP_SECONDS", 0.05)
    url, _ = _finish_url(lambda: time.sleep(0.3) or PROJECT)
    assert url == f"{SITE}/secure/CreateIssue!default.jspa"


def test_a_non_digit_type_id_is_dropped_but_the_project_id_stays():
    url, _ = _finish_url({"id": "10042", "issueTypes": [{"id": "a&b", "name": "Request"}]})
    assert url == f"{SITE}/secure/CreateIssueDetails!init.jspa?pid=10042&summary=Borrow%20nodes&description=d"


def test_a_stray_entry_in_the_type_list_does_not_lose_the_project_id():
    url, _ = _finish_url({"id": "10042", "issueTypes": ["x", None, {"id": "10007", "name": "Request"}]})
    assert url == f"{SITE}/secure/CreateIssueDetails!init.jspa?pid=10042&issuetype=10007&summary=Borrow%20nodes&description=d"


def test_an_mcp_target_looks_nothing_up_and_gets_the_plain_link():
    url, calls = _finish_url(PROJECT, draft=_draft(_mcp()), targets=[_mcp()])
    assert url == f"{SITE}/secure/CreateIssue!default.jspa"
    assert calls == []


def test_the_longest_field_name_wins_when_one_name_contains_another():
    from routes.drafts import _rejected_fields
    details = {"d": {"name": "Date", "type": "date", "allowed": []},
               START: {"name": "Start date", "type": "date", "allowed": []}}
    fields = _rejected_fields({}, [], details, ["Field Start date is required."])
    assert [f["id"] for f in fields] == [START]


def test_atlassian_mcp_missing_fields_are_merged_with_the_direct_rejection():
    mcp_result = {"data": {"error": "MISSING_REQUIRED_FIELDS", "message": "Missing required fields: Start date.",
                           "fields": [{"name": "Start date", "id": START}]}}
    r = _approve(_draft(), _rest({START: "Start date is required."}, [], meta=OPTIONAL_TEAM_META),
                 mcp_targets=[_mcp()], mcp=lambda *a, **k: mcp_result)
    assert r.status_code == 422
    fields = r.json()["detail"]["fields"]
    assert [f["id"] for f in fields] == [START]
    assert fields[0]["type"] == "date"
    assert fields[0]["message"] == "Start date is required."


def test_atlassian_mcp_only_site_still_offers_the_field_it_named():
    mcp_result = {"data": {"error": "MISSING_REQUIRED_FIELDS", "message": "Missing required fields: Start date.",
                           "fields": [{"name": "Start date", "id": START}]}}
    r = _approve(_draft(_mcp()), _rest({}, []), mcp=lambda *a, **k: mcp_result, targets=[_mcp()])
    assert r.status_code == 422
    assert r.json()["detail"]["fields"] == [
        {"id": START, "name": "Start date", "message": "Required by this Jira project.", "type": "", "allowed": []}]


def _paginated_rest(errors, posted):
    """A site where the classic create-meta is gone and only the per-issue-type form answers."""
    base = _rest(errors, posted)

    def _call(target, verb, path, body=None):
        if verb == "GET" and path.startswith("issue/createmeta?"):
            raise RuntimeError("HTTP 404: deprecated")
        if verb == "GET" and path.endswith("/issuetypes"):
            return {"values": [{"id": "5", "name": "Bug"}, {"id": "7", "name": "Request"}]}
        if verb == "GET" and path.endswith("/issuetypes/7"):
            return {"values": [
                {"fieldId": TEAM, "name": "Team", "schema": {"type": "option"},
                 "allowedValues": [{"id": "11", "value": "Red"}, {"id": "12", "value": "Blue"}]}]}
        return base(target, verb, path, body)
    return _call


def test_the_paginated_create_meta_gives_an_option_field_its_choices():
    r = _approve(_draft(), _paginated_rest({TEAM: "Team is required."}, []))
    assert r.status_code == 422
    field = r.json()["detail"]["fields"][0]
    assert field["type"] == "option"
    assert [a["name"] for a in field["allowed"]] == ["Red", "Blue"]


def test_an_mcp_field_with_only_a_name_is_never_offered_as_an_input():
    mcp_result = {"data": {"error": "MISSING_REQUIRED_FIELDS", "message": "Missing required fields: Start date.",
                           "fields": [{"name": "Start date"}]}}
    r = _approve(_draft(_mcp()), _rest({}, []), mcp=lambda *a, **k: mcp_result, targets=[_mcp()])
    assert r.status_code == 422
    assert "Start date" in r.json()["detail"]["messages"][0]


def test_a_number_that_is_not_finite_is_refused():
    draft_id = _draft()
    meta = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
        "customfield_1": {"name": "Size", "schema": {"type": "number"}}}}]}]}
    rest = _rest({"customfield_1": "Size is required."}, [], meta=meta)
    assert _approve(draft_id, rest).status_code == 422
    for bad in ("nan", "inf"):
        assert _approve(draft_id, rest, body={"field_values": {"customfield_1": bad}}).status_code == 400


def _now_iso(offset_s=0):
    import datetime
    moment = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset_s)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def _flaky_rest(posted, issues, fail_with="HTTP 503: upstream timeout"):
    """The create call fails without an answer; the search shows what Jira really holds."""
    def _call(target, verb, path, body=None):
        if verb == "POST" and path == "issue":
            posted.append(body["fields"])
            raise RuntimeError(fail_with)
        if verb == "POST" and path.startswith("search"):
            return {"issues": issues()}
        if verb == "GET" and "createmeta" in path:
            return CREATE_META
        return {"key": "ARQ-9", "fields": {"summary": "Borrow nodes"}}
    return _call


def test_a_timeout_that_still_created_the_issue_is_adopted_not_repeated():
    posted = []
    rest = _flaky_rest(posted, lambda: [
        {"key": "ARQ-9", "fields": {"summary": "Borrow nodes", "created": _now_iso()}}])
    r = _approve(_draft(), rest)
    assert r.status_code == 200, r.text
    assert len(posted) == 1
    assert r.json()["issue_key"] == "ARQ-9"
    assert "not created again" in r.json()["warnings"][0]


def test_a_second_click_after_an_unknown_outcome_finds_the_issue_instead_of_creating_another():
    posted, held = [], []
    rest = _flaky_rest(posted, lambda: held)
    draft_id = _draft()
    assert _approve(draft_id, rest).status_code == 500
    held.append({"key": "ARQ-9", "fields": {"summary": "Borrow nodes", "created": _now_iso(5)}})
    r = _approve(draft_id, rest)
    assert r.status_code == 200, r.text
    assert len(posted) == 1


def test_with_nothing_found_the_retry_still_creates_the_issue():
    posted = []
    rest = _flaky_rest(posted, lambda: [])
    draft_id = _draft()
    assert _approve(draft_id, rest).status_code == 500
    assert _approve(draft_id, rest).status_code == 500
    assert len(posted) == 2


def test_an_older_or_differently_named_issue_is_not_adopted():
    posted = []
    rest = _flaky_rest(posted, lambda: [
        {"key": "ARQ-1", "fields": {"summary": "Borrow nodes", "created": _now_iso(-3600)}},
        {"key": "ARQ-2", "fields": {"summary": "Something else", "created": _now_iso()}}])
    assert _approve(_draft(), rest).status_code == 500


def test_an_mcp_reply_without_a_key_or_error_is_checked_against_jira():
    found = {"issues": [{"key": "ARQ-9", "fields": {"summary": "Borrow nodes", "created": _now_iso()}}]}

    def mcp(target, op, args):
        return found if op == "search_issues" else {"data": {"id": "1"}}
    r = _approve(_draft(_mcp()), _rest({}, []), mcp=mcp, targets=[_mcp()])
    assert r.status_code == 200, r.text
    assert r.json()["issue_key"] == "ARQ-9"


def test_a_multi_select_keeps_every_choice():
    meta = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
        "customfield_2": {"name": "Teams", "schema": {"type": "array"},
                          "allowedValues": [{"id": "1", "value": "Red"}, {"id": "2", "value": "Blue"}]}}}]}]}
    posted = []
    draft_id = _draft()
    rest = _rest({"customfield_2": "Teams is required."}, posted, meta=meta)
    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {"customfield_2": "Red, blue"}})
    assert r.status_code == 200, r.text
    assert posted[-1]["customfield_2"] == [{"id": "1"}, {"id": "2"}]


SCREEN = "Field '{}' cannot be set. It is not on the appropriate screen, or unknown."


def _screen_rest(restricted, posted, puts, put_fails=(), extra_errors=None, key_fields=None):
    """Direct REST where the create screen refuses ``restricted``; ``extra_errors`` are other
    rejections the create still raises once those fields are gone."""
    def _call(target, verb, path, body=None):
        if verb == "GET" and "createmeta" in path:
            return CREATE_META
        if verb == "POST" and path == "issue":
            posted.append(dict(body["fields"]))
            errors = {f: SCREEN.format(f) for f in restricted if f in body["fields"]}
            errors.update({k: v for k, v in (extra_errors or {}).items() if k not in body["fields"]})
            if errors:
                raise RuntimeError("HTTP 400: " + json.dumps({"errorMessages": [], "errors": errors}))
            return {"key": "ARQ-9"}
        if verb == "PUT":
            if path.endswith("/assignee"):
                fid, value = "assignee", body
            else:
                (fid,) = body["fields"]
                value = body["fields"]
            if fid in put_fails:
                raise RuntimeError("HTTP 400: " + json.dumps({"errors": {fid: "Field is read only."}}))
            puts.append((path, {fid: value} if fid == "assignee" else value))
            return {}
        return {"key": "ARQ-9", "fields": key_fields or {"summary": "Borrow nodes"}}
    return _call


def test_a_field_the_create_screen_refuses_is_set_after_the_issue_exists():
    posted, puts = [], []
    seen = {"summary": "Borrow nodes", "assignee": {"accountId": "acc-1"}}
    rest = _screen_rest({"assignee"}, posted, puts, key_fields=seen)
    r = _approve(_draft(assignee_account_id="acc-1"), rest)
    assert r.status_code == 200, r.text
    assert "assignee" in posted[0] and "assignee" not in posted[1]
    assert puts == [("issue/ARQ-9/assignee", {"assignee": {"accountId": "acc-1"}})]
    assert r.json()["issue_key"] == "ARQ-9"
    assert not [w for w in r.json()["warnings"] if "assignee" in w]


def test_every_refused_field_is_set_on_its_own():
    posted, puts = [], []
    rest = _screen_rest({"assignee", "priority"}, posted, puts)
    r = _approve(_draft(assignee_account_id="acc-1", priority="P1"), rest)
    assert r.status_code == 200, r.text
    assert sorted(list(f)[0] for _, f in puts) == ["assignee", "priority"]
    assert "priority" not in posted[-1] and "assignee" not in posted[-1]


def test_a_follow_up_that_fails_keeps_the_issue_and_says_what_to_finish():
    posted, puts = [], []
    rest = _screen_rest({"assignee"}, posted, puts, put_fails={"assignee"})
    r = _approve(_draft(assignee_account_id="acc-1"), rest)
    assert r.status_code == 200, r.text
    text = json.dumps(r.json())
    assert "ARQ-9 was created, but assignee could not be set. Field is read only. Set it in Jira." in text
    assert '"ok": "partial"' in text or '"ok":"partial"' in text


def test_a_screen_refused_field_is_never_offered_as_a_repair_input():
    posted, puts = [], []
    rest = _screen_rest({"assignee"}, posted, puts, extra_errors={TEAM: "Team is required."})
    r = _approve(_draft(assignee_account_id="acc-1"), rest)
    assert r.status_code == 422
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [TEAM]
    assert puts == []


def test_the_deferred_field_is_still_set_when_the_repaired_create_succeeds():
    posted, puts = [], []
    draft_id = _draft(assignee_account_id="acc-1")
    rest = _screen_rest({"assignee"}, posted, puts, extra_errors={TEAM: "Team is required."})
    assert _approve(draft_id, rest).status_code == 422
    r = _approve(draft_id, rest, body={"field_values": {TEAM: "blue"}})
    assert r.status_code == 200, r.text
    assert puts == [("issue/ARQ-9/assignee", {"assignee": {"accountId": "acc-1"}})]


def test_a_summary_that_cannot_be_set_is_not_deferred():
    posted, puts = [], []
    rest = _screen_rest({"summary"}, posted, puts)
    r = _approve(_draft(), rest)
    assert r.status_code == 422
    assert puts == [] and len(posted) == 1


def test_a_required_value_message_is_not_mistaken_for_a_screen_refusal():
    posted, puts = [], []
    r = _approve(_draft(assignee_account_id="acc-1"),
                 _rest({"assignee": "Assignee is required."}, posted, always=True))
    assert r.status_code == 422
    assert len(posted) == 1 and puts == []


def test_a_refused_field_goes_back_into_the_create_when_dropping_it_does_not_help():
    posted, puts = [], []
    rest = _screen_rest({"assignee"}, posted, puts, extra_errors={TEAM: "Team is required."})
    draft_id = _draft(assignee_account_id="acc-1")
    assert _approve(draft_id, rest).status_code == 422
    assert "assignee" in posted[0] and "assignee" not in posted[1]
    assert _drafts._pending_drafts[draft_id]["params"]["assignee_account_id"] == "acc-1"


def test_a_repair_card_also_carries_the_finish_in_jira_link():
    r = _approve(_draft(), _rest({START: "Start date is required."}, []))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["fields"] and detail["finish_url"].startswith(f"{SITE}/secure/CreateIssue!default.jspa")


def test_every_required_field_the_draft_lacks_is_listed_even_when_jira_names_one():
    r = _approve(_draft(), _rest({START: "Start date is required."}, []))
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [START, TEAM]


def test_a_required_field_the_draft_already_sends_is_not_listed():
    r = _approve(_draft(extra_fields={TEAM: {"id": "11"}}), _rest({START: "Start date is required."}, []))
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [START]


def test_a_required_field_the_card_cannot_type_neither_blocks_nor_lists_itself():
    meta = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
        START: {"name": "Start date", "required": False, "schema": {"type": "date"}},
        "customfield_10300": {"name": "Approver group", "required": True, "schema": {"type": "group"}}}}]}]}
    r = _approve(_draft(), _rest({START: "Start date is required."}, [], meta=meta))
    detail = r.json()["detail"]
    assert [f["id"] for f in detail["fields"]] == [START] and detail["blocked"] is False


def test_a_required_reporter_is_not_listed_because_jira_defaults_it_to_the_signed_in_user():
    meta = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
        START: {"name": "Start date", "required": True, "schema": {"type": "date"}},
        "reporter": {"name": "Reporter", "required": True, "schema": {"type": "user"}}}}]}]}
    r = _approve(_draft(), _rest({START: "Start date is required."}, [], meta=meta))
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [START]


def test_fields_deferred_by_an_earlier_attempt_do_not_hide_a_required_field_on_the_next():
    r = _approve(_draft(deferred_ids=[TEAM]), _rest({START: "Start date is required."}, []))
    assert [f["id"] for f in r.json()["detail"]["fields"]] == [START, TEAM]


def test_a_create_that_fails_outright_still_carries_the_finish_link():
    def rest(target, verb, path, body=None):
        if verb == "GET" and "createmeta" in path:
            return CREATE_META
        if verb == "POST" and path == "issue":
            raise RuntimeError('HTTP 403: {"errorMessages":["No permission"]}')
        return {}

    r = _approve(_draft(), rest)
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["message"] == 'Jira issue creation failed: HTTP 403: {"errorMessages":["No permission"]}'
    assert detail["finish_url"] == f"{SITE}/secure/CreateIssue!default.jspa"


def test_security_and_parent_are_never_deferred():
    for fid, extra in (("security", {"extra_fields": {"security": {"id": "10"}}}),
                       ("parent", {"parent_key": "ARQ-1"})):
        posted, puts = [], []
        r = _approve(_draft(**extra), _screen_rest({fid}, posted, puts))
        assert r.status_code == 422, fid
        assert len(posted) == 1 and puts == [], fid


def test_a_failed_follow_up_after_a_clean_retry_is_two_posts_and_a_warning():
    posted, puts = [], []

    def rest(target, verb, path, body=None):
        if verb == "PUT":
            raise RuntimeError("HTTP 500: boom")
        return _screen_rest({"assignee"}, posted, puts)(target, verb, path, body)

    r = _approve(_draft(assignee_account_id="acc-1"), rest)
    assert r.status_code == 200, r.text
    assert len(posted) == 2
    assert any("ARQ-9 was created, but assignee could not be set" in w for w in r.json()["warnings"])
    assert r.json()["not_set"] == ["Assignee"]


def test_a_retry_that_times_out_but_created_the_issue_still_sets_the_refused_field():
    posted, puts, held = [], [], []
    calls = {"post": 0}

    def rest(target, verb, path, body=None):
        if verb == "POST" and path == "issue":
            calls["post"] += 1
            posted.append(dict(body["fields"]))
            if calls["post"] == 1:
                raise RuntimeError("HTTP 400: " + json.dumps({"errors": {"assignee": SCREEN.format("assignee")}}))
            raise RuntimeError("timed out")
        if verb == "POST" and "search" in path:
            return {"issues": [{"key": "ARQ-9", "fields": {"summary": "Borrow nodes", "created": _now_iso(5)}}]}
        if verb == "PUT":
            puts.append((path, body))
            return {}
        return {"key": "ARQ-9", "fields": {"summary": "Borrow nodes"}}

    r = _approve(_draft(assignee_account_id="acc-1"), rest)
    assert r.status_code == 200, r.text
    assert puts == [("issue/ARQ-9/assignee", {"accountId": "acc-1"})]


def test_a_field_type_the_form_cannot_build_is_never_an_input():
    meta = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
        "customfield_10300": {"name": "Approver group", "required": True, "schema": {"type": "group"}}}}]}]}
    r = _approve(_draft(), _rest({"customfield_10300": "Approver group is required."}, [], meta=meta, always=True))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["fields"] == [] and detail["blocked"] is True
    assert detail["messages"] == [
        "Jira needs an Approver group that Gator can't set yet. Jira says: \"Approver group is required.\""]
    assert detail["finish_url"].startswith(SITE)


def test_a_screen_refusal_is_never_an_input_even_when_it_cannot_be_deferred():
    r = _approve(_draft(), _rest({"summary": SCREEN.format("summary"), "labels": SCREEN.format("labels")}, [], always=True))
    assert r.status_code == 422
    assert r.json()["detail"]["fields"] == []


def test_a_screen_refusal_is_a_blocked_card_that_names_the_field_in_words():
    r = _approve(_draft(), _rest({"customfield_10042": SCREEN.format("customfield_10042")}, [], always=True))
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["blocked"] is True and detail["fields"] == []
    assert detail["messages"] and "customfield_10042" not in detail["messages"][0]
    assert detail["messages"][0].startswith("Jira needs a custom field that Gator can't set yet.")


REVIEWER = "customfield_10105"
OWNERS = "customfield_10106"
PEOPLE_META = {"projects": [{"key": "ARQ", "issuetypes": [{"name": "Request", "fields": {
    REVIEWER: {"name": "Reviewer", "schema": {"type": "user"}},
    OWNERS: {"name": "Owners", "schema": {"type": "array", "items": "user"}},
}}]}]}


def test_a_person_field_is_offered_and_the_picked_account_id_is_sent():
    errors = {REVIEWER: "Reviewer is required.", OWNERS: "Owners is required."}
    posted = []
    draft_id = _draft()
    rest = _rest(errors, posted, meta=PEOPLE_META)
    r = _approve(draft_id, rest)
    assert r.status_code == 422
    by_id = {f["id"]: f for f in r.json()["detail"]["fields"]}
    assert by_id[REVIEWER]["type"] == "user" and by_id[REVIEWER]["user_key"] == "accountId"
    assert by_id[OWNERS]["items"] == "user"
    r = _approve(draft_id, rest, body={"field_values": {REVIEWER: "acc-1", OWNERS: "acc-2"}})
    assert r.status_code == 200, r.text
    assert posted[-1][REVIEWER] == {"accountId": "acc-1"}
    assert posted[-1][OWNERS] == [{"accountId": "acc-2"}]


def test_on_server_a_person_is_sent_by_username():
    from routes.drafts import _coerce_repair_value
    field = {"name": "Reviewer", "type": "user", "allowed": [], "user_key": "name"}
    assert _coerce_repair_value(field, "wbachani") == {"name": "wbachani"}


def test_cloud_finish_link_carries_labels_and_components_from_the_draft():
    url, _ = _finish_url(PROJECT, extra_fields={"labels": ["gpu", "silo-ai"], "components": [{"id": "43242"}]})
    assert url.endswith("&description=d&labels=gpu&labels=silo-ai&components=43242")


def test_a_non_numeric_component_id_is_left_off_the_link():
    url, _ = _finish_url(PROJECT, extra_fields={"components": [{"id": "x&y"}, {"name": "Silo"}]})
    assert "components" not in url


def test_an_overlong_description_is_left_off_but_labels_still_prefill():
    url, _ = _finish_url(PROJECT, description="x" * 2500, extra_fields={"labels": ["gpu"]})
    assert "description" not in url and url.endswith("&labels=gpu")


def test_server_keeps_the_plain_create_page_and_never_sends_description_or_labels(monkeypatch):
    import asyncio
    from routes import drafts
    monkeypatch.setattr(drafts, "_project_and_type_ids", lambda *_: ("10042", "10007"))
    server = JiraTarget(id="builtin:https://jira.corp", base_url="https://jira.corp", adapter="builtin-rest",
                        is_cloud=False)
    p = {"project": "ARQ", "issue_type": "Request", "summary": "Borrow nodes", "description": "d",
         "extra_fields": {"labels": ["gpu"]}}
    url = asyncio.run(drafts._prefilled_finish_url(p, server, server))
    assert url == "https://jira.corp/secure/CreateIssue!default.jspa?pid=10042&issuetype=10007&summary=Borrow%20nodes"


def test_finish_link_sends_the_description_as_readable_plain_text(monkeypatch):
    import asyncio
    from urllib.parse import parse_qs, urlsplit
    from routes import drafts
    monkeypatch.setattr(drafts, "_project_and_type_ids", lambda *_: ("21576", "10593"))
    cloud = JiraTarget(id="builtin:https://amd.atlassian.net", base_url="https://amd.atlassian.net",
                       adapter="builtin-rest", is_cloud=True)
    desc = ("# GPU Request\n**Purpose:** train\n- item one\n1. first\n"
            "see [docs](https://x.example/a) and `nodes`\n```\nfoo **bar**\n```")
    p = {"project": "ARQ", "issue_type": "Task", "summary": "GPU", "description": desc}
    url = asyncio.run(drafts._prefilled_finish_url(p, cloud, cloud))
    assert parse_qs(urlsplit(url).query)["description"] == [
        "GPU Request\nPurpose: train\n- item one\n1. first\nsee docs (https://x.example/a) and nodes\nfoo **bar**"]


def test_priority_id_comes_from_the_projects_create_screen(monkeypatch):
    from routes import drafts
    from skills.jira import field_shaping
    monkeypatch.setattr(field_shaping, "fetch_create_fields", lambda *_: {
        "priority": {"allowedValues": [{"id": "10001", "name": "P1 (Critical)"}, {"id": "10004", "name": "P4 (No Impact/Notify)"}]}})
    assert drafts._priority_id(None, "DCGPU", "Request", "p4 (no impact/notify)") == "10004"
    assert drafts._priority_id(None, "DCGPU", "Request", "High") == ""


def test_finish_link_prefills_priority_assignee_and_the_draft_extra_fields(monkeypatch):
    import asyncio
    from urllib.parse import parse_qsl, urlsplit
    from routes import drafts
    monkeypatch.setattr(drafts, "_project_and_type_ids", lambda *_: ("21576", "10593"))
    monkeypatch.setattr(drafts, "_priority_id", lambda *_: "2")
    cloud = JiraTarget(id="builtin:https://amd.atlassian.net", base_url="https://amd.atlassian.net",
                       adapter="builtin-rest", is_cloud=True)
    p = {"project": "ARQ", "issue_type": "Task", "summary": "GPU", "priority": "High",
         "assignee_account_id": "712020:abc", "parent_key": "ARQ-1",
         "extra_fields": {"duedate": "2026-12-31", "fixVersions": [{"id": "9001"}],
                          "customfield_10050": {"id": "10100"}, "customfield_10060": "text",
                          "components": [{"id": "7"}], "labels": ["gpu"]}}
    url = asyncio.run(drafts._prefilled_finish_url(p, cloud, cloud))
    assert parse_qsl(urlsplit(url).query) == [
        ("pid", "21576"), ("issuetype", "10593"), ("summary", "GPU"),
        ("priority", "2"), ("assignee", "712020:abc"), ("duedate", "2026-12-31"),
        ("fixVersions", "9001"), ("customfield_10050", "10100"), ("customfield_10060", "text"),
        ("components", "7"), ("labels", "gpu"),
    ]


def test_adf_preview_returns_the_same_adf_the_create_path_sends():
    import asyncio
    import pytest
    from fastapi import HTTPException
    from routes import drafts
    from skills.jira.adf import markdown_to_adf
    text = "# Plan\n**Bold** and [docs](https://x.example/a)\n- one"
    assert asyncio.run(drafts.jira_adf_preview({"text": text})) == {"adf": markdown_to_adf(text)}
    with pytest.raises(HTTPException) as refused:
        asyncio.run(drafts.jira_adf_preview({"text": 5}))
    assert refused.value.status_code == 400
