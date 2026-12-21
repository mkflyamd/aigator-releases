import pytest

from skills._sharing import policy
from skills._sharing.errors import ShareError
from skills._sharing.selection import choose_provider

BOTH = {"github": True, "onedrive": True}


def _choose(scope, **kw):
    kw.setdefault("signed_in", BOTH)
    kw.setdefault("policy", policy.SharingPolicy(max_audience="public"))
    return choose_provider(scope, **kw)


def test_public_goes_to_github():
    assert _choose("public")["kind"] == "github"


def test_public_without_github_is_refused():
    with pytest.raises(ShareError) as err:
        _choose("public", signed_in={"onedrive": True})
    assert err.value.code == "forbidden"


def test_an_organization_goes_to_github_when_named_and_signed_in_else_onedrive():
    assert _choose("organization", org="acme")["kind"] == "github"
    assert _choose("organization")["kind"] == "onedrive"
    assert _choose("organization", org="acme", signed_in={"onedrive": True})["kind"] == "onedrive"


def test_an_organization_with_only_github_and_no_org_name_is_refused():
    with pytest.raises(ShareError):
        _choose("organization", signed_in={"github": True})


def test_people_by_email_go_to_onedrive_and_usernames_to_github():
    assert _choose("people", people=["a@x.com"])["kind"] == "onedrive"
    assert _choose("people", people=["octocat", "bob"])["kind"] == "github"
    assert _choose("people", people=["octocat", "a@x.com"])["kind"] == "onedrive"


def test_emails_on_github_when_onedrive_is_not_available_carry_a_notice():
    got = _choose("people", people=["a@x.com"], signed_in={"github": True})
    assert got["kind"] == "github" and "invitation" in got["notice"]
    assert _choose("people", people=["octocat"])["notice"] is None


def test_private_prefers_github_then_onedrive():
    assert _choose("private")["kind"] == "github"
    assert _choose("private", signed_in={"onedrive": True})["kind"] == "onedrive"


def test_the_users_own_choice_wins_among_the_allowed():
    assert _choose("private", prefer="onedrive")["kind"] == "onedrive"
    assert _choose("private", prefer="gdrive")["kind"] == "github"


def test_policy_removes_providers_and_audiences():
    only_onedrive = policy.SharingPolicy(allowed_providers=("onedrive",))
    assert _choose("private", policy=only_onedrive)["kind"] == "onedrive"
    with pytest.raises(ShareError) as err:
        _choose("private", policy=only_onedrive, signed_in={"github": True})
    assert err.value.code == "policy_blocked"
    with pytest.raises(ShareError) as err:
        _choose("public", policy=policy.SharingPolicy())
    assert err.value.code == "policy_blocked"


def test_not_signed_in_anywhere_says_to_sign_in():
    with pytest.raises(ShareError) as err:
        _choose("private", signed_in={})
    assert err.value.code == "forbidden"
