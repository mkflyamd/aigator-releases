"""The GitHub Backend, run against a stateful fake of GitHub's documented REST responses.

FakeGitHub is written from the API documentation, not recorded from real GitHub. It computes real git blob and tree
ids, so history_tree can be compared with git_tree_sha, and it simulates the signed-URL redirect for release assets.
"""

import hashlib
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest

from skills._sharing import bundle, messages, receiver
from skills._sharing.backend import Backend
from skills._sharing.errors import ShareError
from skills._sharing.github_backend import INVITATION_NOTICE, GitHubBackend, Response, repo_name
from skills._sharing.repo import git_tree_sha
from skills.github import credentials

FILES = {"SKILL.md": b"---\nname: Weekly\ndescription: Summarise\n---\nDo the thing\n", "refs/notes.md": b"notes\n"}
TOKEN = "aigator-fake-api-key"
SIGNED_HOST = "objects.example"


def _tree_sha(entries: dict[str, str]) -> str:
    root: dict = {}
    for path, sha in entries.items():
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = sha

    def encode(node) -> str:
        items = []
        for name, child in node.items():
            if isinstance(child, dict):
                items.append((name + "/", b"40000 " + name.encode() + b"\0" + bytes.fromhex(encode(child))))
            else:
                items.append((name, b"100644 " + name.encode() + b"\0" + bytes.fromhex(child)))
        body = b"".join(raw for _, raw in sorted(items, key=lambda i: i[0].encode()))
        return hashlib.sha1(b"tree %d\0" % len(body) + body, usedforsecurity=False).hexdigest()

    return encode(root)


class Repo:
    def __init__(self, owner, name, owner_id, owner_type, private):
        self.owner, self.name, self.owner_id, self.owner_type, self.private = owner, name, owner_id, owner_type, private
        self.objects = {}  # sha -> ("blob", bytes) | ("tree", None) | ("commit", dict)
        self.refs = {}
        self.tag_objects = {}  # annotated tag sha -> commit sha
        self.releases = []
        self.assets = {}  # asset id -> bytes
        self.collaborators = {}
        self.invitations = []
        self.n = 0

    def next_id(self):
        self.n += 1
        return self.n


class FakeGitHub:
    """Callable transport. `actor` is the account the token belongs to; every request is recorded."""

    API = ("https://api.github.com",)
    UPLOADS = ("https://uploads.github.com",)

    def __init__(self):
        self.users = {1: "me", 2: "eve", 3: "bob"}
        self.actor = 1
        self.orgs = {"acme": {"id": 900, "members": {"me"}}}
        self.repos = {}
        self.requests = []
        self.redirect_scheme = "https"
        self.fail_next = None

    # -- helpers ------------------------------------------------------------------------------

    @staticmethod
    def _resp(status, obj=None, headers=None):
        return Response(status, headers or {}, b"" if obj is None else json.dumps(obj).encode())

    def _not_found(self):
        return self._resp(404, {"message": "Not Found"})

    @property
    def login(self):
        return self.users[self.actor]

    def make_repo(self, owner, name, private=True):
        org = self.orgs.get(owner)
        repo = Repo(owner, name, org["id"] if org else next(i for i, u in self.users.items() if u == owner), "Organization" if org else "User", private)
        blob = self._store(repo, "blob", b"readme")
        tree = _tree_sha({"README.md": blob})
        repo.objects[tree] = ("tree", None)
        sha = self._commit(repo, tree, [], "Initial commit")
        repo.refs["heads/main"] = sha
        self.repos[(owner, name)] = repo
        return repo

    @staticmethod
    def _store(repo, kind, data):
        sha = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        repo.objects[sha] = (kind, data)
        return sha

    @staticmethod
    def _commit(repo, tree, parents, message):
        sha = hashlib.sha1(f"commit {tree} {parents} {message} {repo.next_id()}".encode(), usedforsecurity=False).hexdigest()
        repo.objects[sha] = ("commit", {"tree": tree, "parents": parents, "message": message})
        return sha

    def move_tag(self, owner, name, tag, files):
        """Re-point a tag at a commit whose tree holds other files."""
        repo = self.repos[(owner, name)]
        entries = {p: self._store(repo, "blob", d) for p, d in files.items()}
        tree = _tree_sha(entries)
        repo.objects[tree] = ("tree", None)
        repo.refs[f"tags/{tag}"] = self._commit(repo, tree, [repo.refs["heads/main"]], "moved")

    def _repo_json(self, repo):
        member = repo.owner_type == "User" or self.login in self.orgs[repo.owner]["members"]
        return {
            "name": repo.name,
            "html_url": f"https://github.com/{repo.owner}/{repo.name}",
            "private": repo.private,
            "default_branch": "main",
            "owner": {"id": repo.owner_id, "login": repo.owner, "type": repo.owner_type},
            "permissions": {"push": member},
        }

    # -- dispatch -----------------------------------------------------------------------------

    def __call__(self, method, url, headers, body, max_bytes):
        self.requests.append((method, url, dict(headers)))
        if self.fail_next:
            status, self.fail_next = self.fail_next, None
            return Response(status, {}, b'{"message": "nope"}')
        for prefix in self.UPLOADS:
            if url.startswith(prefix):
                return self._upload(method, url[len(prefix) :], body, headers)
        for prefix in self.API:
            if url.startswith(prefix):
                return self._api(method, url[len(prefix) :], body, headers)
        if urlparse(url).hostname == SIGNED_HOST:
            repo_key, asset_id = parse_qs(urlparse(url).query)["r"][0], int(parse_qs(urlparse(url).query)["a"][0])
            owner, name = repo_key.split("/")
            return Response(200, {}, self.repos[(owner, name)].assets[asset_id])
        raise AssertionError(f"request to an unexpected host: {url}")

    def _api(self, method, path, body, headers):
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._resp(401, {"message": "Bad credentials"})
        path, _, query = path.partition("?")
        doc = json.loads(body) if body and headers.get("Content-Type") == "application/json" else None
        params = parse_qs(query)
        if path == "/user":
            return self._resp(200, {"id": self.actor, "login": self.login})
        if method == "POST" and path == "/user/repos":
            return self._create(self.login, doc)
        if (match := re.fullmatch(r"/orgs/([^/]+)/repos", path)) and method == "POST":
            org = self.orgs.get(match[1])
            if not org or self.login not in org["members"]:
                return self._resp(403, {"message": "You do not have permission to create repositories"})
            return self._create(match[1], doc)
        if match := re.fullmatch(r"/orgs/([^/]+)/members/([^/]+)", path):
            org = self.orgs.get(match[1])
            return Response(204, {}, b"") if org and match[2] in org["members"] else self._not_found()
        match = re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", path)
        if not match:
            return self._not_found()
        repo = self.repos.get((match[1], match[2]))
        if repo is None or (repo.private and repo.owner_type == "User" and repo.owner_id != self.actor and self.login not in repo.collaborators):
            return self._not_found()
        return self._repo_route(repo, method, match[3] or "", doc, params, headers)

    def _create(self, owner, doc):
        if (owner, doc["name"]) in self.repos:
            return self._resp(422, {"message": "name already exists on this account"})
        repo = self.make_repo(owner, doc["name"], private=doc["private"])
        return self._resp(201, self._repo_json(repo))

    def _repo_route(self, repo, method, path, doc, params, headers):
        if path == "" and method == "GET":
            return self._resp(200, self._repo_json(repo))
        if match := re.fullmatch(r"/git/ref/(heads|tags)/(.+)", path):
            sha = repo.refs.get(f"{match[1]}/{match[2]}")
            if sha is None:
                return self._not_found()
            kind = "tag" if sha in repo.tag_objects else "commit"
            return self._resp(200, {"object": {"sha": sha, "type": kind}})
        if match := re.fullmatch(r"/git/tags/(.+)", path):
            return self._resp(200, {"object": {"type": "commit", "sha": repo.tag_objects[match[1]]}})
        if match := re.fullmatch(r"/git/commits/(.+)", path):
            found = repo.objects.get(match[1])
            return self._resp(200, {"tree": {"sha": found[1]["tree"]}}) if found and found[0] == "commit" else self._not_found()
        if path == "/git/blobs" and method == "POST":
            import base64

            return self._resp(201, {"sha": self._store(repo, "blob", base64.b64decode(doc["content"]))})
        if path == "/git/trees" and method == "POST":
            assert all(e["mode"] == "100644" and e["type"] == "blob" for e in doc["tree"]) and "base_tree" not in doc
            sha = _tree_sha({e["path"]: e["sha"] for e in doc["tree"]})
            repo.objects[sha] = ("tree", None)
            return self._resp(201, {"sha": sha})
        if path == "/git/commits" and method == "POST":
            assert "@users.noreply." in doc["author"]["email"] and "date" in doc["author"]
            return self._resp(201, {"sha": self._commit(repo, doc["tree"], doc["parents"], doc["message"])})
        if path == "/git/refs" and method == "POST":
            ref = doc["ref"].removeprefix("refs/")
            if ref in repo.refs:
                return self._resp(422, {"message": "Reference already exists"})
            repo.refs[ref] = doc["sha"]
            return self._resp(201, {"ref": doc["ref"]})
        if match := re.fullmatch(r"/git/refs/(heads/.+)", path):
            if method == "PATCH":
                current = repo.refs[match[1]]
                assert doc["force"] is False
                if current not in repo.objects[doc["sha"]][1]["parents"]:
                    return self._resp(422, {"message": "Update is not a fast forward"})
                repo.refs[match[1]] = doc["sha"]
                return self._resp(200, {})
        if match := re.fullmatch(r"/git/refs/(tags/.+)", path):
            if method == "DELETE":
                repo.refs.pop(match[1], None)
                return Response(204, {}, b"")
        return self._release_route(repo, method, path, doc, params, headers)

    def _release_json(self, repo, release):
        return {
            **{k: release[k] for k in ("id", "tag_name", "draft", "body")},
            "author": {"id": release["author"], "login": self.users[release["author"]]},
            "assets": [
                {"id": a["id"], "name": a["name"], "size": a["size"], "state": "uploaded", "uploader": {"id": a["uploader"]}}
                for a in release["assets"]
            ],
        }

    def _release_route(self, repo, method, path, doc, params, headers):
        if path == "/releases" and method == "GET":
            per_page, page = int(params.get("per_page", ["30"])[0]), int(params.get("page", ["1"])[0])
            ordered = sorted(repo.releases, key=lambda r: -r["id"])
            return self._resp(200, [self._release_json(repo, r) for r in ordered[(page - 1) * per_page : page * per_page]])
        if path == "/releases" and method == "POST":
            assert doc["draft"] is True and f"tags/{doc['tag_name']}" in repo.refs
            release = {"id": repo.next_id(), "tag_name": doc["tag_name"], "draft": True, "body": doc["body"], "author": self.actor, "assets": []}
            repo.releases.append(release)
            return self._resp(201, self._release_json(repo, release))
        if match := re.fullmatch(r"/releases/tags/(.+)", path):
            release = next((r for r in repo.releases if r["tag_name"] == match[1]), None)
            return self._resp(200, self._release_json(repo, release)) if release else self._not_found()
        if (match := re.fullmatch(r"/releases/(\d+)", path)) and method == "PATCH":
            release = next(r for r in repo.releases if r["id"] == int(match[1]))
            release.update(draft=doc["draft"])
            return self._resp(200, self._release_json(repo, release))
        if match := re.fullmatch(r"/releases/assets/(\d+)", path):
            assert headers["Accept"] == "application/octet-stream"
            query = f"r={repo.owner}/{repo.name}&a={match[1]}"
            return Response(302, {"location": f"{self.redirect_scheme}://{SIGNED_HOST}/signed?{query}"}, b"")
        if path.startswith("/collaborators") or path.startswith("/invitations"):
            return self._people_route(repo, method, path, doc)
        return self._not_found()

    def _people_route(self, repo, method, path, doc):
        if path == "/collaborators" and method == "GET":
            people = [{"id": repo.owner_id, "login": repo.owner}] + [{"id": i, "login": u} for u, i in repo.collaborators.items()]
            return self._resp(200, people)
        if path.startswith("/invitations"):
            return self._resp(200, repo.invitations)
        if method == "PUT":
            who = path.rsplit("/", 1)[1]
            if who not in self.users.values():
                return self._not_found()
            assert doc == {"permission": "pull"}
            repo.invitations.append({"login": who})
            return self._resp(201, {"id": 1})
        return self._not_found()

    def _upload(self, method, path, body, headers):
        match = re.fullmatch(r"/repos/([^/]+)/([^/]+)/releases/(\d+)/assets\?name=(.+)", path)
        repo = self.repos[(match[1], match[2])]
        release = next(r for r in repo.releases if r["id"] == int(match[3]))
        assert headers["Authorization"] == f"Bearer {TOKEN}" and release["draft"]
        asset_id = repo.next_id()
        repo.assets[asset_id] = body
        release["assets"].append({"id": asset_id, "name": match[4], "size": len(body), "uploader": self.actor})
        return self._resp(201, {"id": asset_id})


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(credentials, "get_token", lambda: TOKEN)
    monkeypatch.setattr(credentials, "get_base_url", lambda: "")
    monkeypatch.setattr(credentials, "is_enterprise", lambda: False)
    return fake


@pytest.fixture
def backend(gh):
    return GitHubBackend(gh)


def _source(files=None):
    files = files or FILES
    zip_bytes = bundle.build_zip(files)
    tree = git_tree_sha(files)

    def make(number):
        history = {"commit": "a" * 40, "tree": tree, "base": 0}
        manifest = bundle.build_manifest(
            "weekly", number, files, zip_bytes, author="Me", created_at="2026-12-01T00:00:00+00:00", history=history
        )
        return {"snapshot_zip": zip_bytes, "manifest": manifest, "history_bundles": None, "history_tree": tree}

    return make


def _fresh(backend):
    return backend.create_location("weekly")


def test_backend_provides_the_whole_interface(backend):
    assert isinstance(backend, Backend)
    assert backend.kind == "github"


def test_identity_is_the_numeric_account_id_and_the_login(backend):
    assert backend.identity() == {"id": "1", "name": "me"}


def test_a_missing_token_asks_the_user_to_sign_in(backend, monkeypatch):
    monkeypatch.setattr(credentials, "get_token", lambda: "")
    with pytest.raises(ShareError) as err:
        backend.identity()
    assert err.value.code == "forbidden" and "Sign in to GitHub" in err.value.message


def test_a_new_location_is_a_private_repo_named_for_the_skill(backend, gh):
    location = _fresh(backend)
    assert location["owner"] == "me" and location["repo"] == "ai-gator-skill-weekly"
    assert gh.repos[("me", "ai-gator-skill-weekly")].private is True
    assert backend.latest(location) is None


def test_create_location_reuses_an_existing_repo(backend, gh):
    first = _fresh(backend)
    posts = [r for r in gh.requests if r[0] == "POST"]
    assert _fresh(backend) == first
    assert [r for r in gh.requests if r[0] == "POST"] == posts


def test_a_public_audience_makes_a_public_repo(backend, gh):
    backend.create_location("weekly", {"scope": "public"})
    assert gh.repos[("me", "ai-gator-skill-weekly")].private is False


def test_an_organization_audience_creates_the_repo_in_the_organization(backend, gh):
    location = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    assert location["owner"] == "acme" and gh.repos[("acme", "ai-gator-skill-weekly")].private is True


def test_an_organization_you_cannot_create_in_says_so(backend, gh):
    gh.orgs["acme"]["members"].clear()
    with pytest.raises(ShareError) as err:
        backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    assert err.value.code == "forbidden" and "acme" in err.value.message


def test_an_organization_audience_without_a_name_is_invalid(backend):
    with pytest.raises(ShareError) as err:
        backend.create_location("weekly", {"scope": "organization"})
    assert err.value.code == "invalid"


def test_repo_names_are_safe_for_any_skill_id():
    assert repo_name("Weekly Report/../x") == "ai-gator-skill-Weekly-Report-..-x"
    assert len(repo_name("x" * 300)) == 100


def test_publish_then_latest_and_fetch_round_trip(backend, gh):
    location = _fresh(backend)
    out = backend.publish(location, 1, _source(), None)
    assert out["version"] == 1 and out["manifest"]["version"] == 1
    pointer = backend.latest(location)
    assert pointer["latest"] == 1 and [v["version"] for v in pointer["versions"]] == [1]
    assert pointer["versions"][0]["files_digest"] == out["manifest"]["files_digest"]
    assert pointer["etag"] == out["etag"]
    fetched = backend.fetch(location, 1)
    assert fetched["snapshot_zip"] == bundle.build_zip(FILES)
    assert fetched["manifest"]["files_digest"] == out["manifest"]["files_digest"]
    assert fetched["history_bundles"] is None


def test_history_tree_is_what_github_stored_and_equals_the_local_tree(backend):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    assert backend.fetch(location, 1)["history_tree"] == git_tree_sha(FILES)


def test_an_annotated_tag_is_followed_to_its_commit(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    repo = gh.repos[("me", "ai-gator-skill-weekly")]
    commit = repo.refs["tags/v1"]
    repo.tag_objects["t" * 40] = commit
    repo.refs["tags/v1"] = "t" * 40
    assert backend.fetch(location, 1)["history_tree"] == git_tree_sha(FILES)


def test_a_missing_tag_means_history_does_not_match(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    del gh.repos[("me", "ai-gator-skill-weekly")].refs["tags/v1"]
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 1)
    assert err.value.code == "history_mismatch"


def test_second_publish_extends_the_pointer_and_the_branch(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    backend.publish(location, 2, _source(), backend.latest(location))
    pointer = backend.latest(location)
    assert pointer["latest"] == 2 and [v["version"] for v in pointer["versions"]] == [1, 2]
    repo = gh.repos[("me", "ai-gator-skill-weekly")]
    assert repo.refs["heads/main"] == repo.refs["tags/v2"] and repo.objects[repo.refs["tags/v2"]][1]["parents"] == [repo.refs["tags/v1"]]


def test_a_taken_tag_is_skipped_never_overwritten(backend, gh):
    location = _fresh(backend)
    repo = gh.repos[("me", "ai-gator-skill-weekly")]
    repo.refs["tags/v1"] = repo.refs["heads/main"]
    squatted = repo.refs["tags/v1"]
    out = backend.publish(location, 1, _source(), None)
    assert out["version"] == 2 and out["manifest"]["version"] == 2
    assert repo.refs["tags/v1"] == squatted


def test_a_taken_tag_with_a_fixed_artifact_is_a_conflict(backend, gh):
    location = _fresh(backend)
    repo = gh.repos[("me", "ai-gator-skill-weekly")]
    repo.refs["tags/v1"] = repo.refs["heads/main"]
    with pytest.raises(ShareError) as err:
        backend.publish(location, 1, _source()(1), None)
    assert err.value.code == "conflict"


def test_a_stale_pointer_is_rejected(backend):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    stale = backend.latest(location)
    backend.publish(location, 2, _source(), stale)
    with pytest.raises(ShareError) as err:
        backend.publish(location, 3, _source(), stale)
    assert err.value.code == "conflict"


def test_publishing_with_no_pointer_when_releases_exist_is_a_conflict(backend):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    with pytest.raises(ShareError) as err:
        backend.publish(location, 2, _source(), None)
    assert err.value.code == "conflict"


def test_a_tree_that_does_not_match_the_declared_history_publishes_nothing(backend, gh):
    location = _fresh(backend)
    built = _source()(1)
    built["history_tree"] = "f" * 40
    with pytest.raises(ShareError) as err:
        backend.publish(location, 1, built, None)
    assert err.value.code == "history_mismatch"
    assert gh.repos[("me", "ai-gator-skill-weekly")].releases == []


def test_a_draft_release_is_not_a_version(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.repos[("me", "ai-gator-skill-weekly")].releases[0]["draft"] = True
    assert backend.latest(location) is None
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 1)
    assert err.value.code == "not_found"


def test_fetching_a_missing_version_is_not_found(backend):
    location = _fresh(backend)
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 7)
    assert err.value.code == "not_found"


def test_an_incomplete_release_is_not_found(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.repos[("me", "ai-gator-skill-weekly")].releases[0]["assets"].pop()
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 1)
    assert err.value.code == "not_found"


def test_release_assets_are_fetched_with_the_token_but_the_signed_url_never_sees_it(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.requests.clear()
    backend.fetch(location, 1)
    signed = [r for r in gh.requests if SIGNED_HOST in r[1]]
    assert len(signed) == 2
    assert all("Authorization" not in headers for _, _, headers in signed)
    assert all(headers.get("Authorization") == f"Bearer {TOKEN}" for _, url, headers in gh.requests if SIGNED_HOST not in url)


def test_a_redirect_that_is_not_https_is_refused(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.redirect_scheme = "http"
    gh.requests.clear()
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 1)
    assert err.value.code == "invalid"
    assert not [r for r in gh.requests if SIGNED_HOST in r[1]]


def test_an_oversize_asset_is_refused_before_download(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    repo = gh.repos[("me", "ai-gator-skill-weekly")]
    repo.releases[0]["assets"][0]["size"] = 10**9
    gh.requests.clear()
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 1)
    assert err.value.code == "too_large"
    assert not [r for r in gh.requests if SIGNED_HOST in r[1]]


def test_the_token_is_only_ever_sent_to_the_api_and_upload_hosts(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    backend.fetch(location, 1)
    for _, url, headers in gh.requests:
        assert ("Authorization" in headers) == (urlparse(url).hostname in ("api.github.com", "uploads.github.com"))


def test_owner_is_the_numeric_id_of_the_repo_owner(backend):
    location = _fresh(backend)
    assert backend.owner(location) == {"id": "1", "name": "me", "tenant": "github.com"}


def test_the_owner_of_an_organization_repo_is_the_organization(backend):
    location = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    assert backend.owner(location) == {"id": "900", "name": "acme", "tenant": "github.com"}


def test_a_version_the_owner_published_reports_the_owner(backend):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    assert backend.version_creator(location, 1) == "1"


def test_a_version_published_by_someone_else_reports_them_not_the_owner(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.repos[("me", "ai-gator-skill-weekly")].collaborators["eve"] = 2
    gh.actor = 2
    backend.publish(location, 2, _source(), backend.latest(location))
    assert backend.owner(location)["id"] == "1" and backend.version_creator(location, 2) == "2"


def test_an_asset_replaced_by_someone_else_has_no_trusted_creator(backend, gh):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    gh.repos[("me", "ai-gator-skill-weekly")].releases[0]["assets"][0]["uploader"] = 2
    assert backend.version_creator(location, 1) == ""


def test_a_missing_version_has_no_creator(backend):
    assert backend.version_creator(_fresh(backend), 3) == ""


def test_an_organization_member_version_counts_as_the_organizations(backend, gh):
    location = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    backend.publish(location, 1, _source(), None)
    assert backend.version_creator(location, 1) == "900"


def test_a_non_member_version_in_an_organization_repo_is_not_trusted(backend, gh):
    location = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    gh.actor = 2
    backend.publish(location, 1, _source(), None)
    assert backend.version_creator(location, 1) == ""


def test_can_publish_for_your_own_repo_and_an_organization_you_belong_to(backend, gh):
    mine = _fresh(backend)
    acme = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    assert backend.can_publish(mine) and backend.can_publish(acme)
    gh.actor = 2
    assert not backend.can_publish(acme)


def test_audience_of_a_new_private_repo_is_private_and_needs_no_ack(backend):
    audience = backend.audience(_fresh(backend))
    assert audience["kind"] == "private" and backend.requires_ack(audience) is False


def test_audience_kinds(backend, gh):
    public = backend.create_location("pub", {"scope": "public"})
    assert backend.audience(public)["kind"] == "public"
    acme = backend.create_location("weekly", {"scope": "organization", "org": "acme"})
    assert backend.audience(acme)["kind"] == "organization"
    mine = _fresh(backend)
    gh.repos[("me", "ai-gator-skill-weekly")].collaborators["bob"] = 3
    shared = backend.audience(mine)
    assert shared["kind"] == "people" and shared["approx_count"] == 1 and backend.requires_ack(shared) is True


def test_grant_without_the_invitation_acknowledgement_is_refused_and_invites_nobody(backend, gh):
    location = _fresh(backend)
    with pytest.raises(ShareError) as err:
        backend.grant(location, ["bob"])
    assert err.value.code == "invitation_unacknowledged" and err.value.message == INVITATION_NOTICE
    assert not [r for r in gh.requests if r[0] == "PUT"]


def test_grant_invites_usernames_read_only_and_returns_the_rest_unresolved(backend, gh):
    location = _fresh(backend)
    left = backend.grant(location, ["bob", "nobody-here", "bob@example.com"], invitation_ack=True)
    assert left == ["nobody-here", "bob@example.com"]
    assert gh.repos[("me", "ai-gator-skill-weekly")].invitations == [{"login": "bob"}]


def test_grant_with_nobody_needs_no_acknowledgement(backend):
    assert backend.grant(_fresh(backend), []) == []


@pytest.mark.parametrize(
    ("status", "code"), [(401, "forbidden"), (403, "forbidden"), (404, "not_found"), (409, "conflict"), (429, "throttled"), (503, "unavailable")]
)
def test_http_errors_become_share_errors(backend, gh, status, code):
    gh.fail_next = status
    with pytest.raises(ShareError) as err:
        backend.identity()
    assert err.value.code == code


def test_a_rate_limited_403_is_throttled_and_an_sso_403_says_so(backend):
    def limited(method, url, headers, body, max_bytes):
        return Response(403, {"x-ratelimit-remaining": "0"}, b"{}")

    def sso(method, url, headers, body, max_bytes):
        return Response(403, {"x-github-sso": "required; url=https://example"}, b"{}")

    with pytest.raises(ShareError) as err:
        GitHubBackend(limited).identity()
    assert err.value.code == "throttled"
    with pytest.raises(ShareError) as err:
        GitHubBackend(sso).identity()
    assert err.value.code == "forbidden" and "SSO" in err.value.message


def test_share_link_locates_the_same_repo(backend):
    location = _fresh(backend)
    ref = messages.parse_share_link(backend.share_link(location))
    assert ref == {"kind": "github", "owner": "me", "repo": "ai-gator-skill-weekly"}
    assert backend.locate(ref)["repo"] == location["repo"]


def test_locate_with_verify_refuses_a_repo_that_is_gone(backend):
    with pytest.raises(ShareError) as err:
        backend.locate({"owner": "me", "repo": "ai-gator-skill-gone"}, verify=True)
    assert err.value.code == "not_found"


def test_locate_refuses_a_ref_that_is_not_a_repo_name(backend):
    with pytest.raises(ShareError):
        backend.locate({"owner": "me/../x", "repo": "ai-gator-skill-a"})


def test_enterprise_uses_the_configured_host_for_every_request(backend, gh, monkeypatch):
    monkeypatch.setattr(credentials, "get_base_url", lambda: "https://ghe.example.com")
    monkeypatch.setattr(credentials, "is_enterprise", lambda: True)
    gh.API, gh.UPLOADS = ("https://ghe.example.com/api/v3",), ("https://ghe.example.com/api/uploads",)
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    assert all(url.startswith("https://ghe.example.com/api/") or SIGNED_HOST in url for _, url, _ in gh.requests)
    assert backend.owner(location)["tenant"] == "ghe.example.com"


def test_locating_without_verify_makes_no_request_and_a_link_carries_no_host(backend, gh):
    link = messages.make_share_link({"owner": "me", "repo": "ai-gator-skill-a"}, "github")
    assert "github.com" not in link
    gh.requests.clear()
    backend.locate(messages.parse_share_link(link))
    assert not gh.requests


@pytest.fixture
def published(backend, skills_dir):
    location = _fresh(backend)
    backend.publish(location, 1, _source(), None)
    return messages.parse_share_link(backend.share_link(location))


def test_a_skill_can_be_reviewed_and_installed_from_github_without_git(backend, published, monkeypatch):
    from marketplace import state as skill_state
    from skills._sharing import repo as skill_repo

    monkeypatch.setattr(skill_repo, "git_status", lambda refresh=False: {"available": False})
    card = receiver.review(backend, published)
    assert card["skill_id"] == "weekly" and card["version"] == 1
    out = receiver.install(backend, published, version=1, digest=card["digest"])
    assert out.get("ok")
    entry = skill_state.get_entry("weekly")
    assert entry["share_source"] == {"kind": "github", "owner": "me", "repo": "ai-gator-skill-weekly"}
    assert entry["shared_owner"] == {"kind": "github", "id": "1", "tenant": "github.com"}


def test_a_moved_tag_is_caught_by_the_receiver(backend, published, gh):
    gh.move_tag("me", "ai-gator-skill-weekly", "v1", {"SKILL.md": b"other"})
    with pytest.raises(ShareError) as err:
        receiver.review(backend, published)
    assert err.value.code == "history_mismatch" and err.value.message == "History does not match the published skill."


def test_a_version_published_by_an_editor_is_not_opened(backend, published, gh):
    gh.repos[("me", "ai-gator-skill-weekly")].collaborators["eve"] = 2
    gh.actor = 2
    backend.publish(backend.locate(published), 2, _source(), backend.latest(backend.locate(published)))
    with pytest.raises(ShareError) as err:
        receiver.review(backend, published)
    assert err.value.code == "tampered"


def test_the_publisher_shares_a_skill_through_github(backend, gh, make_mine):
    from marketplace import state as skill_state
    from skills._sharing import publisher

    skill_id = make_mine()
    out = publisher.publish(backend, skill_id, author="Me")
    assert out["version"] == 1 and out["link"].startswith("ai-gator-skill://github/")
    assert out["saved_path"] == ["me", "ai-gator-skill-weekly-report"]
    assert "GitHub" in out["message"]
    entry = skill_state.get_entry(skill_id)
    assert entry["share_source"]["kind"] == "github" and entry["share_source"]["repo"] == "ai-gator-skill-weekly-report"
    again = publisher.publish(backend, skill_id, author="Me")
    assert again["reused"] is True


def test_publishing_to_one_provider_keeps_the_other_providers_pointer(provider, backend, make_mine):
    from marketplace import state as skill_state
    from skills._sharing import publisher

    skill_id = make_mine()
    # Publish to OneDrive, then GitHub: the GitHub publish must not erase where the OneDrive copy lives, or the next
    # OneDrive publish re-links a fresh folder and clobbers the original (the lost update this guards).
    onedrive = publisher.publish(provider, skill_id, author="Me")
    publisher.publish(backend, skill_id, author="Me")

    active = skill_state.get_entry(skill_id)["share_source"]
    assert active["kind"] == "github"
    assert active["sources"]["github"]["repo"] == "ai-gator-skill-weekly-report"
    assert active["sources"]["onedrive"]["folder_id"] == onedrive["folder"]["folder_id"]

    folders_before = len(provider.folders)
    again = publisher.publish(provider, skill_id, author="Me")
    assert again["folder"]["folder_id"] == onedrive["folder"]["folder_id"]  # same OneDrive folder, not re-linked
    assert len(provider.folders) == folders_before
    assert skill_state.get_entry(skill_id)["share_source"]["sources"]["github"]["repo"] == "ai-gator-skill-weekly-report"


def test_the_save_view_and_a_later_publish_agree_after_a_github_publish(provider, backend, make_mine):
    from skills._sharing import destinations, publisher

    skill_id = make_mine()
    onedrive = publisher.publish(provider, skill_id, author="Me")
    publisher.publish(backend, skill_id, author="Me")

    # The Save view (locations.current) shows the real OneDrive folder, and publish reuses exactly that folder —
    # so the view never says "default" while the skill silently goes to the remembered folder A.
    shown = destinations.locations(provider, skill_id)["current"]
    assert shown["folder_id"] == onedrive["folder"]["folder_id"]
    again = publisher.publish(provider, skill_id, author="Me")
    assert again["folder"]["folder_id"] == shown["folder_id"]


def test_publishing_to_onedrive_after_github_keeps_the_github_pointer(provider, backend, make_mine):
    from marketplace import state as skill_state
    from skills._sharing import publisher

    skill_id = make_mine()
    github = publisher.publish(backend, skill_id, author="Me")
    publisher.publish(provider, skill_id, author="Me")

    again = publisher.publish(backend, skill_id, author="Me")
    assert again["reused"] is True
    assert again["link"] == github["link"]  # the same GitHub repo, not a fresh one
    sources = skill_state.get_entry(skill_id)["share_source"]["sources"]
    assert sources["github"]["repo"] == "ai-gator-skill-weekly-report"
    assert sources["onedrive"]["folder_id"]


def test_naming_people_on_github_needs_the_invitation_acknowledged_before_anything_is_written(backend, gh, make_mine):
    from skills._sharing import publisher

    with pytest.raises(ShareError) as err:
        publisher.publish(backend, make_mine(), author="Me", people=["bob"])
    assert err.value.code == "invitation_unacknowledged" and err.value.message == INVITATION_NOTICE
    assert not gh.repos
    out = publisher.publish(backend, make_mine(), author="Me", people=["bob", "bob@example.com"], invitation_ack=True)
    assert out["ungranted"] == ["bob@example.com"]


def test_a_public_github_share_is_refused_by_the_default_policy_before_a_repo_is_made(backend, gh, make_mine):
    from skills._sharing import publisher

    with pytest.raises(ShareError) as err:
        publisher.publish(backend, make_mine(), author="Me", scope="public")
    assert err.value.code == "policy_blocked"
    assert not gh.repos


def test_a_public_github_share_works_when_policy_allows_it(backend, gh, make_mine, set_sharing_policy):
    from skills._sharing import publisher

    set_sharing_policy(max_audience="public")
    out = publisher.publish(backend, make_mine(), author="Me", scope="public", audience_ack=True)
    assert out["audience"]["kind"] == "public" and not gh.repos[("me", "ai-gator-skill-weekly-report")].private


def test_a_public_repo_needs_the_audience_acknowledged(backend, gh, make_mine, set_sharing_policy):
    from skills._sharing import publisher

    set_sharing_policy(max_audience="public")
    with pytest.raises(ShareError) as err:
        publisher.publish(backend, make_mine(), author="Me", scope="public")
    assert err.value.code == "audience_unacknowledged"


def test_a_repo_that_is_gone_is_made_again_and_reported_as_relinked(backend, gh, make_mine):
    from skills._sharing import publisher

    skill_id = make_mine()
    publisher.publish(backend, skill_id, author="Me")
    gh.repos.clear()
    out = publisher.publish(backend, skill_id, author="Me")
    assert out["version"] == 1 and out["relinked"] is True


def test_an_install_from_a_provider_the_policy_blocks_is_refused(backend, published, set_sharing_policy):
    set_sharing_policy(allowed_providers=["onedrive"])
    with pytest.raises(ShareError) as err:
        receiver.review(backend, published)
    assert err.value.code == "policy_blocked"


def test_an_install_from_an_owner_the_policy_does_not_list_is_refused(backend, published, set_sharing_policy):
    set_sharing_policy(allowed_owners=["999"])
    with pytest.raises(ShareError) as err:
        receiver.review(backend, published)
    assert err.value.code == "policy_blocked"
    set_sharing_policy(allowed_owners=["1"])
    assert receiver.review(backend, published)["skill_id"] == "weekly"
