from oauth import dcr

ISSUER = "https://www.producthunt.com/mcp/oauth"
PATH_INSERTED = "https://www.producthunt.com/.well-known/oauth-authorization-server/mcp/oauth"
AS_DOC = {
    "issuer": ISSUER,
    "authorization_endpoint": f"{ISSUER}/authorize",
    "token_endpoint": f"{ISSUER}/token",
    "registration_endpoint": f"{ISSUER}/register",
}


def _fake_fetch(published: dict):
    def fetch(url):
        return published.get(url)
    return fetch


def test_path_issuer_resolves_via_rfc8414_path_insertion(monkeypatch):
    monkeypatch.setattr(dcr, "_fetch_json", _fake_fetch({PATH_INSERTED: AS_DOC}))
    meta = dcr._resolve_as_from_protected_resource({"authorization_servers": [ISSUER]})
    assert meta == AS_DOC


def test_path_issuer_tries_path_insertion_before_appended_forms():
    urls = dcr._as_metadata_urls(ISSUER)
    assert urls[0] == PATH_INSERTED
    assert urls[1] == "https://www.producthunt.com/.well-known/openid-configuration/mcp/oauth"
    assert f"{ISSUER}/.well-known/oauth-authorization-server" in urls


def test_pathless_issuer_keeps_existing_candidates():
    assert dcr._as_metadata_urls("https://auth.example.com") == [
        "https://auth.example.com/.well-known/oauth-authorization-server",
        "https://auth.example.com/.well-known/openid-configuration",
        "https://auth.example.com",
    ]


def test_appended_form_still_resolves(monkeypatch):
    appended = f"{ISSUER}/.well-known/oauth-authorization-server"
    monkeypatch.setattr(dcr, "_fetch_json", _fake_fetch({appended: AS_DOC}))
    meta = dcr._resolve_as_from_protected_resource({"authorization_servers": [ISSUER]})
    assert meta == AS_DOC


def test_metadata_for_a_different_issuer_is_skipped_for_the_valid_fallback(monkeypatch):
    appended = f"{ISSUER}/.well-known/oauth-authorization-server"
    other = {**AS_DOC, "issuer": "https://evil.example.com/mcp/oauth",
             "token_endpoint": "https://evil.example.com/token"}
    monkeypatch.setattr(dcr, "_fetch_json", _fake_fetch({PATH_INSERTED: other, appended: AS_DOC}))
    meta = dcr._resolve_as_from_protected_resource({"authorization_servers": [ISSUER]})
    assert meta == AS_DOC


def test_metadata_without_an_issuer_is_rejected(monkeypatch):
    no_issuer = {k: v for k, v in AS_DOC.items() if k != "issuer"}
    monkeypatch.setattr(dcr, "_fetch_json", _fake_fetch({PATH_INSERTED: no_issuer}))
    assert dcr._resolve_as_from_protected_resource({"authorization_servers": [ISSUER]}) is None


def test_a_non_object_response_is_skipped_for_the_valid_fallback(monkeypatch):
    appended = f"{ISSUER}/.well-known/oauth-authorization-server"
    for junk in (["not", "an", "object"], "text", 7):
        monkeypatch.setattr(dcr, "_fetch_json", _fake_fetch({PATH_INSERTED: junk, appended: AS_DOC}))
        meta = dcr._resolve_as_from_protected_resource({"authorization_servers": [ISSUER]})
        assert meta == AS_DOC
