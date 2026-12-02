"""Tests for the Airtable entry in the ``authed_get`` service registry.

Covers:
* Airtable is registered as a plain hostname key (``api.airtable.com``) with
  ``requires_user=True``, no ``retry_on_401`` (PATs do not expire),
  ``missing_credentials_error`` (``airtable_token_required``), and no
  ``allowed_post_endpoints`` (read-only).
* ``allowed_endpoints`` accepts read-only GET paths across identity, base
  schema/metadata/views/shares/extensions, records & comments (scoped to
  ``app``-prefixed base IDs), webhooks inspection, workspaces/groups, and
  Enterprise account governance, audit logs, DLP change events, and eDiscovery.
* ``allowed_endpoints`` rejects write/action paths (e.g. PAT revocation,
  user admin actions, workspace/group moves, webhook mutations, collaborator
  mutations) and prevents non-``app`` paths from matching record routes.
* ``_make_authed_request`` injects the Bearer PAT, returns
  ``airtable_token_required`` when not connected, and never issues an HTTP
  request for disallowed paths.

All HTTP calls are mocked -- no real network traffic.
"""

import asyncio
import json

import pytest

from chat.gemini_api.authed_get import (
    _SERVICE_REGISTRY,
    _find_service,
    _make_authed_request,
)
from tests.authed_get_support import mock_httpx_client


_AIRTABLE_KEY = "api.airtable.com"

USER_WITH_AIRTABLE = {
    "id": 1,
    "email": "admin@example.com",
    "airtable_token": "patTestToken1234567890.abcdef",
}

USER_WITHOUT_AIRTABLE = {
    "id": 2,
    "email": "no-airtable@example.com",
}


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Tests: registry shape & allow-list
# ---------------------------------------------------------------------------

class TestAirtableRegistryEntry:
    """Verify the static shape and allow-list of the Airtable registry entry."""

    def test_airtable_entry_present(self):
        assert _AIRTABLE_KEY in _SERVICE_REGISTRY
        entry = _SERVICE_REGISTRY[_AIRTABLE_KEY]
        assert entry["name"] == "Airtable"
        assert "path_prefix" not in entry

    def test_airtable_entry_per_user_pat_shape(self):
        entry = _SERVICE_REGISTRY[_AIRTABLE_KEY]
        assert entry["requires_user"] is True
        assert not entry.get("retry_on_401")
        err = entry.get("missing_credentials_error") or {}
        assert err.get("error") == "airtable_token_required"
        assert "Settings" in err.get("message", "")

    def test_airtable_entry_is_read_only(self):
        entry = _SERVICE_REGISTRY[_AIRTABLE_KEY]
        assert "allowed_post_endpoints" not in entry

    def test_allowed_endpoints_cover_full_read_surface(self):
        compiled = _SERVICE_REGISTRY[_AIRTABLE_KEY]["_allowed_endpoints"]

        def matches(path: str) -> bool:
            return any(pat.match(path) for pat in compiled)

        expected_allowed = [
            # Identity
            "/v0/meta/whoami",
            # Bases, schema, views, shares & extensions
            "/v0/meta/bases",
            "/v0/meta/bases/app1234567890ABCD",
            "/v0/meta/bases/app1234567890ABCD/tables",
            "/v0/meta/bases/app1234567890ABCD/views",
            "/v0/meta/bases/app1234567890ABCD/views/viw1234567890ABCD",
            "/v0/meta/bases/app1234567890ABCD/shares",
            "/v0/meta/bases/app1234567890ABCD/blockInstallations",
            # Records & comments (both table IDs and URL-encoded table names)
            "/v0/app1234567890ABCD/tbl1234567890ABCD",
            "/v0/app1234567890ABCD/My%20Table",
            "/v0/app1234567890ABCD/tbl1234567890ABCD/rec1234567890ABCD",
            "/v0/app1234567890ABCD/My%20Table/rec1234567890ABCD/comments",
            # Webhooks (read-only)
            "/v0/bases/app1234567890ABCD/webhooks",
            "/v0/bases/app1234567890ABCD/webhooks/ach1234567890ABCD/payloads",
            # Workspaces & groups
            "/v0/meta/workspaces/wsp1234567890ABCD",
            "/v0/meta/groups/ugp1234567890ABCD",
            # Enterprise account, users, audit logs, DLP, eDiscovery & governance
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/users",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/users/usr1234567890ABCD",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/auditLogEvents",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/auditLogs",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/auditLogs/aud1234567890ABCD",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/changeEvents",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/exports",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/exports/exp1234567890ABCD",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/packages",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/personalAccessTokens",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/oauthIntegrations",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/descendants",
            "/v0/meta/enterpriseAccounts/ent1234567890ABCD/workspaceAiAllowlist",
        ]
        for path in expected_allowed:
            assert matches(path), f"expected path to be allowed: {path}"

    def test_allowed_endpoints_reject_mutating_and_unknown_paths(self):
        compiled = _SERVICE_REGISTRY[_AIRTABLE_KEY]["_allowed_endpoints"]

        def matches(path: str) -> bool:
            return any(pat.match(path) for pat in compiled)

        denied = [
            # Non-'app' base prefix must not match the record wildcards
            "/v0/meta/workspaces",
            "/v0/meta/groups",
            "/v0/meta/unknown",
            "/v0/meta/enterpriseAccounts",
            "/v0/bases/app1234567890ABCD",
            "/v0/other/tbl1234567890ABCD",
            "/v0/other/tbl1234567890ABCD/rec1234567890ABCD",
            # Enterprise write/action paths
            "/v0/meta/enterpriseAccounts/ent123/users/grantAdminAccess",
            "/v0/meta/enterpriseAccounts/ent123/users/remove",
            "/v0/meta/enterpriseAccounts/ent123/users/logout",
            "/v0/meta/enterpriseAccounts/ent123/claim/users",
            "/v0/meta/enterpriseAccounts/ent123/moveWorkspaces",
            "/v0/meta/enterpriseAccounts/ent123/moveGroups",
            "/v0/meta/enterpriseAccounts/ent123/personalAccessTokens/revoke",
            # Collaborator, share, schema & comment mutation paths
            "/v0/meta/bases/app123/collaborators/usr123",
            "/v0/meta/bases/app123/shares/shr123",
            "/v0/meta/bases/app123/tables/tbl123/fields",
            "/v0/meta/workspaces/wsp123/collaborators/usr123",
            "/v0/meta/workspaces/wsp123/invites/inv123",
            "/v0/app123/tbl123/rec123/comments/com123",
            # Webhook action paths
            "/v0/bases/app123/webhooks/ach123",
            "/v0/bases/app123/webhooks/ach123/refresh",
            "/v0/bases/app123/webhooks/ach123/enableNotifications",
            # Wrong API version / extra segments
            "/v1/meta/bases",
            "/v0/meta/bases/app123/tables/tbl123",
        ]
        for path in denied:
            assert not matches(path), f"path should not be allowed: {path}"


# ---------------------------------------------------------------------------
# Tests: end-to-end _make_authed_request gating & credential injection
# ---------------------------------------------------------------------------

class TestAirtableAuthedRequest:
    """Exercise _make_authed_request end-to-end with mocked httpx."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.airtable.com/v0/meta/whoami",
            "https://api.airtable.com/v0/meta/enterpriseAccounts/ent123?include%5B%5D=aggregated",
            "https://api.airtable.com/v0/meta/enterpriseAccounts/ent123/auditLogEvents?pageSize=50",
            "https://api.airtable.com/v0/meta/workspaces/wsp123",
            "https://api.airtable.com/v0/bases/app123/webhooks",
            "https://api.airtable.com/v0/app123/tbl456?maxRecords=10",
        ],
    )
    def test_allowed_request_injects_bearer_pat(self, url):
        captured: list = []
        with mock_httpx_client(captured, body={"ok": True}):
            raw = _run(_make_authed_request(url, user=USER_WITH_AIRTABLE))

        assert json.loads(raw) == {"ok": True}
        assert len(captured) == 1
        sent_url, headers = captured[0]
        assert sent_url == url
        assert headers["Authorization"] == f"Bearer {USER_WITH_AIRTABLE['airtable_token']}"

    def test_missing_token_returns_actionable_error_without_http(self):
        captured: list = []
        with mock_httpx_client(captured):
            raw = _run(
                _make_authed_request(
                    "https://api.airtable.com/v0/meta/whoami",
                    user=USER_WITHOUT_AIRTABLE,
                )
            )

        data = json.loads(raw)
        assert data["error"]["error"] == "airtable_token_required"
        assert captured == []

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.airtable.com/v0/meta/enterpriseAccounts/ent123/personalAccessTokens/revoke",
            "https://api.airtable.com/v0/meta/enterpriseAccounts/ent123/users/grantAdminAccess",
            "https://api.airtable.com/v0/bases/app123/webhooks/ach123/refresh",
            "https://api.airtable.com/v0/meta/workspaces",
        ],
    )
    def test_disallowed_path_rejected_without_http(self, url):
        captured: list = []
        with mock_httpx_client(captured):
            raw = _run(_make_authed_request(url, user=USER_WITH_AIRTABLE))

        data = json.loads(raw)
        assert "error" in data
        assert captured == []

    def test_service_lookup_matches_airtable_host(self):
        svc = _find_service("api.airtable.com", "/v0/meta/enterpriseAccounts/ent123")
        assert svc is not None
        assert svc["name"] == "Airtable"
