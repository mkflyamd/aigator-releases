import json

import pytest

from skills._sharing import policy
from skills._sharing.errors import ShareError


def test_no_file_means_the_defaults():
    p = policy.load_policy()
    assert p.allowed_providers == ("github", "onedrive")
    assert p.max_audience == "organization" and p.allowed_owners is None
    policy.check_publish("github", "organization")


def test_public_is_off_by_default():
    with pytest.raises(ShareError) as err:
        policy.check_publish("github", "public")
    assert err.value.code == "policy_blocked"


def test_a_file_sets_the_policy_and_changes_are_picked_up(set_sharing_policy):
    set_sharing_policy(allowed_providers=["onedrive"], max_audience="people", allowed_owners=["u1"])
    p = policy.load_policy()
    assert p.allowed_providers == ("onedrive",) and p.max_audience == "people" and p.allowed_owners == ("u1",)
    with pytest.raises(ShareError):
        policy.check_publish("github", "private")
    with pytest.raises(ShareError):
        policy.check_publish("onedrive", "organization")
    policy.check_publish("onedrive", "people")
    policy.check_install("onedrive", "u1")
    with pytest.raises(ShareError):
        policy.check_install("onedrive", "u2")
    set_sharing_policy(max_audience="public")
    policy.check_publish("github", "public")


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        json.dumps({"surprise": 1}),
        json.dumps({"allowed_providers": ["gdrive"]}),
        json.dumps({"allowed_providers": "github"}),
        json.dumps({"max_audience": "everyone"}),
        json.dumps({"allowed_owners": [""]}),
        pytest.param("[" * 100000, id="deeply-nested"),
    ],
)
def test_a_bad_file_fails_closed(tmp_path, text):
    (tmp_path / "sharing-policy.json").write_text(text, encoding="utf-8")
    policy._reset_cache()
    assert policy.load_policy() == policy.FAIL_CLOSED_POLICY
    with pytest.raises(ShareError):
        policy.check_publish("github", "private")
    with pytest.raises(ShareError):
        policy.check_install("github", "1")


def test_a_policy_that_cannot_be_read_fails_closed(tmp_path):
    (tmp_path / "sharing-policy.json").mkdir()
    policy._reset_cache()
    assert policy.load_policy() == policy.FAIL_CLOSED_POLICY
