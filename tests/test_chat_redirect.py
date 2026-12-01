"""The legacy /chat* redirect (quest.py) only ever targets this origin.

``/chat//host`` used to answer ``Location: //host``, which a browser treats
as a protocol-relative URL to another site. The responses come from the
shared ``quest_app_probe`` subprocess fixture (tests/route_table_support.py).
"""

from __future__ import annotations

import pytest

from tests.route_table_support import CHAT_REDIRECT_PATHS


@pytest.fixture(scope="module")
def redirects(quest_app_probe: dict) -> dict:
    return quest_app_probe["chat_redirects"]


def test_legacy_paths_still_redirect(redirects):
    assert redirects["/chat"] == [301, "/"]
    assert redirects["/chat/"] == [301, "/"]
    assert redirects["/chat/chats/abc"] == [301, "/chats/abc"]


@pytest.mark.parametrize("path", [p for p in CHAT_REDIRECT_PATHS if "evil" in p])
def test_redirect_never_leaves_the_origin(redirects, path):
    status, location = redirects[path]
    assert status == 301
    # A single leading slash followed by a non-slash, non-backslash
    # character is a same-origin path; "//host" and "/\\host" are not.
    assert location.startswith("/")
    assert not location.startswith(("//", "/\\", "/%5C", "/%5c", "/%2F", "/%2f"))
