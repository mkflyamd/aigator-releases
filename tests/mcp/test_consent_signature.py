"""The host-consent signature the shell produces and this backend verifies (spec section 7).

Message = domain 0x00 connection_id 0x00 host_approval_digest, key = the consent key, HMAC-SHA256. The known-answer
vector is shared with tests/host_consent.test.js so the two languages cannot drift apart.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import consent


KEY = "test-consent-key"
CID = "conn-123"
DIGEST = "abc123def456"  # pragma: allowlist secret
KAT = "sha256:0d4dfda902507027e6a8bdbfe6d6bfbf59b138870159889ae64f32f072b3e8ef"  # noqa: E501  # pragma: allowlist secret
NO_SEPARATOR = "sha256:982d7d3f87bf1c14d9218dc39cbb0c5962fe71d15c9664a172b2b18ca2e95772"  # noqa: E501  # pragma: allowlist secret


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(consent, "_KEY", KEY)
    return consent


def test_signature_matches_the_shared_vector(keyed):
    assert keyed._signature(CID, DIGEST) == KAT


def test_signature_is_not_the_separator_less_form(keyed):
    assert keyed._signature(CID, DIGEST) != NO_SEPARATOR


def test_a_connection_id_and_digest_cannot_be_resplit_across_the_separator(keyed):
    # Without the NUL separator these two would sign the same bytes.
    assert keyed._signature("ab", "c") != keyed._signature("a", "bc")


def test_verify_accepts_a_matching_signature(keyed):
    assert keyed.verify(CID, DIGEST, KAT) is True


def test_verify_rejects_a_tampered_digest(keyed):
    assert keyed.verify(CID, "abc123def457", KAT) is False  # pragma: allowlist secret


def test_verify_rejects_a_signature_made_with_another_key(monkeypatch):
    monkeypatch.setattr(consent, "_KEY", "some-other-key")
    other = consent._signature(CID, DIGEST)
    assert other != KAT
    assert consent.verify(CID, DIGEST, KAT) is False


def test_verify_rejects_a_forged_signature_and_empty_parts(keyed):
    assert keyed.verify(CID, DIGEST, "sha256:deadbeef") is False
    assert keyed.verify(CID, DIGEST, "") is False
    assert keyed.verify("", DIGEST, KAT) is False
    assert keyed.verify(CID, "", KAT) is False


def test_nothing_verifies_without_a_key(monkeypatch):
    monkeypatch.setattr(consent, "_KEY", None)
    assert consent.have_key() is False
    assert consent.verify(CID, DIGEST, KAT) is False
