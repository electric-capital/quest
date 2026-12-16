"""Tests for the comment_on_drive_file action_request handler."""

import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


def _handler():
    from chat.action_request_types.comment_on_drive_file import CommentOnDriveFileHandler
    return CommentOnDriveFileHandler()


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
    assert handler.type_name == ActionRequestType.COMMENT_ON_DRIVE_FILE
    assert handler.display_name == "Comment on Drive File"
    assert handler.approve_label == "Post Comment"
    assert handler.resolved_label == "Commented"


# ---------------------------------------------------------------------------
# validate_params
# ---------------------------------------------------------------------------


def test_validate_params_new_comment_with_quote():
    out = _handler().validate_params({
        "file_id": " DOC1 ",
        "content": "  Check indemnity cap.  ",
        "quoted_text": "  Liability is uncapped.  ",
    })
    assert out == {
        "file_id": "DOC1",
        "content": "Check indemnity cap.",
        "quoted_text": "Liability is uncapped.",
    }


def test_validate_params_reply_and_resolve_without_content():
    out = _handler().validate_params({
        "file_id": "DOC1",
        "comment_id": "C1",
        "action": "resolve",
    })
    assert out == {"file_id": "DOC1", "comment_id": "C1", "action": "resolve"}


def test_validate_params_rejects_action_without_comment_id():
    with pytest.raises(ValueError, match="comment_id must be provided"):
        _handler().validate_params({
            "file_id": "DOC1",
            "content": "Done",
            "action": "resolve",
        })


def test_validate_params_rejects_quoted_text_on_reply():
    with pytest.raises(ValueError, match="creating a new comment"):
        _handler().validate_params({
            "file_id": "DOC1",
            "comment_id": "C1",
            "content": "Reply",
            "quoted_text": "Some quote",
        })


def test_validate_params_rejects_missing_content_without_action():
    with pytest.raises(ValueError, match="content"):
        _handler().validate_params({"file_id": "DOC1", "comment_id": "C1"})


def test_validate_params_rejects_invalid_action():
    with pytest.raises(ValueError, match="resolve, reopen"):
        _handler().validate_params({
            "file_id": "DOC1",
            "comment_id": "C1",
            "action": "delete",
        })


# ---------------------------------------------------------------------------
# validate_against_upstream
# ---------------------------------------------------------------------------


def test_validate_against_upstream_captures_doc_and_parent_comment(monkeypatch):
    responses = [
        _FakeResponse(200, {
            "id": "DOC1",
            "name": "Q3 Strategy",
            "mimeType": "application/vnd.google-apps.document",
            "webViewLink": "https://docs.google.com/document/d/DOC1/edit",
            "capabilities": {"canComment": True},
        }),
        _FakeResponse(200, {
            "id": "C1",
            "content": "Should we update the ARR target here?",
            "resolved": False,
            "deleted": False,
            "author": {"displayName": "Alice Smith"},
            "quotedFileContent": {"value": "ARR target: $10M"},
        }),
    ]

    async def _fake_req(client, user, method, url, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    out = _run(_handler().validate_against_upstream(
        {"file_id": "DOC1", "comment_id": "C1", "content": "Yes, updated to $12M.", "action": "resolve"},
        _user_with_full_drive_scope(),
    ))
    assert out["comment_context"] == {
        "file_name": "Q3 Strategy",
        "mime_type": "application/vnd.google-apps.document",
        "web_view_link": "https://docs.google.com/document/d/DOC1/edit",
        "parent_comment": {
            "author": "Alice Smith",
            "content": "Should we update the ARR target here?",
            "quoted_text": "ARR target: $10M",
            "resolved": False,
        },
    }


def test_validate_against_upstream_rejects_folder(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "DIR1",
            "name": "Folder",
            "mimeType": "application/vnd.google-apps.folder",
        })

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="do not support comments"):
        _run(_handler().validate_against_upstream(
            {"file_id": "DIR1", "content": "Hi"}, _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_non_commentable_file(monkeypatch):
    async def _fake_req(client, user, method, url, **kwargs):
        return _FakeResponse(200, {
            "id": "DOC1",
            "name": "Locked Doc",
            "mimeType": "application/vnd.google-apps.document",
            "capabilities": {"canComment": False},
        })

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="permission to comment"):
        _run(_handler().validate_against_upstream(
            {"file_id": "DOC1", "content": "Hi"}, _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_missing_parent_comment(monkeypatch):
    responses = [
        _FakeResponse(200, {
            "id": "DOC1",
            "name": "Doc",
            "mimeType": "application/vnd.google-apps.document",
            "capabilities": {"canComment": True},
        }),
        _FakeResponse(404),
    ]

    async def _fake_req(client, user, method, url, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="Comment 'C_BAD' not found"):
        _run(_handler().validate_against_upstream(
            {"file_id": "DOC1", "comment_id": "C_BAD", "content": "Reply"},
            _user_with_full_drive_scope(),
        ))


def test_validate_against_upstream_rejects_noop_resolve(monkeypatch):
    responses = [
        _FakeResponse(200, {
            "id": "DOC1",
            "name": "Doc",
            "mimeType": "application/vnd.google-apps.document",
            "capabilities": {"canComment": True},
        }),
        _FakeResponse(200, {"id": "C1", "content": "Old", "resolved": True}),
    ]

    async def _fake_req(client, user, method, url, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    with pytest.raises(ValueError, match="already resolved"):
        _run(_handler().validate_against_upstream(
            {"file_id": "DOC1", "comment_id": "C1", "action": "resolve"},
            _user_with_full_drive_scope(),
        ))


# ---------------------------------------------------------------------------
# render_preview
# ---------------------------------------------------------------------------


def test_render_preview_new_comment():
    fields = _run(_handler().render_preview({
        "file_id": "DOC1",
        "quoted_text": "Indemnity is uncapped.",
        "content": "Cap at 12 months fees.",
        "comment_context": {
            "file_name": "MSA",
            "mime_type": "application/vnd.google-apps.document",
        },
    }))
    assert fields == [
        {"key": "File", "value": "MSA (Google Doc)"},
        {"key": "Action", "value": "New comment"},
        {"key": "Quoted text", "value": "Indemnity is uncapped."},
        {"key": "Comment", "value": "Cap at 12 months fees."},
    ]


def test_render_preview_reply_and_resolve():
    fields = _run(_handler().render_preview({
        "file_id": "DOC1",
        "comment_id": "C1",
        "content": "Updated!",
        "action": "resolve",
        "comment_context": {
            "file_name": "Q3 Doc",
            "mime_type": "application/vnd.google-apps.document",
            "parent_comment": {
                "author": "Alice",
                "content": "Check Q3 revenue?",
                "quoted_text": "Revenue: $4M",
                "resolved": False,
            },
        },
    }))
    assert fields == [
        {"key": "File", "value": "Q3 Doc (Google Doc)"},
        {"key": "Action", "value": "Reply & resolve thread"},
        {"key": "Thread", "value": "Alice: Check Q3 revenue?"},
        {"key": "Quoted text", "value": "Revenue: $4M"},
        {"key": "Reply", "value": "Updated!"},
    ]


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


def test_execute_creates_new_comment_with_fields_param(monkeypatch):
    captured: dict = {}

    async def _fake_req(client, user, method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        return _FakeResponse(200, {"id": "NEW_C1", "content": "Flagged clause."})

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    result = _run(_handler().execute(
        {
            "file_id": "DOC1",
            "content": "Flagged clause.",
            "quoted_text": "Uncapped liability",
            "comment_context": {
                "file_name": "MSA",
                "mime_type": "application/vnd.google-apps.document",
            },
        },
        _user_with_full_drive_scope(),
    ))
    assert captured["method"] == "POST"
    assert "/files/DOC1/comments?fields=" in captured["url"]
    assert captured["json"] == {
        "content": "Flagged clause.",
        "quotedFileContent": {"mimeType": "text/plain", "value": "Uncapped liability"},
    }
    assert result == {
        "success": True,
        "file_id": "DOC1",
        "file_name": "MSA",
        "url": "https://docs.google.com/document/d/DOC1/edit",
        "comment_id": "NEW_C1",
        "content": "Flagged clause.",
    }


def test_execute_posts_reply_with_resolve_action(monkeypatch):
    captured: dict = {}

    async def _fake_req(client, user, method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        return _FakeResponse(200, {
            "id": "REP1",
            "content": "Fixed.",
            "action": "resolve",
        })

    monkeypatch.setattr(
        "chat.action_request_types.comment_on_drive_file.make_authenticated_request",
        _fake_req,
    )

    result = _run(_handler().execute(
        {
            "file_id": "DOC1",
            "comment_id": "C1",
            "content": "Fixed.",
            "action": "resolve",
            "comment_context": {"file_name": "MSA", "web_view_link": "https://docs.google.com/document/d/DOC1/edit"},
        },
        _user_with_full_drive_scope(),
    ))
    assert captured["method"] == "POST"
    assert "/files/DOC1/comments/C1/replies?fields=" in captured["url"]
    assert captured["json"] == {"content": "Fixed.", "action": "resolve"}
    assert result == {
        "success": True,
        "file_id": "DOC1",
        "file_name": "MSA",
        "url": "https://docs.google.com/document/d/DOC1/edit",
        "comment_id": "C1",
        "reply_id": "REP1",
        "content": "Fixed.",
        "action": "resolve",
    }


def test_execute_rejects_missing_full_drive_scope():
    user = {
        "id": 1,
        "google_services_oauth": {
            "access_token": "tok",
            "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        },
    }
    with pytest.raises(RuntimeError, match="full Google Drive access"):
        _run(_handler().execute({"file_id": "DOC1", "content": "Hi"}, user))
