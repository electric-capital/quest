"""Tests for the update_drive_sharing action_request handler.

Covers ``UpdateDriveSharingHandler.validate_params``,
``validate_against_upstream``, ``render_preview``, ``summary_snippet``, and
``execute`` (including scope checks, Drive v3 permissions/files calls,
partial-failure recovery, and scope-vs-ACL 403 mapping).
"""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest


def _run(coro):
    return asyncio.run(coro)


def _handler():
    from chat.action_request_types.update_drive_sharing import UpdateDriveSharingHandler
    return UpdateDriveSharingHandler()


def _user_with_scopes(scopes):
    return {
        "id": 1,
        "google_services_oauth": {
            "access_token": "tok",
            "scopes": list(scopes),
        },
    }


def _user_with_full_drive():
    return _user_with_scopes(["https://www.googleapis.com/auth/drive"])


class _FakeResponse:
    def __init__(self, status_code=200, body=None, text="", content=None):
        self.status_code = status_code
        self._body = body
        self.text = text
        if content is not None:
            self.content = content
        elif status_code == 204:
            self.content = b""
        else:
            self.content = b"{}"

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


# ---------------------------------------------------------------------------
# Metadata & scope config
# ---------------------------------------------------------------------------


def test_handler_metadata():
    from db.models import ActionRequestType

    handler = _handler()
    assert handler.type_name == ActionRequestType.UPDATE_DRIVE_SHARING
    assert handler.display_name == "Update Drive Sharing"
    assert handler.approve_label == "Update Sharing"
    assert handler.resolved_label == "Updated"


def test_full_drive_scope_in_google_service_scopes():
    from auth.config import GOOGLE_SERVICE_SCOPES

    assert "https://www.googleapis.com/auth/drive" in GOOGLE_SERVICE_SCOPES
    assert "https://www.googleapis.com/auth/drive.readonly" in GOOGLE_SERVICE_SCOPES
    assert "https://www.googleapis.com/auth/drive.file" in GOOGLE_SERVICE_SCOPES


# ---------------------------------------------------------------------------
# validate_params
# ---------------------------------------------------------------------------


def test_validate_params_rejects_unknown_top_level():
    handler = _handler()
    with pytest.raises(ValueError, match="Unknown parameter for update_drive_sharing"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "email": "a@example.com", "role": "reader"}],
            "current_sharing": {"file_name": "Spoofed"},
        })


def test_validate_params_rejects_unknown_nested_fields():
    handler = _handler()
    with pytest.raises(ValueError, match="add\\[0\\]\\.emailAddress"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "emailAddress": "a@example.com", "role": "reader"}],
        })
    with pytest.raises(ValueError, match="update\\[0\\]\\.id"):
        handler.validate_params({
            "file_id": "FILE1",
            "update": [{"id": "p1", "role": "writer"}],
        })


@pytest.mark.parametrize("bad_id", [
    None,
    "",
    "   ",
    42,
    "https://docs.google.com/document/d/abc123/edit",
    "abc/def",
    "abc def",
])
def test_validate_params_rejects_invalid_file_id(bad_id):
    handler = _handler()
    with pytest.raises(ValueError, match="file_id"):
        handler.validate_params({
            "file_id": bad_id,
            "copy_requires_writer_permission": True,
        })


def test_validate_params_rejects_no_changes():
    handler = _handler()
    with pytest.raises(ValueError, match="No sharing changes specified"):
        handler.validate_params({"file_id": "FILE1"})


def test_validate_params_accepts_all_add_types_and_normalizes():
    handler = _handler()
    out = handler.validate_params({
        "file_id": "  FILE1  ",
        "add": [
            {"type": "user", "email": " Alice@Example.com ", "role": "writer"},
            {"type": "group", "email": "team@example.com", "role": "commenter"},
            {"type": "domain", "domain": " Example.COM ", "role": "reader", "allow_file_discovery": True},
            {"type": "anyone", "role": "reader"},
        ],
        "send_notification_email": True,
        "email_message": "  Please take a look  ",
        "copy_requires_writer_permission": True,
        "writers_can_share": False,
    })
    assert out["file_id"] == "FILE1"
    assert out["add"][0] == {"type": "user", "email": "Alice@Example.com", "role": "writer"}
    assert out["add"][1] == {"type": "group", "email": "team@example.com", "role": "commenter"}
    assert out["add"][2] == {
        "type": "domain",
        "domain": "example.com",
        "role": "reader",
        "allow_file_discovery": True,
    }
    assert out["add"][3] == {"type": "anyone", "role": "reader", "allow_file_discovery": False}
    assert out["email_message"] == "Please take a look"
    assert out["copy_requires_writer_permission"] is True
    assert out["writers_can_share"] is False


def test_validate_params_rejects_owner_role():
    handler = _handler()
    with pytest.raises(ValueError, match="ownership"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "email": "a@example.com", "role": "owner"}],
        })
    with pytest.raises(ValueError, match="ownership"):
        handler.validate_params({
            "file_id": "FILE1",
            "update": [{"permission_id": "p1", "role": "owner"}],
        })


def test_validate_params_enforces_type_specific_fields():
    handler = _handler()
    with pytest.raises(ValueError, match="email is required"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "role": "reader"}],
        })
    with pytest.raises(ValueError, match="not a valid email"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "email": "not-an-email", "role": "reader"}],
        })
    with pytest.raises(ValueError, match="allow_file_discovery"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "email": "a@example.com", "role": "reader", "allow_file_discovery": True}],
        })
    with pytest.raises(ValueError, match="domain is required"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "domain", "role": "reader"}],
        })
    with pytest.raises(ValueError, match="not a valid domain"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "domain", "domain": "https://example.com", "role": "reader"}],
        })
    with pytest.raises(ValueError, match="email is not allowed"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "anyone", "email": "a@example.com", "role": "reader"}],
        })


def test_validate_params_rejects_duplicates_and_overlap():
    handler = _handler()
    with pytest.raises(ValueError, match="Duplicate principal"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [
                {"type": "user", "email": "Alice@example.com", "role": "reader"},
                {"type": "user", "email": "alice@example.com", "role": "writer"},
            ],
        })
    with pytest.raises(ValueError, match="Duplicate principal"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [
                {"type": "anyone", "role": "reader"},
                {"type": "anyone", "role": "commenter"},
            ],
        })
    with pytest.raises(ValueError, match="Duplicate permission_id in update"):
        handler.validate_params({
            "file_id": "FILE1",
            "update": [
                {"permission_id": "p1", "role": "reader"},
                {"permission_id": "p1", "role": "writer"},
            ],
        })
    with pytest.raises(ValueError, match="both update and remove"):
        handler.validate_params({
            "file_id": "FILE1",
            "update": [{"permission_id": "p1", "role": "reader"}],
            "remove": ["p1"],
        })


def test_validate_params_enforces_operation_cap():
    handler = _handler()
    with pytest.raises(ValueError, match="Too many permission changes"):
        handler.validate_params({
            "file_id": "FILE1",
            "remove": [f"p{i}" for i in range(26)],
        })


def test_validate_params_notification_rules():
    handler = _handler()
    with pytest.raises(ValueError, match="only valid when 'add' includes"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "anyone", "role": "reader"}],
            "send_notification_email": False,
        })
    with pytest.raises(ValueError, match="email_message cannot be set"):
        handler.validate_params({
            "file_id": "FILE1",
            "add": [{"type": "user", "email": "a@example.com", "role": "reader"}],
            "send_notification_email": False,
            "email_message": "Hi",
        })
    with pytest.raises(ValueError, match="must be a boolean"):
        handler.validate_params({
            "file_id": "FILE1",
            "copy_requires_writer_permission": "true",
        })


# ---------------------------------------------------------------------------
# validate_against_upstream
# ---------------------------------------------------------------------------


def _mock_upstream(monkeypatch, file_resp, perm_resps):
    perm_iter = iter(perm_resps)

    async def _fake_request(client, user, method, url, **kwargs):
        assert method == "GET"
        if "/permissions" in url:
            return next(perm_iter)
        return file_resp

    monkeypatch.setattr(
        "chat.action_request_types.update_drive_sharing.make_authenticated_request",
        _fake_request,
    )


def test_upstream_skips_without_token():
    handler = _handler()
    params = {"file_id": "FILE1", "remove": ["p1"]}
    assert _run(handler.validate_against_upstream(params, {})) == params


def test_upstream_rejects_404(monkeypatch):
    handler = _handler()
    _mock_upstream(monkeypatch, _FakeResponse(404, {"error": {"message": "Not found"}}), [])
    with pytest.raises(ValueError, match="Drive file not found: FILE1"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "remove": ["p1"]},
            _user_with_full_drive(),
        ))


def test_upstream_rejects_non_shareable_file(monkeypatch):
    handler = _handler()
    _mock_upstream(
        monkeypatch,
        _FakeResponse(200, {
            "id": "FILE1",
            "name": "Locked Doc",
            "capabilities": {"canShare": False},
        }),
        [_FakeResponse(200, {"permissions": []})],
    )
    with pytest.raises(ValueError, match="do not have permission to change sharing"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "add": [{"type": "user", "email": "a@example.com", "role": "reader"}]},
            _user_with_full_drive(),
        ))


def test_upstream_rejects_existing_principal_on_add_and_guides_to_update(monkeypatch):
    handler = _handler()
    file_meta = {"id": "FILE1", "name": "Q3 Budget", "capabilities": {"canShare": True}}
    perms = [{
        "id": "perm-alice",
        "type": "user",
        "role": "reader",
        "emailAddress": "alice@example.com",
        "displayName": "Alice",
    }]

    # Different role -> guides to update with permission_id
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="Use 'update' with permission_id='perm-alice'"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "add": [{"type": "user", "email": "ALICE@example.com", "role": "writer"}]},
            _user_with_full_drive(),
        ))

    # Same role -> already has role
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="already has role 'reader'"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "add": [{"type": "user", "email": "alice@example.com", "role": "reader"}]},
            _user_with_full_drive(),
        ))


def test_upstream_rejects_missing_and_owner_and_noop_permissions(monkeypatch):
    handler = _handler()
    file_meta = {"id": "FILE1", "name": "Roadmap", "capabilities": {"canShare": True}}
    perms = [
        {"id": "p-owner", "type": "user", "role": "owner", "emailAddress": "boss@example.com"},
        {"id": "p-bob", "type": "user", "role": "writer", "emailAddress": "bob@example.com"},
    ]

    # Missing permission_id
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="not found on 'Roadmap'"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "remove": ["p-missing"]},
            _user_with_full_drive(),
        ))

    # Owner remove
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="Cannot remove owner permission"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "remove": ["p-owner"]},
            _user_with_full_drive(),
        ))

    # Owner update
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="Cannot modify owner permission"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "update": [{"permission_id": "p-owner", "role": "writer"}]},
            _user_with_full_drive(),
        ))

    # No-op update
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": perms})])
    with pytest.raises(ValueError, match="already has role 'writer'"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "update": [{"permission_id": "p-bob", "role": "writer"}]},
            _user_with_full_drive(),
        ))


def test_upstream_rejects_settings_only_noop(monkeypatch):
    handler = _handler()
    file_meta = {
        "id": "FILE1",
        "name": "Deck",
        "copyRequiresWriterPermission": True,
        "writersCanShare": False,
        "capabilities": {"canShare": True},
    }
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [_FakeResponse(200, {"permissions": []})])
    with pytest.raises(ValueError, match="No changes to apply"):
        _run(handler.validate_against_upstream(
            {"file_id": "FILE1", "copy_requires_writer_permission": True},
            _user_with_full_drive(),
        ))


def test_upstream_paginates_and_injects_snapshot(monkeypatch):
    handler = _handler()
    file_meta = {
        "id": "FILE1",
        "name": "Q3 Budget",
        "mimeType": "application/vnd.google-apps.spreadsheet",
        "webViewLink": "https://docs.google.com/spreadsheets/d/FILE1/edit",
        "copyRequiresWriterPermission": False,
        "writersCanShare": True,
        "capabilities": {"canShare": True},
    }
    page1 = _FakeResponse(200, {
        "nextPageToken": "page2",
        "permissions": [{"id": "p1", "type": "user", "role": "owner", "emailAddress": "me@example.com"}],
    })
    page2 = _FakeResponse(200, {
        "permissions": [
            {"id": "p2", "type": "user", "role": "reader", "emailAddress": "bob@example.com", "displayName": "Bob"},
            {"id": "anyoneWithLink", "type": "anyone", "role": "reader", "allowFileDiscovery": False},
        ],
    })
    _mock_upstream(monkeypatch, _FakeResponse(200, file_meta), [page1, page2])

    enriched = _run(handler.validate_against_upstream(
        {
            "file_id": "FILE1",
            "update": [{"permission_id": "p2", "role": "writer"}],
            "remove": ["anyoneWithLink"],
            "copy_requires_writer_permission": True,
        },
        _user_with_full_drive(),
    ))
    snap = enriched["current_sharing"]
    assert snap["file_name"] == "Q3 Budget"
    assert snap["mime_type"] == "application/vnd.google-apps.spreadsheet"
    assert snap["permissions_by_id"]["p2"]["email"] == "bob@example.com"
    assert snap["permissions_by_id"]["p2"]["role"] == "reader"
    assert snap["permissions_by_id"]["anyoneWithLink"]["type"] == "anyone"


def test_upstream_transient_error_defers_to_execute(monkeypatch):
    handler = _handler()
    _mock_upstream(monkeypatch, _FakeResponse(503, {"error": {"message": "Backend Error"}}), [])
    params = {"file_id": "FILE1", "remove": ["p1"]}
    assert _run(handler.validate_against_upstream(params, _user_with_full_drive())) == params


# ---------------------------------------------------------------------------
# render_preview & summary_snippet
# ---------------------------------------------------------------------------


def test_render_preview_full_snapshot():
    handler = _handler()
    params = {
        "file_id": "FILE1",
        "add": [
            {"type": "user", "email": "alice@example.com", "role": "writer"},
            {"type": "anyone", "role": "reader", "allow_file_discovery": False},
        ],
        "update": [{"permission_id": "p2", "role": "commenter"}],
        "remove": ["p3"],
        "send_notification_email": True,
        "email_message": "Please review",
        "copy_requires_writer_permission": True,
        "writers_can_share": False,
        "current_sharing": {
            "file_name": "Q3 Budget",
            "mime_type": "application/vnd.google-apps.spreadsheet",
            "copy_requires_writer_permission": False,
            "writers_can_share": True,
            "permissions_by_id": {
                "p2": {"type": "user", "role": "reader", "email": "bob@example.com", "display_name": "Bob"},
                "p3": {"type": "domain", "role": "reader", "domain": "old.com", "allow_file_discovery": False},
            },
        },
    }
    rows = _run(handler.render_preview(params))
    by_key = {row["key"]: row["value"] for row in rows}
    assert by_key["File"] == "Q3 Budget (Google Sheet)"
    assert by_key["Add access 1"] == "alice@example.com — Editor"
    assert by_key["Add access 2"] == "Anyone with the link (public) — Viewer"
    assert by_key["Change role"] == "Bob (bob@example.com): Viewer → Commenter"
    assert by_key["Remove access"] == "Anyone in old.com (with link) (Viewer)"
    assert by_key["Notify"] == 'Send email — "Please review"'
    assert by_key["Viewer download/copy/print"] == "Allowed → Disabled"
    assert by_key["Editors can share"] == "Allowed → Disabled"


def test_render_preview_fallback_without_snapshot():
    handler = _handler()
    rows = _run(handler.render_preview({
        "file_id": "FILE1",
        "update": [{"permission_id": "p2", "role": "writer"}],
        "remove": ["p3"],
    }))
    by_key = {row["key"]: row["value"] for row in rows}
    assert by_key["File"] == "FILE1"
    assert by_key["Change role"] == "p2 → Editor"
    assert by_key["Remove access"] == "p3"
    assert "Notify" not in by_key


def test_summary_snippet_variants():
    handler = _handler()
    assert handler.summary_snippet({
        "file_id": "FILE1",
        "add": [{"type": "user", "email": "alice@example.com", "role": "writer"}],
        "current_sharing": {"file_name": "Spec"},
    }) == "Spec -- alice@example.com (Editor)"
    assert handler.summary_snippet({
        "file_id": "FILE1",
        "add": [{"type": "user", "email": "a@example.com", "role": "reader"}],
        "update": [{"permission_id": "p1", "role": "writer"}],
        "remove": ["p2", "p3"],
        "writers_can_share": False,
        "current_sharing": {"file_name": "Spec"},
    }) == "Spec -- +1, ~1, -2, settings"


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_rejects_when_not_connected():
    handler = _handler()
    with pytest.raises(RuntimeError, match="not connected"):
        _run(handler.execute(
            {"file_id": "FILE1", "remove": ["p1"]},
            {"id": 1, "google_services_oauth": {}},
        ))


def test_execute_requires_full_drive_scope_not_just_drive_file():
    handler = _handler()
    narrow_user = _user_with_scopes([
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    ])
    with pytest.raises(RuntimeError, match="reconnect Google Services"):
        _run(handler.execute({"file_id": "FILE1", "remove": ["p1"]}, narrow_user))


def test_execute_runs_full_batch_and_builds_expected_requests(monkeypatch):
    handler = _handler()
    calls: list[dict] = []

    async def _fake_request(client, user, method, url, **kwargs):
        calls.append({"method": method, "url": url, "json": kwargs.get("json")})
        if method == "POST":
            body = kwargs["json"]
            if body["type"] == "user":
                return _FakeResponse(200, {
                    "id": "new-u1",
                    "type": "user",
                    "role": "writer",
                    "emailAddress": "alice@example.com",
                })
            return _FakeResponse(200, {
                "id": "anyoneWithLink",
                "type": "anyone",
                "role": "reader",
                "allowFileDiscovery": False,
            })
        if method == "PATCH" and "/permissions/" in url:
            return _FakeResponse(200, {
                "id": "p-bob",
                "type": "user",
                "role": "reader",
                "emailAddress": "bob@example.com",
            })
        if method == "DELETE":
            return _FakeResponse(204)
        # PATCH /files/{id}
        return _FakeResponse(200, {
            "id": "FILE1",
            "name": "Q3 Budget",
            "webViewLink": "https://docs.google.com/spreadsheets/d/FILE1/edit",
            "copyRequiresWriterPermission": True,
            "writersCanShare": False,
        })

    monkeypatch.setattr(
        "chat.action_request_types.update_drive_sharing.make_authenticated_request",
        _fake_request,
    )

    result = _run(handler.execute(
        {
            "file_id": "FILE1",
            "add": [
                {"type": "user", "email": "alice@example.com", "role": "writer"},
                {"type": "anyone", "role": "reader", "allow_file_discovery": False},
            ],
            "update": [{"permission_id": "p-bob", "role": "reader"}],
            "remove": ["p-old"],
            "send_notification_email": True,
            "email_message": "Check tab 2",
            "copy_requires_writer_permission": True,
            "writers_can_share": False,
        },
        _user_with_full_drive(),
    ))

    assert len(calls) == 5

    # 1. POST user permission carries sendNotificationEmail + emailMessage
    q0 = parse_qs(urlsplit(calls[0]["url"]).query)
    assert calls[0]["method"] == "POST"
    assert q0["supportsAllDrives"] == ["true"]
    assert q0["sendNotificationEmail"] == ["true"]
    assert q0["emailMessage"] == ["Check tab 2"]
    assert calls[0]["json"] == {
        "type": "user",
        "role": "writer",
        "emailAddress": "alice@example.com",
    }

    # 2. POST anyone permission must NOT carry sendNotificationEmail or emailMessage
    q1 = parse_qs(urlsplit(calls[1]["url"]).query)
    assert calls[1]["method"] == "POST"
    assert "sendNotificationEmail" not in q1
    assert "emailMessage" not in q1
    assert calls[1]["json"] == {
        "type": "anyone",
        "role": "reader",
        "allowFileDiscovery": False,
    }

    # 3. PATCH existing permission
    assert calls[2]["method"] == "PATCH"
    assert "/files/FILE1/permissions/p-bob?" in calls[2]["url"]
    assert calls[2]["json"] == {"role": "reader"}

    # 4. DELETE permission
    assert calls[3]["method"] == "DELETE"
    assert "/files/FILE1/permissions/p-old?supportsAllDrives=true" in calls[3]["url"]

    # 5. PATCH file sharing flags
    assert calls[4]["method"] == "PATCH"
    assert "/files/FILE1?" in calls[4]["url"]
    assert calls[4]["json"] == {
        "copyRequiresWriterPermission": True,
        "writersCanShare": False,
    }

    assert result["success"] is True
    assert result["file_name"] == "Q3 Budget"
    assert result["url"] == "https://docs.google.com/spreadsheets/d/FILE1/edit"
    assert len(result["added"]) == 2
    assert result["added"][0]["permission_id"] == "new-u1"
    assert result["updated"] == [{
        "permission_id": "p-bob",
        "type": "user",
        "role": "reader",
        "email": "bob@example.com",
    }]
    assert result["removed"] == ["p-old"]
    assert result["settings_updated"] == {
        "copy_requires_writer_permission": True,
        "writers_can_share": False,
    }


def test_execute_partial_failure_reports_completed_changes(monkeypatch):
    handler = _handler()
    step = {"n": 0}

    async def _fake_request(client, user, method, url, **kwargs):
        step["n"] += 1
        if step["n"] == 1:
            return _FakeResponse(200, {
                "id": "new-1",
                "type": "user",
                "role": "reader",
                "emailAddress": "a@example.com",
            })
        return _FakeResponse(403, {
            "error": {
                "message": "The user does not have sufficient permissions for this file.",
                "errors": [{"reason": "cannotShareFile"}],
            },
        })

    monkeypatch.setattr(
        "chat.action_request_types.update_drive_sharing.make_authenticated_request",
        _fake_request,
    )

    with pytest.raises(RuntimeError) as excinfo:
        _run(handler.execute(
            {
                "file_id": "FILE1",
                "add": [{"type": "user", "email": "a@example.com", "role": "reader"}],
                "remove": ["p-bad"],
            },
            _user_with_full_drive(),
        ))
    msg = str(excinfo.value)
    # File-ACL 403 must NOT turn into a bogus OAuth reconnect prompt
    assert "reconnect" not in msg.lower()
    assert "sufficient permissions for this file" in msg
    assert "Partial changes were already applied" in msg
    assert "a@example.com" in msg


def test_execute_scope_403_maps_to_reauth(monkeypatch):
    handler = _handler()

    async def _fake_request(client, user, method, url, **kwargs):
        return _FakeResponse(403, {
            "error": {
                "message": "Request had insufficient authentication scopes.",
                "errors": [{"reason": "insufficientPermissions"}],
            },
        })

    monkeypatch.setattr(
        "chat.action_request_types.update_drive_sharing.make_authenticated_request",
        _fake_request,
    )

    with pytest.raises(RuntimeError, match="reconnect Google Services"):
        _run(handler.execute({"file_id": "FILE1", "remove": ["p1"]}, _user_with_full_drive()))
