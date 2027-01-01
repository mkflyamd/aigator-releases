"""What a saved action records about the destination's owner and the file's state."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest

from skills._m365.onedrive_provider import OneDriveProvider


class _NotFound(Exception):
    response = type("R", (), {"status_code": 404})()


def _provider(answers):
    class Client:
        def get(self, path, params=None):
            answer = answers[path]
            if isinstance(answer, Exception):
                raise answer
            return answer

    return OneDriveProvider(get_item=None, download=None, copy=None, move=None, client=Client)


def _answers(drive, site=None):
    return {
        "/me/drive": {"id": "mine"},
        "/drives/d": drive,
        "/drives/d/items/f": {"parentReference": {"siteId": "host,a,b"}},
        "/sites/host,a,b": site or RuntimeError("no site"),
    }


PERSONAL = {"displayName": "Priya Shah", "webUrl": "https://contoso-my.sharepoint.com/personal/priya_contoso_com"}
TEAM = {"displayName": "Finance", "webUrl": "https://contoso.sharepoint.com/sites/finance"}


@pytest.mark.parametrize("answers, expected", [
    (_answers({"id": "mine", "driveType": "business"}), "your OneDrive"),
    (_answers({"id": "d", "driveType": "business", "owner": {"user": {"displayName": "Priya Shah"}}}),
     "Priya Shah's OneDrive"),
    (_answers({"id": "d", "driveType": "documentLibrary", "owner": {"group": {"displayName": "Finance"}}}),
     "the Finance team's files"),
    # Graph leaves `owner` empty on most drives that are not the user's own.
    (_answers({"id": "d", "driveType": "business", "owner": {}}, PERSONAL), "Priya Shah's OneDrive"),
    (_answers(RuntimeError("403"), PERSONAL), "Priya Shah's OneDrive"),
    # A library's "user" owner is often a system account, so the site names it.
    (_answers({"id": "d", "driveType": "documentLibrary", "owner": {"user": {"displayName": "System Account"}}}, TEAM),
     "the Finance site"),
    (_answers({"id": "d", "driveType": "business", "owner": {}}), ""),
])
def test_the_owner_of_the_destination_comes_from_graph_or_is_left_empty(answers, expected):
    assert _provider(answers).owner_label("d", "f") == expected


def test_the_file_version_follows_its_content_name_and_place():
    item = {"cTag": "c1", "name": "a.txt", "parentReference": {"id": "p"}, "size": 3}
    assert _provider({"/drives/d/items/i": item}).version({"drive_id": "d", "item_id": "i"}) == {
        "content": "c1", "name": "a.txt", "parent": "p"}


def test_a_deleted_file_and_an_unreadable_one_are_told_apart():
    ref = {"drive_id": "d", "item_id": "i"}
    assert _provider({"/drives/d/items/i": _NotFound()}).version(ref) == {"missing": True}
    assert _provider({"/drives/d/items/i": RuntimeError("timeout")}).version(ref) is None
