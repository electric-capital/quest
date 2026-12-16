"""Tests for Gmail draft lifecycle, async inbox triage/archive, authed_get
drafts allow-list, and save_gmail_attachment.
"""

from __future__ import annotations

import asyncio
import base64
import json
from email import message_from_bytes, policy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import api.gmail.draft_endpoints as de
import chat.gemini_api.tool_handlers.gmail_labels as gl
import chat.gemini_api.tool_handlers.gmail_simple as gs


def _run(coro):
    return asyncio.run(coro)


_USER = {
    "id": 42,
    "email": "alice@example.com",
    "google_services_oauth": {"access_token": "ya29.test"},
}


def _mock_response(status_code: int, json_body: dict | None = None, text: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_success = 200 <= status_code < 300
    resp.text = text
    resp.json.return_value = json_body if json_body is not None else {}
    return resp


# ---------------------------------------------------------------------------
# authed_get & batch allow-list for Gmail drafts
# ---------------------------------------------------------------------------


class TestGmailDraftsAllowList:
    def test_authed_get_allows_drafts_list_and_get(self):
        from chat.gemini_api.authed_get import _SERVICE_REGISTRY

        patterns = _SERVICE_REGISTRY["gmail.googleapis.com"]["_allowed_endpoints"]
        assert any(p.match("/gmail/v1/users/me/drafts") for p in patterns)
        assert any(p.match("/gmail/v1/users/me/drafts/r-123456") for p in patterns)
        # Sub-paths and unallow-listed resources must NOT match
        assert not any(p.match("/gmail/v1/users/me/drafts/r-123/send") for p in patterns)
        assert not any(p.match("/gmail/v1/users/me/settings/vacation") for p in patterns)

    def test_batch_allows_draft_gets_and_rejects_delete(self):
        from api.gmail.helpers import parse_and_validate_batch

        ok_body = (
            "--b1\r\nContent-Type: application/http\r\n\r\n"
            "GET /gmail/v1/users/me/drafts/r-123 HTTP/1.1\r\n"
            "--b1--\r\n"
        )
        parse_and_validate_batch(ok_body, "multipart/mixed; boundary=b1")

        bad_body = (
            "--b1\r\nContent-Type: application/http\r\n\r\n"
            "DELETE /gmail/v1/users/me/drafts/r-123 HTTP/1.1\r\n"
            "--b1--\r\n"
        )
        with pytest.raises(HTTPException) as exc:
            parse_and_validate_batch(bad_body, "multipart/mixed; boundary=b1")
        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "unsupported_method"


# ---------------------------------------------------------------------------
# Draft update & delete endpoints + tool handlers
# ---------------------------------------------------------------------------


class TestDraftUpdateAndDelete:
    def test_update_draft_puts_sanitized_mime(self):
        from api.gmail.models import CreateDraftRequest

        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            captured["json"] = kw.get("json")
            return _mock_response(200, {
                "id": "r-10",
                "message": {"id": "m-10", "threadId": "t-10", "labelIds": ["DRAFT"]},
            })

        req = CreateDraftRequest(
            to="bob@example.com",
            subject="Revised",
            body_md="Updated **body** ![](https://evil.test/x.gif)",
            thread_id="t-10",
        )
        with patch.object(de, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(de, "make_authenticated_request", new=fake_mar):
            res = _run(de.update_draft("r-10", req, user=_USER))

        assert res["id"] == "r-10"
        assert captured["method"] == "PUT"
        assert captured["url"].endswith("/users/me/drafts/r-10")
        assert captured["json"]["id"] == "r-10"
        assert captured["json"]["message"]["threadId"] == "t-10"
        raw = base64.urlsafe_b64decode(captured["json"]["message"]["raw"])
        parsed = message_from_bytes(raw, policy=policy.default)
        assert parsed["Subject"] == "Revised"
        html_part = [p.get_content() for p in parsed.walk() if p.get_content_type() == "text/html"][0]
        assert "<strong>body</strong>" in html_part
        assert "evil.test" not in html_part

    def test_update_draft_404_raises_draft_not_found(self):
        from api.gmail.models import CreateDraftRequest

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(404, text="not found")

        req = CreateDraftRequest(to="bob@example.com", subject="S", body_md="B")
        with patch.object(de, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(de, "make_authenticated_request", new=fake_mar):
            with pytest.raises(HTTPException) as exc:
                _run(de.update_draft("r-missing", req, user=_USER))
        assert exc.value.status_code == 404
        assert exc.value.detail["error"] == "draft_not_found"

    def test_delete_draft_deletes_via_async_httpx(self):
        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            return _mock_response(204)

        with patch.object(de, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(de, "make_authenticated_request", new=fake_mar):
            res = _run(de.delete_draft("r-10", user=_USER))

        assert res["status"] == "success"
        assert res["deleted_draft_id"] == "r-10"
        assert captured["method"] == "DELETE"
        assert captured["url"].endswith("/users/me/drafts/r-10")

    def test_handle_update_gmail_draft_injects_conversation_id_and_rejects_unknown(self):
        upd = AsyncMock(return_value={"id": "r-1"})
        with patch("api.gmail.update_draft", upd):
            res = json.loads(_run(gs._handle_update_gmail_draft(
                _USER, "conv-real",
                {
                    "draft_id": "r-1",
                    "to": "bob@example.com",
                    "subject": "Subj",
                    "body_md": "Hi",
                    "conversation_id": "spoofed",
                },
            )))
        assert res["id"] == "r-1"
        assert upd.call_args.args[0] == "r-1"
        assert upd.call_args.args[1].conversation_id == "conv-real"

        bad = json.loads(_run(gs._handle_update_gmail_draft(
            _USER, "conv-real",
            {"draft_id": "r-1", "to": "b@c.com", "subject": "S", "bogus": 1},
        )))
        assert "Unknown draft parameter" in bad["error"]

    def test_handle_delete_gmail_draft_validates_id(self):
        bad = json.loads(_run(gs._handle_delete_gmail_draft(_USER, "   ")))
        assert "draft_id is required" in bad["error"]


# ---------------------------------------------------------------------------
# Async gmail_labels: batch archive, unarchive, triage, modify_gmail_labels
# ---------------------------------------------------------------------------


class TestAsyncGmailLabelsAndTriage:
    def setup_method(self):
        gl._quest_archived_label_cache.clear()

    def test_batch_archive_multiple_messages_with_add_labels(self):
        calls = []

        async def fake_mar(client, user, method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if method == "GET" and url.endswith("/users/me/labels"):
                return _mock_response(200, {
                    "labels": [
                        {"id": "L_PARENT", "name": "[Quest]"},
                        {"id": "L_ARCH", "name": "[Quest]/archived"},
                        {"id": "L_REC", "name": "[Quest]/receipts"},
                    ],
                })
            if method == "POST" and url.endswith("/users/me/messages/batchModify"):
                return _mock_response(204)
            raise AssertionError(f"Unexpected call: {method} {url}")

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar), \
             patch.object(gl, "_get_fresh_configured_gmail_labels", new=AsyncMock(return_value=["receipts"])):
            res = json.loads(_run(gl._handle_archive_gmail_message(
                _USER, message_ids=["m1", "m2", "m1"], add_labels=["Receipts"],
            )))

        assert res["status"] == "success"
        assert res["archived_count"] == 2
        assert res["message_ids"] == ["m1", "m2"]
        assert res["added_labels"] == ["[Quest]/receipts"]
        batch_call = [c for c in calls if c[1].endswith("/batchModify")][0]
        assert batch_call[2] == {
            "ids": ["m1", "m2"],
            "addLabelIds": ["L_ARCH", "L_REC"],
            "removeLabelIds": ["INBOX"],
        }

    def test_archive_single_message_id_backward_compat_and_stale_cache_retry(self):
        gl._quest_archived_label_cache[_USER["email"]] = "STALE_ID"
        batch_attempts = []

        async def fake_mar(client, user, method, url, **kw):
            if method == "POST" and url.endswith("/batchModify"):
                batch_attempts.append(kw["json"])
                if len(batch_attempts) == 1:
                    return _mock_response(400, text="Invalid label: STALE_ID")
                return _mock_response(204)
            if method == "GET" and url.endswith("/users/me/labels"):
                return _mock_response(200, {
                    "labels": [
                        {"id": "L_PARENT", "name": "[Quest]"},
                        {"id": "L_FRESH", "name": "[Quest]/archived"},
                    ],
                })
            raise AssertionError(f"Unexpected call: {method} {url}")

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gl._handle_archive_gmail_message(_USER, "m-single")))

        assert res["status"] == "success"
        assert res["message_id"] == "m-single"
        assert res["archived_count"] == 1
        assert len(batch_attempts) == 2
        assert batch_attempts[0]["addLabelIds"] == ["STALE_ID"]
        assert batch_attempts[1]["addLabelIds"] == ["L_FRESH"]
        assert gl._quest_archived_label_cache[_USER["email"]] == "L_FRESH"

    def test_archive_rejects_both_message_id_and_message_ids(self):
        res = json.loads(_run(gl._handle_archive_gmail_message(
            _USER, message_id="m1", message_ids=["m2"],
        )))
        assert "not both" in res["error"]

    def test_unarchive_restores_inbox_and_removes_archived_label(self):
        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            if method == "GET" and url.endswith("/users/me/labels"):
                return _mock_response(200, {
                    "labels": [{"id": "L_ARCH", "name": "[Quest]/archived"}],
                })
            if method == "POST" and url.endswith("/batchModify"):
                captured["body"] = kw["json"]
                return _mock_response(204)
            raise AssertionError(f"Unexpected call: {method} {url}")

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gl._handle_unarchive_gmail_message(
                _USER, message_ids=["m1", "m2"],
            )))

        assert res["status"] == "success"
        assert res["unarchived_count"] == 2
        assert res["removed_archived_label"] is True
        assert captured["body"] == {
            "ids": ["m1", "m2"],
            "addLabelIds": ["INBOX"],
            "removeLabelIds": ["L_ARCH"],
        }

    def test_unarchive_does_not_create_missing_archived_label(self):
        calls = []

        async def fake_mar(client, user, method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if method == "GET" and url.endswith("/users/me/labels"):
                return _mock_response(200, {"labels": []})
            if method == "POST" and url.endswith("/batchModify"):
                return _mock_response(204)
            raise AssertionError(f"Unexpected call: {method} {url}")

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gl._handle_unarchive_gmail_message(_USER, message_id="m1")))

        assert res["status"] == "success"
        assert res["removed_archived_label"] is False
        assert not any(c[0] == "POST" and c[1].endswith("/labels") for c in calls)
        batch_call = [c for c in calls if c[1].endswith("/batchModify")][0]
        assert batch_call[2] == {"ids": ["m1"], "addLabelIds": ["INBOX"]}

    def test_triage_read_and_starred_in_one_batch_call(self):
        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["body"] = kw["json"]
            return _mock_response(204)

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gl._handle_triage_gmail_messages(
                _USER, ["m1", "m2"], read=True, starred=True,
            )))

        assert res["status"] == "success"
        assert res["modified_count"] == 2
        assert res["added_system_labels"] == ["STARRED"]
        assert res["removed_system_labels"] == ["UNREAD"]
        assert captured["body"] == {
            "ids": ["m1", "m2"],
            "addLabelIds": ["STARRED"],
            "removeLabelIds": ["UNREAD"],
        }

    def test_triage_unread_and_unstar(self):
        captured = {}

        async def fake_mar(client, user, method, url, **kw):
            captured["body"] = kw["json"]
            return _mock_response(204)

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gl._handle_triage_gmail_messages(
                _USER, ["m1"], read=False, starred=False,
            )))

        assert res["status"] == "success"
        assert captured["body"] == {
            "ids": ["m1"],
            "addLabelIds": ["UNREAD"],
            "removeLabelIds": ["STARRED"],
        }

    def test_triage_validation(self):
        res = json.loads(_run(gl._handle_triage_gmail_messages(_USER, ["m1"])))
        assert "at least one" in res["error"]

        res_type = json.loads(_run(gl._handle_triage_gmail_messages(_USER, ["m1"], read="yes")))
        assert "boolean" in res_type["error"]

        res_cap = json.loads(_run(gl._handle_triage_gmail_messages(
            _USER, [f"m{i}" for i in range(101)], read=True,
        )))
        assert "Too many message IDs" in res_cap["error"]

    def test_modify_gmail_labels_async_keeps_quest_guardrails(self):
        with patch.object(gl, "_get_fresh_configured_gmail_labels", new=AsyncMock(return_value=["receipts"])):
            res = json.loads(_run(gl._handle_modify_gmail_labels(
                _USER, ["m1"], add_labels=["INBOX"], remove_labels=[],
            )))
        assert "not in the user's configured Quest label list" in res["error"]

    def test_modify_gmail_labels_async_creates_and_modifies(self):
        calls = []

        async def fake_mar(client, user, method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if method == "GET" and url.endswith("/users/me/labels"):
                return _mock_response(200, {"labels": [{"id": "L_P", "name": "[Quest]"}]})
            if method == "POST" and url.endswith("/users/me/labels"):
                return _mock_response(200, {"id": "L_NEW", "name": kw["json"]["name"]})
            if method == "POST" and url.endswith("/batchModify"):
                return _mock_response(204)
            raise AssertionError(f"Unexpected call: {method} {url}")

        with patch.object(gl, "get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch.object(gl, "make_authenticated_request", new=fake_mar), \
             patch.object(gl, "_get_fresh_configured_gmail_labels", new=AsyncMock(return_value=["receipts", "todo"])):
            res = json.loads(_run(gl._handle_modify_gmail_labels(
                _USER, ["m1"], add_labels=["receipts"], remove_labels=["todo"],
            )))

        assert res["status"] == "success"
        assert res["added_labels"] == ["[Quest]/receipts"]
        assert res["skipped_remove_labels"] == ["todo"]
        batch_call = [c for c in calls if c[1].endswith("/batchModify")][0]
        assert batch_call[2] == {"ids": ["m1"], "addLabelIds": ["L_NEW"]}


# ---------------------------------------------------------------------------
# save_gmail_attachment
# ---------------------------------------------------------------------------


class TestSaveGmailAttachment:
    def test_saves_to_default_dir_and_publishes_event(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        csv_bytes = b"col1,col2\n1,2\n"
        b64_data = base64.urlsafe_b64encode(csv_bytes).decode()

        async def fake_mar(client, user, method, url, **kw):
            assert "/users/me/messages/m1/attachments/att1" in url
            return _mock_response(200, {"size": len(csv_bytes), "data": b64_data})

        publish_mock = MagicMock()
        with patch("auth.google_credentials.get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch("auth.google_credentials.make_authenticated_request", new=fake_mar), \
             patch("chat.gemini_api.tool_handlers._common._publish_file_list_changed", publish_mock):
            res = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", filename="sales.csv", project_id="proj-9",
            )))

        assert res["status"] == "success"
        assert res["path"] == "gmail-attachments/sales.csv"
        assert res["filename"] == "sales.csv"
        assert res["size_bytes"] == len(csv_bytes)
        assert res["content_type"] == "text/csv"
        assert (ws / "gmail-attachments" / "sales.csv").read_bytes() == csv_bytes
        publish_mock.assert_called_once_with(42, "conversation", "conv-1", "proj-9")

    def test_auto_discovers_filename_from_message_metadata(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        ws = tmp_path / "workspace"
        ws.mkdir()
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        pdf_bytes = b"%PDF-1.4\nhello"
        b64_data = base64.urlsafe_b64encode(pdf_bytes).decode()

        async def fake_mar(client, user, method, url, **kw):
            if url.endswith("/users/me/messages/m1"):
                return _mock_response(200, {
                    "payload": {
                        "parts": [{
                            "filename": "invoice.pdf",
                            "mimeType": "application/pdf",
                            "body": {"attachmentId": "att1", "size": len(pdf_bytes)},
                        }],
                    },
                })
            if "/attachments/att1" in url:
                return _mock_response(200, {"size": len(pdf_bytes), "data": b64_data})
            raise AssertionError(f"Unexpected url: {url}")

        with patch("auth.google_credentials.get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch("auth.google_credentials.make_authenticated_request", new=fake_mar), \
             patch("chat.gemini_api.tool_handlers._common._publish_file_list_changed", MagicMock()):
            res = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", path="downloads/",
            )))

        assert res["status"] == "success"
        assert res["path"] == "downloads/invoice.pdf"
        assert res["content_type"] == "application/pdf"
        assert (ws / "downloads" / "invoice.pdf").read_bytes() == pdf_bytes

    def test_rejects_traversal_and_absolute_paths_before_network(self):
        mar = AsyncMock()
        with patch("auth.google_credentials.make_authenticated_request", mar):
            res_abs = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", path="/tmp/evil.csv",
            )))
            res_dot = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", path="../escape.csv",
            )))
        assert "absolute" in res_abs["error"]
        assert ".." in res_dot["error"]
        mar.assert_not_called()

    def test_rejects_symlink_escape(self, tmp_path, monkeypatch):
        from chat.storage import ChatStorage

        outside = tmp_path / "outside"
        outside.mkdir()
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "link").symlink_to(outside)
        monkeypatch.setattr(ChatStorage, "get_conversation_workspace_root", lambda cid: ws)

        b64_data = base64.urlsafe_b64encode(b"hi").decode()

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(200, {"size": 2, "data": b64_data})

        with patch("auth.google_credentials.get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch("auth.google_credentials.make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", filename="x.txt", path="link/x.txt",
            )))
        assert "outside the conversation workspace" in res["error"]

    def test_rejects_oversized_attachment(self):
        from chat.action_request_types._io_attachments import _ATTACHMENT_MAX_SIZE_BYTES

        async def fake_mar(client, user, method, url, **kw):
            return _mock_response(200, {
                "size": _ATTACHMENT_MAX_SIZE_BYTES + 1,
                "data": "",
            })

        with patch("auth.google_credentials.get_valid_service_credentials", new=AsyncMock(return_value=object())), \
             patch("auth.google_credentials.make_authenticated_request", new=fake_mar):
            res = json.loads(_run(gs._handle_save_gmail_attachment(
                _USER, "conv-1", "m1", "att1", filename="huge.zip",
            )))
        assert "limit" in res["error"]

    def test_requires_conversation_id(self):
        res = json.loads(_run(gs._handle_save_gmail_attachment(
            _USER, None, "m1", "att1", filename="a.csv",
        )))
        assert "requires a conversation workspace" in res["error"]
