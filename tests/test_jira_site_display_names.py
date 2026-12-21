"""Direct Jira sites must be told apart by name: with two configured sites both called
"Jira", the site picker and the draft card could not show which site a ticket targets."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from unittest.mock import patch

from skills.jira import mutations

PRIMARY = "https://amd-hub.atlassian.net"
EXTRA = "https://amd.atlassian.net"


def _targets():
    with patch("skills.jira.api.jira_browse_url", return_value=PRIMARY), \
         patch("skills.jira.api.jira_is_cloud", return_value=True), \
         patch.object(mutations, "configured_extra_urls", return_value=[EXTRA]), \
         patch.object(mutations, "_registered_targets", return_value=[]):
        return mutations.available_targets()


def test_builtin_sites_are_named_after_their_host():
    names = {t.base_url: t.display_name for t in _targets() if t.adapter == "builtin-rest"}
    assert names[PRIMARY] == "Jira (amd-hub.atlassian.net)"
    assert names[EXTRA] == "Jira (amd.atlassian.net)"


def test_two_builtin_sites_never_share_a_display_name():
    names = [t.display_name for t in _targets() if t.adapter == "builtin-rest"]
    assert len(names) == 2 and len(set(names)) == 2
