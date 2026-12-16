"""Tests for the copy_drive_file action_request handler."""

import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


def _handler():
    from chat.action_request_types.copy_drive_file import CopyDriveFileHandler
    return CopyDriveFileHandler()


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
    assert handler.type_name == ActionRequestType.COPY_DRIVE_FILE
    assert handler.display_name == "Copy Drive File"
    assert handler.approve_label == "Copy"
    assert handler.resolved_label == "Copied"


# ---------------------------------------------------------------------------
# validate_params
# ---------------------------------------------------------------------------


def test_validate_params_minimal():
    out = _handler().validate_params({"file_id": "  FILE123  "})
    assert out == {"file_id": "FILE123"}


def test_validate_params_full_with_folder_id():
    out = _handler().validate_params({
        "file_id": "FILE123",
        "name": "  Q3 Report  ",
        "folder_id": "  FOLDER1  ",
    })
    assert out == {"file_id": "FILE123", "name": "Q3 Report", "folder_id": "FOLDER1"}


def test_validate_params_with_new_folder():
    out = _handler().validate_params({
        "file_id": "FILE123",
        "new_folder_name": "  Q3 Pack  ",
        "new_folder_parent_id": "  PARENT1  ",
    })
    assert out == {
        "file_id": "FILE123",
        "new_folder_name": "Q3 Pack",
        "new_folder_parent_id": "PARENT1",
    }


def test_validate_params_rejects_missing_file_id():
    with pytest.raises(ValueError, match="file_id"):
        _handler().validate_params({})


def test_validate_params_rejects_url_file_id():
    with pytest.raises(ValueError, match="bare Google Drive file ID"):
        _handler().validate_params({
            "file_id": "https://docs.google.com/document/d/abc/edit",
        })


def test_validate_params_rejects_mutually_exclusive_folder_options():
    with pytest.raises(ValueError, match="mutually exclusive"):
        _handler().validate_params({
            "file_id": "FILE123",
            "folder_id": "F1",
            "new_folder_name": "New",
        })


def test_validate_params_rejects_parent_id_without_new_folder_name():
    with pytest.raises(ValueError, match="new_folder_name"):
        _handler().validate_params({
            "file_id": "FILE123",
            "new_folder_parent_id": "P1",
        })


def test_validate_params_rejects_empty_name():
    with pytest.raises(ValueError, match="name"):
        _handler().validate_params({"file_id": "FILE123", "name": "   "})


# ---------------------------------------------------------------------------
# validate_against_upstream
# ---------------------------------------------------------------------------


def test_validate_against_upstream_captures_source_and_folder_names(monkeypatch):
    responses = [
        _FakeResponse(200, {
            "id": "T1",
            "name": "Proposal Template",
            "mimeType": "application/vnd.google-apps.document",
            "trashed": False,
            "capabilities": {"canCopy": True},
        }),
        _FakeResponse(200, {
            "id": "F1",
            "name": "Client Deals",
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": False,
        }),
    ]

    async def _fake_req(client, user, method, url, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    out = _run(_handler().validate_against_upstream(
        {"file_id": "T1", "name": "Acme Proposal", "folder_id": "F1"},
        _user_with_full_drive_scope(),
    ))
    assert out["copy_context"] == {
        "source_name": "Proposal Template",
        "source_mime_type": "application/vnd.google-apps.document",
        "folder_name": "Client Deals",
    }


def test_validate_against_upstream_rejects_missing_source(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(404)

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="not found"):
        _run(_handler().validate_against_upstream(
            {"file_id": "NOPE"}, _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_folder_source(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "DIR1",
            "name": "My Folder",
            "mimeType": "application/vnd.google-apps.folder",
        })

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="does not support copying folders"):
        _run(_handler().validate_against_upstream(
            {"file_id": "DIR1"}, _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_non_copyable(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "T1",
            "name": "Locked Doc",
            "mimeType": "application/vnd.google-apps.document",
            "capabilities": {"canCopy": False},
        })

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="permission to copy"):
        _run(_handler().validate_against_upstream(
            {"file_id": "T1"}, _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_non_folder_destination(monkeypatch):
    responses = [
        _FakeResponse(200, {
            "id": "T1",
            "name": "Template",
            "mimeType": "application/vnd.google-apps.document",
        }),
        _FakeResponse(200, {
            "id": "NOTDIR",
            "name": "Other.pdf",
            "mimeType": "application/pdf",
        }),
    ]

    async def _fake_req(client, user, method, url, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="is not a folder"):
        _run(_handler().validate_against_upstream(
            {"file_id": "T1", "folder_id": "NOTDIR"}, _user_with_full_drive_scope(),
        ))


# ---------------------------------------------------------------------------
# render_preview
# ---------------------------------------------------------------------------


def test_render_preview_with_context():
    fields = _run(_handler().render_preview({
        "file_id": "T1",
        "name": "Q3 Memo",
        "folder_id": "F1",
        "copy_context": {
            "source_name": "Memo Template",
            "source_mime_type": "application/vnd.google-apps.document",
            "folder_name": "Board Packs",
        },
    }))
    assert fields == [
        {"key": "Source", "value": "Memo Template (Google Doc)"},
        {"key": "New name", "value": "Q3 Memo"},
        {"key": "Destination", "value": "Board Packs"},
    ]


def test_render_preview_default_name_and_destination():
    fields = _run(_handler().render_preview({
        "file_id": "T1",
        "copy_context": {"source_name": "Sheet Template"},
    }))
    assert fields == [
        {"key": "Source", "value": "Sheet Template"},
        {"key": "New name", "value": "Copy of Sheet Template"},
        {"key": "Destination", "value": "Same folder as source"},
    ]


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_rejects_missing_full_drive_scope():
    user = {
        "id": 1,
        "google_services_oauth": {
            "access_token": "tok",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
        },
    }
    with pytest.raises(RuntimeError, match="full Google Drive access"):
        _run(_handler().execute({"file_id": "T1"}, user))


def test_execute_copies_file_into_existing_folder(monkeypatch):
    captured: dict = {}

    async def _fake_req(client, user, method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        return _FakeResponse(200, {
            "id": "COPY1",
            "name": "Acme Memo",
            "mimeType": "application/vnd.google-apps.document",
            "webViewLink": "https://docs.google.com/document/d/COPY1/edit",
        })

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    result = _run(_handler().execute(
        {"file_id": "T1", "name": "Acme Memo", "folder_id": "F1"},
        _user_with_full_drive_scope(),
    ))
    assert captured["method"] == "POST"
    assert "/files/T1/copy" in captured["url"]
    assert "supportsAllDrives=true" in captured["url"]
    assert captured["json"] == {"name": "Acme Memo", "parents": ["F1"]}
    assert result == {
        "success": True,
        "file_id": "COPY1",
        "name": "Acme Memo",
        "mime_type": "application/vnd.google-apps.document",
        "url": "https://docs.google.com/document/d/COPY1/edit",
        "source_file_id": "T1",
    }


def test_execute_creates_new_folder_and_reports_recovery_on_copy_error(monkeypatch):
    async def _fake_create_folder(user, name, parent_folder_id=None):
        return {"id": "NEWDIR1", "name": name}

    monkeypatch.setattr(
        "chat.action_request_types._drive.create_folder",
        _fake_create_folder,
    )

    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(500, {"error": {"message": "Internal Error"}})

    monkeypatch.setattr(
        "chat.action_request_types.copy_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(RuntimeError, match="folder_id=NEWDIR1"):
        _run(_handler().execute(
            {"file_id": "T1", "new_folder_name": "Q3 Pack"},
            _user_with_full_drive_scope(),
        ))
