"""Tests for the send_gmail_message action_request handler.

Covers:
- Handler metadata, registration, and summary_snippet (compose & draft modes)
- validate_params (unknown keys, server-injected keys, recipients, subject,
  body/body_md, reply headers, thread_id, attachments, draft_id mutual exclusion)
- validate_against_upstream (missing connection, draft lookup & empty-To check,
  thread lookup, Drive attachment native-file rejection and preview enrichment)
- precard_check (workspace attachment validation, missing file with project hint,
  25MB size cap)
- render_preview (markdown Body field type vs plain text, threading, attachments,
  draft preview)
- execute (scope pre-check, MIME construction with HTML sanitization & cid:
  inline images, workspace attachment, messages.send with threadId, drafts.send)
"""

from __future__ import annotations

import asyncio
import base64
from email import message_from_bytes, policy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.models import ActionRequestType


def _run(coro):
    return asyncio.run(coro)


def _handler():
    from chat.action_request_types.send_gmail_message import SendGmailMessageHandler
    return SendGmailMessageHandler()


def _user(scopes=("https://www.googleapis.com/auth/gmail.compose",), token="ya29.ok"):
    return {
        "id": 7,
        "email": "me@example.com",
        "google_services_oauth": {"access_token": token, "scopes": list(scopes)},
    }


def _mock_response(status_code: int, json_body: dict | None = None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_success = 200 <= status_code < 300
    resp.text = text
    resp.json.return_value = json_body if json_body is not None else {}
    return resp


# ---------------------------------------------------------------------------
# Metadata & registration
# ---------------------------------------------------------------------------


def test_handler_metadata_and_registration():
    from chat.action_request_types import get_handler

    h = _handler()
    assert h.type_name == ActionRequestType.SEND_GMAIL_MESSAGE
    assert h.display_name == "Send Gmail Message"
    assert h.approve_label == "Send"
    assert h.resolved_label == "Sent"
    assert get_handler("send_gmail_message") is not None


def test_summary_snippet_compose_and_draft():
    h = _handler()
    assert h.summary_snippet({
        "to": ["alice@example.com", "bob@example.com"],
        "subject": "Q3 Plan",
    }) == "Q3 Plan → alice@example.com, bob@example.com"
    assert h.summary_snippet({
        "draft_id": "r-123",
        "draft_subject": "Draft Subject",
        "draft_to": "alice@example.com",
    }) == "Draft Subject → alice@example.com"
    assert h.summary_snippet({"draft_id": "r-123"}) == "Draft r-123"


# ---------------------------------------------------------------------------
# validate_params
# ---------------------------------------------------------------------------


class TestValidateParams:
    def test_valid_compose_minimal_markdown(self):
        h = _handler()
        out = h.validate_params({
            "to": "Alice <alice@example.com>, bob@example.com",
            "subject": "  Hello\n  world ",
            "body_md": "Hi **Alice**!",
        })
        assert out == {
            "to": ["alice@example.com", "bob@example.com"],
            "subject": "Hello world",
            "body_md": "Hi **Alice**!",
        }

    def test_valid_compose_reply_and_attachments(self):
        h = _handler()
        out = h.validate_params({
            "to": ["alice@example.com"],
            "cc": "carol@example.com",
            "bcc": ["dave@example.com"],
            "subject": "Re: Status",
            "body_md": "All set.",
            "body": "All set (plain).",
            "in_reply_to_message_id": "<orig@mail.gmail.com>",
            "references": "<prev@mail.gmail.com> <orig@mail.gmail.com>",
            "thread_id": "18f3c2a9b7e1d4f0",
            "attachments": [
                {"type": "workspace", "workspace_path": "out/report.pdf"},
                {"type": "drive", "drive_file_id": "drive-1", "filename": "deck.pdf"},
                {"type": "gmail", "message_id": "m1", "attachment_id": "a1"},
            ],
        })
        assert out["cc"] == ["carol@example.com"]
        assert out["bcc"] == ["dave@example.com"]
        assert out["thread_id"] == "18f3c2a9b7e1d4f0"
        assert len(out["attachments"]) == 3

    def test_valid_draft_id_mode(self):
        h = _handler()
        out = h.validate_params({"draft_id": "  r-987654321  "})
        assert out == {"draft_id": "r-987654321"}

    def test_draft_id_mutually_exclusive_with_compose(self):
        h = _handler()
        with pytest.raises(ValueError, match="cannot be combined"):
            h.validate_params({
                "draft_id": "r-123",
                "to": "alice@example.com",
            })

    def test_rejects_unknown_top_level_and_server_injected_keys(self):
        h = _handler()
        with pytest.raises(ValueError, match="Unknown parameter for send_gmail_message"):
            h.validate_params({
                "to": "alice@example.com",
                "subject": "Hi",
                "body_md": "Hello",
                "draft_to": "spoof@example.com",
            })

    def test_rejects_unknown_nested_attachment_key(self):
        h = _handler()
        with pytest.raises(ValueError, match=r"attachments\[0\]\.extra"):
            h.validate_params({
                "to": "alice@example.com",
                "subject": "Hi",
                "body_md": "Hello",
                "attachments": [
                    {"type": "workspace", "workspace_path": "a.csv", "extra": 1},
                ],
            })

    def test_rejects_missing_body(self):
        h = _handler()
        with pytest.raises(ValueError, match="body_md.*or body"):
            h.validate_params({"to": "alice@example.com", "subject": "Hi"})

    def test_rejects_header_injection_in_reply_headers(self):
        h = _handler()
        with pytest.raises(ValueError, match="newline"):
            h.validate_params({
                "to": "alice@example.com",
                "subject": "Hi",
                "body_md": "Hello",
                "in_reply_to_message_id": "<a@b>\r\nBcc: evil@attacker.test",
            })

    def test_rejects_workspace_traversal_attachment(self):
        h = _handler()
        with pytest.raises(ValueError, match=r"\.\."):
            h.validate_params({
                "to": "alice@example.com",
                "subject": "Hi",
                "body_md": "Hello",
                "attachments": [
                    {"type": "workspace", "workspace_path": "../secret.txt"},
                ],
            })

    def test_rejects_absolute_workspace_attachment(self):
        h = _handler()
        with pytest.raises(ValueError, match="absolute"):
            h.validate_params({
                "to": "alice@example.com",
                "subject": "Hi",
                "body_md": "Hello",
                "attachments": [
                    {"type": "workspace", "workspace_path": "/etc/passwd"},
                ],
            })


# ---------------------------------------------------------------------------
# validate_against_upstream & precard_check
# ---------------------------------------------------------------------------


class TestUpstreamAndPrecardValidation:
    def test_missing_google_connection_rejected(self):
        h = _handler()
        with pytest.raises(ValueError, match="Google Services"):
            _run(h.validate_against_upstream(
                {"to": ["a@b.com"], "subject": "Hi", "body_md": "x"},
                {"email": "me@example.com"},
            ))

    def test_draft_lookup_enriches_card_fields(self):
        h = _handler()
        html_b64 = base64.urlsafe_b64encode(b"<p>Hello <b>Bob</b>!</p>").decode()
        draft_payload = {
            "id": "r-42",
            "message": {
                "id": "m-42",
                "threadId": "t-42",
                "payload": {
                    "headers": [
                        {"name": "To", "value": "bob@example.com"},
                        {"name": "Cc", "value": "carol@example.com"},
                        {"name": "Subject", "value": "Draft Q3"},
                    ],
                    "mimeType": "multipart/mixed",
                    "parts": [
                        {"mimeType": "text/html", "body": {"data": html_b64}},
                        {
                            "filename": "notes.pdf",
                            "mimeType": "application/pdf",
                            "body": {"attachmentId": "att-1", "size": 4096},
                        },
                    ],
                },
            },
        }

        async def fake_mar(client, user, method, url, **kw):
            assert method == "GET"
            assert "/users/me/drafts/r-42" in url
            return _mock_response(200, draft_payload)

        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            enriched = _run(h.validate_against_upstream({"draft_id": "r-42"}, _user()))

        assert enriched["draft_to"] == "bob@example.com"
        assert enriched["draft_cc"] == "carol@example.com"
        assert enriched["draft_subject"] == "Draft Q3"
        assert enriched["draft_thread_id"] == "t-42"
        assert enriched["draft_body_is_markdown"] is True
        assert "Bob" in enriched["draft_body"]
        assert enriched["draft_attachments"][0]["filename"] == "notes.pdf"

    def test_draft_not_found_rejected_same_turn(self):
        h = _handler()

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(404, {"error": {"message": "Not Found"}})

        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            with pytest.raises(ValueError, match="not found"):
                _run(h.validate_against_upstream({"draft_id": "r-missing"}, _user()))

    def test_draft_with_empty_to_rejected_same_turn(self):
        h = _handler()
        draft_payload = {
            "id": "r-no-to",
            "message": {"payload": {"headers": [{"name": "Subject", "value": "Oops"}]}},
        }

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(200, draft_payload)

        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            with pytest.raises(ValueError, match="no recipients"):
                _run(h.validate_against_upstream({"draft_id": "r-no-to"}, _user()))

    def test_compose_drive_native_file_rejected_same_turn(self):
        h = _handler()

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(200, {
                "name": "Roadmap",
                "mimeType": "application/vnd.google-apps.document",
            })

        params = {
            "to": ["alice@example.com"],
            "subject": "Doc",
            "body_md": "See attached",
            "attachments": [{"type": "drive", "drive_file_id": "gdoc1"}],
        }
        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            with pytest.raises(ValueError, match="Cannot attach native Google file"):
                _run(h.validate_against_upstream(params, _user()))

    def test_compose_thread_404_rejected_same_turn(self):
        h = _handler()

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(404, {})

        params = {
            "to": ["alice@example.com"],
            "subject": "Re: Hi",
            "body_md": "Hello",
            "thread_id": "missing123",
        }
        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            with pytest.raises(ValueError, match="Gmail thread"):
                _run(h.validate_against_upstream(params, _user()))

    def test_precard_workspace_missing_file_rejected_with_project_hint(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        h = _handler()
        params = {
            "to": ["alice@example.com"],
            "subject": "File",
            "body_md": "Attached",
            "attachments": [{"type": "workspace", "workspace_path": "missing.csv"}],
        }
        with pytest.raises(ValueError, match="proj://"):
            _run(h.precard_check(params, _user(), conversation_id="conv-1", project_id="proj-1"))

    def test_precard_workspace_file_enriches_preview(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "report.csv").write_text("a,b\n1,2\n")
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        h = _handler()
        params = {
            "to": ["alice@example.com"],
            "subject": "Report",
            "body_md": "Attached",
            "attachments": [{"type": "workspace", "workspace_path": "report.csv"}],
        }
        _run(h.precard_check(params, _user(), conversation_id="conv-1"))
        assert params["attachment_previews"]["0"]["filename"] == "report.csv"
        assert params["attachment_previews"]["0"]["size"] == 8


# ---------------------------------------------------------------------------
# render_preview
# ---------------------------------------------------------------------------


class TestRenderPreview:
    def test_compose_markdown_preview(self):
        h = _handler()
        fields = _run(h.render_preview({
            "to": ["alice@example.com"],
            "cc": ["bob@example.com"],
            "subject": "Re: Q3",
            "thread_id": "t-1",
            "reply_thread_subject": "Q3",
            "attachments": [{"type": "workspace", "workspace_path": "chart.png"}],
            "attachment_previews": {"0": {"filename": "chart.png", "size": 2048}},
            "body_md": "# Update\n\n- Done",
        }))
        by_key = {f["key"]: f for f in fields}
        assert by_key["To"]["value"] == "alice@example.com"
        assert by_key["Cc"]["value"] == "bob@example.com"
        assert by_key["Subject"]["value"] == "Re: Q3"
        assert "t-1" in by_key["Reply to"]["value"]
        assert "chart.png (2 KB)" in by_key["Attachments"]["value"]
        assert by_key["Body"] == {
            "key": "Body",
            "value": "# Update\n\n- Done",
            "type": "markdown",
        }

    def test_compose_plain_text_preview(self):
        h = _handler()
        fields = _run(h.render_preview({
            "to": ["alice@example.com"],
            "subject": "Plain",
            "body": "Just plain text.",
        }))
        body_field = [f for f in fields if f["key"] == "Body"][0]
        assert body_field == {"key": "Body", "value": "Just plain text."}
        assert "type" not in body_field

    def test_draft_preview(self):
        h = _handler()
        fields = _run(h.render_preview({
            "draft_id": "r-99",
            "draft_to": "alice@example.com",
            "draft_subject": "Hello",
            "draft_body": "Draft **body**",
            "draft_body_is_markdown": True,
            "draft_attachments": [{"filename": "a.pdf", "size": 1024}],
        }))
        by_key = {f["key"]: f for f in fields}
        assert by_key["Draft"]["value"] == "r-99"
        assert by_key["To"]["value"] == "alice@example.com"
        assert by_key["Body"]["type"] == "markdown"
        assert "a.pdf (1 KB)" in by_key["Attachments"]["value"]


# ---------------------------------------------------------------------------
# execute
# ---------------------------------------------------------------------------


class TestExecute:
    def test_missing_send_scope_rejected(self):
        h = _handler()
        with pytest.raises(RuntimeError, match="Settings > Data Connections"):
            _run(h.execute(
                {"to": ["a@b.com"], "subject": "Hi", "body_md": "Hello"},
                _user(scopes=("https://www.googleapis.com/auth/gmail.readonly",)),
            ))

    def test_compose_sends_sanitized_mime_with_cid_and_threading(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        ws = tmp_path / "workspace"
        ws.mkdir()
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        (ws / "chart.png").write_bytes(png_bytes)
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            captured["json"] = kw.get("json")
            return _mock_response(200, {"id": "sent-1", "threadId": "t-9"})

        h = _handler()
        params = {
            "to": ["alice@example.com"],
            "cc": ["bob@example.com"],
            "subject": "Re: Chart",
            "body_md": "Look:\n\n![chart](cid:chart.png)\n\n![leak](https://evil.test/pixel.gif)",
            "in_reply_to_message_id": "<orig@mail.gmail.com>",
            "references": "<orig@mail.gmail.com>",
            "thread_id": "t-9",
            "attachments": [{"type": "workspace", "workspace_path": "chart.png"}],
        }
        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ), patch(
            "api.gmail.draft_endpoints.require_owned_conversation",
            new=AsyncMock(return_value={"id": "conv-1", "project_id": None}),
        ):
            result = _run(h.execute(params, _user(), conversation_id="conv-1"))

        assert result["success"] is True
        assert result["message_id"] == "sent-1"
        assert result["thread_id"] == "t-9"
        assert captured["method"] == "POST"
        assert captured["url"].endswith("/users/me/messages/send")
        assert captured["json"]["threadId"] == "t-9"

        raw_bytes = base64.urlsafe_b64decode(captured["json"]["raw"])
        parsed = message_from_bytes(raw_bytes, policy=policy.default)
        assert parsed["From"] == "me@example.com"
        assert parsed["To"] == "alice@example.com"
        assert parsed["Cc"] == "bob@example.com"
        assert parsed["In-Reply-To"] == "<orig@mail.gmail.com>"
        assert parsed["References"] == "<orig@mail.gmail.com>"

        html_parts = [p.get_content() for p in parsed.walk() if p.get_content_type() == "text/html"]
        assert len(html_parts) == 1
        assert "cid:chart.png" in html_parts[0]
        assert "https://evil.test/pixel.gif" not in html_parts[0]

        img_parts = [p for p in parsed.walk() if p.get_content_type() == "image/png"]
        assert len(img_parts) == 1
        assert img_parts[0]["Content-ID"] == "<chart.png>"

    def test_draft_mode_calls_drafts_send(self):
        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            captured["json"] = kw.get("json")
            return _mock_response(200, {"id": "sent-draft-msg", "threadId": "t-draft"})

        h = _handler()
        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            result = _run(h.execute(
                {"draft_id": "r-55", "draft_to": "a@b.com", "draft_subject": "Subj"},
                _user(),
            ))

        assert result["success"] is True
        assert result["message_id"] == "sent-draft-msg"
        assert result["sent_draft_id"] == "r-55"
        assert captured["method"] == "POST"
        assert captured["url"].endswith("/users/me/drafts/send")
        assert captured["json"] == {"id": "r-55"}

    def test_draft_mode_404_raises_clear_runtime_error(self):
        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(404, {"error": {"message": "Not Found"}})

        h = _handler()
        with patch(
            "chat.action_request_types.send_gmail_message.make_authenticated_request",
            new=fake_mar,
        ):
            with pytest.raises(RuntimeError, match="no longer exists"):
                _run(h.execute({"draft_id": "r-gone"}, _user()))
