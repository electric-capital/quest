"""Tests for the organize_drive_files action_request handler."""

import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


def _handler():
    from chat.action_request_types.organize_drive_files import OrganizeDriveFilesHandler
    return OrganizeDriveFilesHandler()


def _user_with_full_drive_scope():
    return {
        "id": 1,
        "google_services_oauth": {
            "access_token": "tok",
            "scopes": ["https://www.googleapis.com/auth/drive"],
        },
    }


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_handler_metadata():
    from db.models import ActionRequestType

    handler = _handler()
    assert handler.type_name == ActionRequestType.ORGANIZE_DRIVE_FILES
    assert handler.display_name == "Organize Drive Files"
    assert handler.approve_label == "Apply Changes"
    assert handler.resolved_label == "Organized"


# ---------------------------------------------------------------------------
# validate_params
# ---------------------------------------------------------------------------


def test_validate_params_batch_rename_move_trash():
    out = _handler().validate_params({
        "operations": [
            {"file_id": " F1 ", "name": " New Name.pdf ", "move_to_folder_id": " DIR1 "},
            {"file_id": "F2", "trashed": True},
            {"file_id": "F3", "trashed": False, "move_to_folder_id": "root"},
        ],
    })
    assert out == {
        "operations": [
            {"file_id": "F1", "name": "New Name.pdf", "move_to_folder_id": "DIR1"},
            {"file_id": "F2", "trashed": True},
            {"file_id": "F3", "trashed": False, "move_to_folder_id": "root"},
        ],
    }


def test_validate_params_rejects_empty_operations():
    with pytest.raises(ValueError, match="operations"):
        _handler().validate_params({"operations": []})


def test_validate_params_rejects_over_cap():
    with pytest.raises(ValueError, match="at most 25"):
        _handler().validate_params({
            "operations": [{"file_id": f"F{i}", "trashed": True} for i in range(26)],
        })


def test_validate_params_rejects_duplicate_file_id():
    with pytest.raises(ValueError, match="duplicates"):
        _handler().validate_params({
            "operations": [
                {"file_id": "F1", "name": "A"},
                {"file_id": "F1", "move_to_folder_id": "D1"},
            ],
        })


def test_validate_params_rejects_no_change_fields():
    with pytest.raises(ValueError, match="at least one change"):
        _handler().validate_params({"operations": [{"file_id": "F1"}]})


def test_validate_params_rejects_trash_combined_with_rename():
    with pytest.raises(ValueError, match="cannot combine trashed=true"):
        _handler().validate_params({
            "operations": [{"file_id": "F1", "name": "X", "trashed": True}],
        })


def test_validate_params_rejects_self_move():
    with pytest.raises(ValueError, match="folder into itself"):
        _handler().validate_params({
            "operations": [{"file_id": "DIR1", "move_to_folder_id": "DIR1"}],
        })


def test_validate_params_rejects_non_bool_trashed():
    with pytest.raises(ValueError, match="boolean"):
        _handler().validate_params({
            "operations": [{"file_id": "F1", "trashed": "true"}],
        })


# ---------------------------------------------------------------------------
# validate_against_upstream
# ---------------------------------------------------------------------------


def test_validate_against_upstream_resolves_parent_and_dest_names(monkeypatch):
    def _route(url: str):
        if "/files/F1?" in url:
            return _FakeResponse(200, {
                "id": "F1",
                "name": "Draft.pdf",
                "mimeType": "application/pdf",
                "parents": ["OLD_DIR"],
                "trashed": False,
                "capabilities": {"canRename": True, "canMoveItemWithinDrive": True},
            })
        if "/files/NEW_DIR?" in url:
            return _FakeResponse(200, {
                "id": "NEW_DIR",
                "name": "Final Reports",
                "mimeType": "application/vnd.google-apps.folder",
                "trashed": False,
            })
        if "/files/OLD_DIR?" in url:
            return _FakeResponse(200, {"name": "Inbox"})
        raise AssertionError(f"Unexpected URL: {url}")

    async def _fake_req(client, user, method, url, **kwargs):
        return _route(url)

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    out = _run(_handler().validate_against_upstream(
        {"operations": [{"file_id": "F1", "name": "Final.pdf", "move_to_folder_id": "NEW_DIR"}]},
        _user_with_full_drive_scope(),
    ))
    ctx = out["organize_context"]
    assert ctx["files"]["F1"]["name"] == "Draft.pdf"
    assert ctx["folders"]["OLD_DIR"] == "Inbox"
    assert ctx["folders"]["NEW_DIR"] == "Final Reports"


def test_validate_against_upstream_rejects_capability_denied(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "F1",
            "name": "ReadOnly.pdf",
            "mimeType": "application/pdf",
            "trashed": False,
            "capabilities": {"canTrash": False},
        })

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="permission to move 'ReadOnly.pdf' to Trash"):
        _run(_handler().validate_against_upstream(
            {"operations": [{"file_id": "F1", "trashed": True}]},
            _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_cross_drive_move_when_forbidden(monkeypatch):
    def _route(url: str):
        if "/files/F1?" in url:
            return _FakeResponse(200, {
                "id": "F1",
                "name": "SharedDoc",
                "mimeType": "application/vnd.google-apps.document",
                "parents": ["P1"],
                "driveId": "DRIVE_A",
                "capabilities": {
                    "canMoveItemWithinDrive": True,
                    "canMoveItemOutOfDrive": False,
                },
            })
        if "/files/DEST?" in url:
            return _FakeResponse(200, {
                "id": "DEST",
                "name": "Other Drive Folder",
                "mimeType": "application/vnd.google-apps.folder",
                "driveId": "DRIVE_B",
            })
        raise AssertionError(url)

    async def _fake_req(client, user, method, url, **kwargs):
        return _route(url)

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="out of its current drive"):
        _run(_handler().validate_against_upstream(
            {"operations": [{"file_id": "F1", "move_to_folder_id": "DEST"}]},
            _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_noop(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "F1",
            "name": "Same Name",
            "mimeType": "application/pdf",
            "capabilities": {"canRename": True},
        })

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="No changes to apply"):
        _run(_handler().validate_against_upstream(
            {"operations": [{"file_id": "F1", "name": "Same Name"}]},
            _user_with_full_drive_scope(),
        ))


# ---------------------------------------------------------------------------
# render_preview
# ---------------------------------------------------------------------------


def test_render_preview_single_rename_and_move():
    fields = _run(_handler().render_preview({
        "operations": [
            {"file_id": "F1", "name": "Final.pdf", "move_to_folder_id": "NEW_DIR"},
        ],
        "organize_context": {
            "files": {
                "F1": {
                    "name": "Draft.pdf",
                    "mime_type": "application/pdf",
                    "parents": ["OLD_DIR"],
                },
            },
            "folders": {"OLD_DIR": "Inbox", "NEW_DIR": "Archive"},
        },
    }))
    assert fields == [
        {"key": "File", "value": "Draft.pdf"},
        {"key": "Rename", "value": "Draft.pdf → Final.pdf"},
        {"key": "Move", "value": "Inbox → Archive"},
    ]


def test_render_preview_batch_items():
    fields = _run(_handler().render_preview({
        "operations": [
            {"file_id": "F1", "move_to_folder_id": "ARC"},
            {"file_id": "F2", "trashed": True},
        ],
        "organize_context": {
            "files": {
                "F1": {"name": "A.pdf", "parents": ["INBOX"]},
                "F2": {"name": "Old.txt", "parents": ["INBOX"]},
            },
            "folders": {"INBOX": "Inbox", "ARC": "Archive"},
        },
    }))
    assert fields == [
        {"key": "Items", "value": "2 items"},
        {"key": "Item 1", "value": "A.pdf: move Inbox → Archive"},
        {"key": "Item 2", "value": "Old.txt: move to Trash (reversible)"},
    ]


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_moves_and_trashes_via_patch_never_delete(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    async def _fake_req(client, user, method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        if method == "GET":
            return _FakeResponse(200, {"parents": ["OLD_DIR"]})
        if "/files/F1?" in url:
            return _FakeResponse(200, {
                "id": "F1",
                "name": "Final.pdf",
                "mimeType": "application/pdf",
                "parents": ["ARC"],
                "trashed": False,
                "webViewLink": "https://drive.google.com/file/d/F1/view",
            })
        if "/files/F2?" in url:
            return _FakeResponse(200, {
                "id": "F2",
                "name": "Old.txt",
                "mimeType": "text/plain",
                "parents": ["INBOX"],
                "trashed": True,
            })
        raise AssertionError(url)

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    result = _run(_handler().execute(
        {
            "operations": [
                {"file_id": "F1", "name": "Final.pdf", "move_to_folder_id": "ARC"},
                {"file_id": "F2", "trashed": True},
            ],
        },
        _user_with_full_drive_scope(),
    ))

    assert result["success"] is True
    assert result["count"] == 2
    assert result["results"][0]["parents"] == ["ARC"]
    assert result["results"][1]["trashed"] is True
    # Confirm no DELETE calls were ever made.
    assert all(m in ("GET", "PATCH") for m, _, _ in calls)
    patch_f1 = [c for c in calls if c[0] == "PATCH" and "/files/F1?" in c[1]][0]
    assert "addParents=ARC" in patch_f1[1]
    assert "removeParents=OLD_DIR" in patch_f1[1]
    assert "supportsAllDrives=true" in patch_f1[1]
    assert patch_f1[2] == {"name": "Final.pdf"}
    patch_f2 = [c for c in calls if c[0] == "PATCH" and "/files/F2?" in c[1]][0]
    assert patch_f2[2] == {"trashed": True}


def test_execute_partial_failure_reports_completed_items(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        if "/files/F1?" in url:
            return _FakeResponse(200, {"id": "F1", "name": "Done.pdf", "trashed": True})
        return _FakeResponse(500, {"error": {"message": "Server Error"}})

    monkeypatch.setattr(
        "chat.action_request_types.organize_drive_files.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(RuntimeError, match=r"1 of 2: Done\.pdf \(F1\)"):
        _run(_handler().execute(
            {
                "operations": [
                    {"file_id": "F1", "trashed": True},
                    {"file_id": "F2", "trashed": True},
                ],
            },
            _user_with_full_drive_scope(),
        ))
