"""Tests for Slack file download (``slack_download_file``), ``files:read`` scope
tracking, and ``slack_needs_reauth``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException

from plugins.slack import upstream
from plugins.slack.tools import _tool_slack_download_file
from plugins.slack.upstream import (
    MAX_FILE_DOWNLOAD_BYTES,
    SLACK_USER_SCOPES,
    download_private_file,
    get_file_info,
    slack_needs_reauth,
)


def _run(coro):
    return asyncio.run(coro)


def _slack_user(token: str = "xoxp-test-token", user_id: int = 42) -> dict:
    return {
        "id": user_id,
        "email": "test@example.com",
        "service_credentials": {
            "slack": {
                "oauth_blob": {
                    "access_token": token,
                    "scopes": list(SLACK_USER_SCOPES),
                },
            },
        },
    }


def _ctx(user: dict | None = None, conversation_id: str | None = "conv-1", project_id=None):
    return SimpleNamespace(
        user=user if user is not None else _slack_user(),
        conversation_id=conversation_id,
        project_id=project_id,
    )


def _mock_download_client(handler):
    """Build a factory returning an AsyncClient backed by httpx.MockTransport."""
    transport = httpx.MockTransport(handler)
    return lambda: httpx.AsyncClient(transport=transport, follow_redirects=False)


# ---------------------------------------------------------------------------
# Scope tracking & needs_reauth
# ---------------------------------------------------------------------------

class TestSlackScopesAndReauth:
    def test_files_read_in_requested_scopes(self):
        assert "files:read" in SLACK_USER_SCOPES

    def test_needs_reauth_false_when_all_scopes_granted_list(self):
        row = {"oauth_blob": {"access_token": "xoxp-1", "scopes": list(SLACK_USER_SCOPES)}}
        assert slack_needs_reauth(row) is False

    def test_needs_reauth_false_when_all_scopes_granted_csv(self):
        row = {"oauth_blob": {"access_token": "xoxp-1", "scope": ",".join(SLACK_USER_SCOPES)}}
        assert slack_needs_reauth(row) is False

    def test_needs_reauth_true_when_files_read_missing(self):
        without_files = [s for s in SLACK_USER_SCOPES if s != "files:read"]
        row = {"oauth_blob": {"access_token": "xoxp-1", "scopes": without_files}}
        assert slack_needs_reauth(row) is True

    def test_needs_reauth_true_for_legacy_blob_without_scopes(self):
        assert slack_needs_reauth({"oauth_blob": {"access_token": "xoxp-1"}}) is True
        assert slack_needs_reauth({"oauth_blob": {}}) is True
        assert slack_needs_reauth({}) is True

    def test_oauth_callback_persists_granted_scopes(self):
        from plugins.slack.oauth import auth_slack_callback

        captured = {}

        async def fake_upsert(user_id, service, oauth_blob):
            captured["user_id"] = user_id
            captured["service"] = service
            captured["oauth_blob"] = oauth_blob

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/oauth.v2.access":
                return httpx.Response(200, json={
                    "ok": True,
                    "authed_user": {
                        "id": "U999",
                        "access_token": "xoxp-new",
                        "scope": ",".join(SLACK_USER_SCOPES),
                    },
                    "team": {"name": "Acme"},
                })
            if request.url.path == "/api/auth.test":
                return httpx.Response(200, json={
                    "ok": True,
                    "user_id": "U999",
                    "team_id": "T123",
                })
            raise AssertionError(f"Unexpected URL: {request.url}")

        fake_request = SimpleNamespace(
            cookies={"quest_session": "signed-cookie"},
            headers={},
            url=httpx.URL("http://localhost:9000/auth/slack/callback"),
        )
        fake_user = {"id": 7, "email": "alice@example.com"}

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient(transport=transport)

        with patch("plugins.slack.oauth.get_user_from_cookie", AsyncMock(return_value=fake_user)), \
                patch("plugins.slack.oauth.verify_oauth_state", return_value={"popup": False}), \
                patch("plugins.slack.oauth.oauth_base_url", return_value="http://localhost:9000"), \
                patch("plugins.slack.oauth.load_slack_client_config", return_value={"client_id": "cid", "client_secret": "csec"}), \
                patch("plugins.slack.oauth.httpx.AsyncClient", return_value=real_client), \
                patch("plugins.slack.oauth.upsert_credential", fake_upsert), \
                patch("chat.gemini_api.invalidate_user_sessions"):
            resp = _run(auth_slack_callback(fake_request, code="code-1", state="st-1"))

        assert resp.status_code == 303
        blob = captured["oauth_blob"]
        assert blob["access_token"] == "xoxp-new"
        assert blob["scope"] == ",".join(SLACK_USER_SCOPES)
        assert set(blob["scopes"]) == set(SLACK_USER_SCOPES)
        assert slack_needs_reauth({"oauth_blob": blob}) is False


# ---------------------------------------------------------------------------
# upstream.get_file_info
# ---------------------------------------------------------------------------

class TestGetFileInfo:
    def test_fetches_file_metadata(self):
        proxy = AsyncMock(return_value={"ok": True, "file": {"id": "F123", "name": "doc.pdf"}})
        with patch("plugins.slack.upstream.proxy_slack_request", proxy):
            res = _run(get_file_info("F123", _slack_user()))

        assert res["file"]["id"] == "F123"
        proxy.assert_awaited_once()
        assert proxy.call_args.args[1] == "files.info"
        assert proxy.call_args.args[2] == {"file": "F123"}

    def test_translates_missing_scope_to_reauth_error(self):
        exc = HTTPException(
            status_code=400,
            detail={
                "error": "slack_api_error",
                "message": "missing_scope",
                "details": {"ok": False, "error": "missing_scope", "needed": "files:read"},
            },
        )
        with patch("plugins.slack.upstream.proxy_slack_request", AsyncMock(side_effect=exc)):
            with pytest.raises(HTTPException) as caught:
                _run(get_file_info("F123", _slack_user()))

        assert caught.value.status_code == 403
        assert caught.value.detail["error"] == "missing_scope"
        assert caught.value.detail["needed"] == "files:read"
        assert "re-authorize" in caught.value.detail["message"].lower()


# ---------------------------------------------------------------------------
# upstream.download_private_file
# ---------------------------------------------------------------------------

class TestDownloadPrivateFile:
    def test_direct_pdf_download_preserves_auth_and_writes_atomically(self, tmp_path: Path):
        pdf_bytes = b"%PDF-1.4\nhello world\n%%EOF"
        seen_auth = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_auth.append(request.headers.get("authorization"))
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf", "content-length": str(len(pdf_bytes))},
                content=pdf_bytes,
            )

        dest = tmp_path / "slack-files" / "report.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            res = _run(download_private_file(
                "https://files.slack.com/files-pri/T1-F1/download/report.pdf",
                _slack_user(token="xoxp-secret"),
                dest,
                expected_mimetype="application/pdf",
            ))

        assert seen_auth == ["Bearer xoxp-secret"]
        assert dest.read_bytes() == pdf_bytes
        assert res == {"size_bytes": len(pdf_bytes), "content_type": "application/pdf"}
        # No leftover temp files
        assert [p.name for p in dest.parent.iterdir()] == ["report.pdf"]

    def test_preserves_bearer_token_across_trusted_slack_redirects(self, tmp_path: Path):
        pdf_bytes = b"%PDF-1.7\nredirected\n%%EOF"
        hops = []

        def handler(request: httpx.Request) -> httpx.Response:
            hops.append((str(request.url), request.headers.get("authorization")))
            if request.url.host == "files.slack.com":
                return httpx.Response(
                    302,
                    headers={"location": "https://files-origin.slack.com/obj/123"},
                )
            if request.url.host == "files-origin.slack.com":
                return httpx.Response(
                    302,
                    headers={"location": "https://a.slack-edge.com/cdn/123/report.pdf"},
                )
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=pdf_bytes,
            )

        dest = tmp_path / "report.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            res = _run(download_private_file(
                "https://files.slack.com/files-pri/T1-F1/download/report.pdf",
                _slack_user(token="xoxp-hop"),
                dest,
                expected_mimetype="application/pdf",
            ))

        assert len(hops) == 3
        assert all(auth == "Bearer xoxp-hop" for _, auth in hops)
        assert dest.read_bytes() == pdf_bytes
        assert res["size_bytes"] == len(pdf_bytes)

    @pytest.mark.parametrize("bad_url", [
        "http://files.slack.com/files-pri/T1-F1/report.pdf",
        "https://user:pass@files.slack.com/files-pri/T1-F1/report.pdf",
        "https://evil.example/report.pdf",
        "https://evilslack.com/report.pdf",
        "https://files.slack.com.evil.example/report.pdf",
    ])
    def test_rejects_untrusted_or_insecure_initial_url(self, tmp_path: Path, bad_url: str):
        called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, content=b"nope")

        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(bad_url, _slack_user(), tmp_path / "x.pdf"))

        assert not called
        assert caught.value.status_code == 400

    def test_refuses_redirect_to_external_host_without_leaking_token(self, tmp_path: Path):
        requested_hosts = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_hosts.append(request.url.host)
            return httpx.Response(302, headers={"location": "https://attacker.example/steal"})

        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(
                    "https://files.slack.com/files-pri/T1-F1/download/report.pdf",
                    _slack_user(),
                    tmp_path / "report.pdf",
                ))

        assert requested_hosts == ["files.slack.com"]
        assert caught.value.status_code == 400
        assert caught.value.detail["error"] == "untrusted_download_host"

    @pytest.mark.parametrize("signin_target", [
        "https://acme.slack.com/signin",
        "https://acme.slack.com/?redir=%2Ffiles-pri%2F1",
        "https://files.slack.com/signin",
    ])
    def test_detects_slack_signin_redirect(self, tmp_path: Path, signin_target: str):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": signin_target})

        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(
                    "https://files.slack.com/files-pri/T1-F1/download/report.pdf",
                    _slack_user(),
                    tmp_path / "report.pdf",
                    expected_mimetype="application/pdf",
                ))

        assert caught.value.status_code == 403
        assert caught.value.detail["error"] == "slack_download_auth_failed"
        assert "files:read" in caught.value.detail["message"]

    def test_rejects_html_login_page_for_non_html_file(self, tmp_path: Path):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b"<html><body>Sign in to Slack</body></html>",
            )

        dest = tmp_path / "report.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(
                    "https://files.slack.com/files-pri/T1-F1/download/report.pdf",
                    _slack_user(),
                    dest,
                    expected_mimetype="application/pdf",
                ))

        assert caught.value.status_code == 403
        assert caught.value.detail["error"] == "slack_download_auth_failed"
        assert not dest.exists()

    def test_allows_html_when_file_is_actually_html(self, tmp_path: Path):
        html_bytes = b"<!doctype html><h1>Export</h1>"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=html_bytes,
            )

        dest = tmp_path / "export.html"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)):
            res = _run(download_private_file(
                "https://files.slack.com/files-pri/T1-F1/download/export.html",
                _slack_user(),
                dest,
                expected_mimetype="text/html",
            ))

        assert dest.read_bytes() == html_bytes
        assert res["size_bytes"] == len(html_bytes)

    def test_enforces_max_bytes_via_content_length_and_streaming(self, tmp_path: Path):
        # Case 1: Content-Length exceeds limit
        def handler_cl(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf", "content-length": "999"},
                content=b"x" * 999,
            )

        dest = tmp_path / "big1.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler_cl)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(
                    "https://files.slack.com/files-pri/T1-F1/download/big.pdf",
                    _slack_user(),
                    dest,
                    expected_mimetype="application/pdf",
                    max_bytes=100,
                ))
        assert caught.value.status_code == 413
        assert not dest.exists()

        # Case 2: No Content-Length, streamed body exceeds limit
        class _ChunkedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"a" * 60
                yield b"b" * 60

        def handler_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                stream=_ChunkedStream(),
            )

        dest2 = tmp_path / "big2.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler_stream)):
            with pytest.raises(HTTPException) as caught:
                _run(download_private_file(
                    "https://files.slack.com/files-pri/T1-F1/download/big2.pdf",
                    _slack_user(),
                    dest2,
                    expected_mimetype="application/pdf",
                    max_bytes=100,
                ))
        assert caught.value.status_code == 413
        assert not dest2.exists()
        assert list(tmp_path.iterdir()) == []

    def test_retries_429_and_succeeds(self, tmp_path: Path):
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, headers={"retry-after": "1"})
            return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")

        dest = tmp_path / "retried.pdf"
        with patch.object(upstream, "_new_download_client", _mock_download_client(handler)), \
                patch("plugins.slack.upstream.asyncio.sleep", AsyncMock()) as sleep_mock:
            res = _run(download_private_file(
                "https://files.slack.com/files-pri/T1-F1/download/retried.pdf",
                _slack_user(),
                dest,
                expected_mimetype="application/pdf",
            ))

        assert attempts == 2
        sleep_mock.assert_awaited_once_with(1)
        assert dest.read_bytes() == b"%PDF"
        assert res["size_bytes"] == 4

    def test_requires_slack_token(self, tmp_path: Path):
        unauthed_user = {"id": 1, "email": "x@example.com", "service_credentials": {}}
        with pytest.raises(HTTPException) as caught:
            _run(download_private_file(
                "https://files.slack.com/files-pri/T1-F1/download/a.pdf",
                unauthed_user,
                tmp_path / "a.pdf",
            ))
        assert caught.value.status_code == 401


# ---------------------------------------------------------------------------
# _tool_slack_download_file
# ---------------------------------------------------------------------------

class TestSlackDownloadFileTool:
    def test_rejects_missing_or_invalid_file_id(self):
        for bad in (None, "", "  ", "C1234567890", "https://files.slack.com/a.pdf", "F123/../../etc"):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": bad})))
            assert "file_id is required" in res["error"], bad

    def test_requires_conversation_context(self):
        res = json.loads(_run(_tool_slack_download_file(
            _ctx(conversation_id=None),
            {"file_id": "F0123456789"},
        )))
        assert "conversation workspace" in res["error"]

    def test_downloads_pdf_to_default_slack_files_dir(self, tmp_path: Path):
        pdf_bytes = b"%PDF-1.4\nquarterly report\n%%EOF"
        file_meta = {
            "ok": True,
            "file": {
                "id": "F0123456789",
                "name": "Q4 Report.pdf",
                "title": "Q4 Report",
                "mimetype": "application/pdf",
                "filetype": "pdf",
                "size": len(pdf_bytes),
                "mode": "hosted",
                "url_private_download": "https://files.slack.com/files-pri/T1-F0123456789/download/Q4_Report.pdf",
            },
        }

        async def fake_download(url, user, destination, *, expected_mimetype=None, max_bytes=None):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(pdf_bytes)
            return {"size_bytes": len(pdf_bytes), "content_type": "application/pdf"}

        published = []

        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=file_meta)), \
                patch("plugins.slack.upstream.download_private_file", fake_download), \
                patch("chat.gemini_api.tool_handlers.conversation_workspace_dir", AsyncMock(return_value=tmp_path)), \
                patch("chat.gemini_api.tool_handlers._publish_file_list_changed", lambda *a: published.append(a)):
            res = json.loads(_run(_tool_slack_download_file(
                _ctx(project_id="proj-9"),
                {"file_id": "F0123456789"},
            )))

        assert res["status"] == "success"
        assert res["file_id"] == "F0123456789"
        assert res["path"] == "slack-files/Q4 Report.pdf"
        assert res["filename"] == "Q4 Report.pdf"
        assert res["size_bytes"] == len(pdf_bytes)
        assert res["content_type"] == "application/pdf"
        assert (tmp_path / "slack-files" / "Q4 Report.pdf").read_bytes() == pdf_bytes
        assert published == [(42, "conversation", "conv-1", "proj-9")]

    def test_path_override_file_and_directory_modes(self, tmp_path: Path):
        (tmp_path / "existing_dir").mkdir()
        file_meta = {
            "ok": True,
            "file": {
                "id": "F111",
                "name": "invoice.pdf",
                "mimetype": "application/pdf",
                "size": 10,
                "url_private_download": "https://files.slack.com/files-pri/T1-F111/download/invoice.pdf",
            },
        }

        async def fake_download(url, user, destination, **kwargs):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"0123456789")
            return {"size_bytes": 10, "content_type": "application/pdf"}

        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=file_meta)), \
                patch("plugins.slack.upstream.download_private_file", fake_download), \
                patch("chat.gemini_api.tool_handlers.conversation_workspace_dir", AsyncMock(return_value=tmp_path)), \
                patch("chat.gemini_api.tool_handlers._publish_file_list_changed"):
            # Explicit file path
            r1 = json.loads(_run(_tool_slack_download_file(
                _ctx(), {"file_id": "F111", "path": "docs/renamed.pdf"},
            )))
            # Trailing slash directory
            r2 = json.loads(_run(_tool_slack_download_file(
                _ctx(), {"file_id": "F111", "path": "subdir/"},
            )))
            # Existing directory without trailing slash
            r3 = json.loads(_run(_tool_slack_download_file(
                _ctx(), {"file_id": "F111", "path": "existing_dir"},
            )))

        assert r1["path"] == "docs/renamed.pdf"
        assert r2["path"] == "subdir/invoice.pdf"
        assert r3["path"] == "existing_dir/invoice.pdf"

    def test_rejects_path_traversal_absolute_and_symlink_escape(self, tmp_path: Path):
        outside = tmp_path.parent / "outside_target"
        outside.mkdir(exist_ok=True)
        escape_link = tmp_path / "escape"
        escape_link.symlink_to(outside)

        file_meta = {
            "ok": True,
            "file": {
                "id": "F111",
                "name": "doc.pdf",
                "mimetype": "application/pdf",
                "size": 10,
                "url_private_download": "https://files.slack.com/files-pri/T1-F111/download/doc.pdf",
            },
        }
        download_mock = AsyncMock()
        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=file_meta)), \
                patch("plugins.slack.upstream.download_private_file", download_mock), \
                patch("chat.gemini_api.tool_handlers.conversation_workspace_dir", AsyncMock(return_value=tmp_path)):
            for bad_path in ("/etc/passwd", "../escape.pdf", "sub/../../escape.pdf", "escape/pwn.pdf"):
                res = json.loads(_run(_tool_slack_download_file(
                    _ctx(), {"file_id": "F111", "path": bad_path},
                )))
                assert "Invalid path" in res["error"], bad_path

        download_mock.assert_not_awaited()

    def test_rejects_deleted_tombstone_and_external_files(self, tmp_path: Path):
        tombstone = {"ok": True, "file": {"id": "F222", "mode": "tombstone"}}
        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=tombstone)):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": "F222"})))
        assert res["error"] == "file_deleted"

        external = {
            "ok": True,
            "file": {
                "id": "F333",
                "mode": "external",
                "external_type": "gdrive",
                "external_url": "https://drive.google.com/file/d/abc/view",
            },
        }
        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=external)):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": "F333"})))
        assert res["error"] == "external_file_not_hosted_by_slack"
        assert res["external_type"] == "gdrive"
        assert res["external_url"] == "https://drive.google.com/file/d/abc/view"

    def test_rejects_oversized_file_before_downloading(self, tmp_path: Path):
        huge = {
            "ok": True,
            "file": {
                "id": "F444",
                "name": "huge.pdf",
                "size": MAX_FILE_DOWNLOAD_BYTES + 1,
                "url_private_download": "https://files.slack.com/files-pri/T1-F444/download/huge.pdf",
            },
        }
        download_mock = AsyncMock()
        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=huge)), \
                patch("plugins.slack.upstream.download_private_file", download_mock):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": "F444"})))
        assert res["error"] == "file_too_large"
        download_mock.assert_not_awaited()

    def test_falls_back_to_url_private_and_sanitizes_filename(self, tmp_path: Path):
        file_meta = {
            "ok": True,
            "file": {
                "id": "F555",
                "name": "../../.hidden\x00file.pdf",
                "title": "Clean Title",
                "mimetype": "application/pdf",
                "size": 5,
                "url_private": "https://files.slack.com/files-pri/T1-F555/snippet.pdf",
            },
        }
        seen_url = []

        async def fake_download(url, user, destination, **kwargs):
            seen_url.append(url)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"hello")
            return {"size_bytes": 5, "content_type": "application/pdf"}

        with patch("plugins.slack.upstream.get_file_info", AsyncMock(return_value=file_meta)), \
                patch("plugins.slack.upstream.download_private_file", fake_download), \
                patch("chat.gemini_api.tool_handlers.conversation_workspace_dir", AsyncMock(return_value=tmp_path)), \
                patch("chat.gemini_api.tool_handlers._publish_file_list_changed"):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": "F555"})))

        assert res["status"] == "success"
        assert seen_url == ["https://files.slack.com/files-pri/T1-F555/snippet.pdf"]
        assert ".." not in Path(res["path"]).parts
        assert "/" not in res["filename"]
        assert "\x00" not in res["path"]
        assert res["path"].startswith("slack-files/")

    def test_surfaces_missing_scope_error(self):
        exc = HTTPException(
            status_code=403,
            detail={
                "error": "missing_scope",
                "needed": "files:read",
                "message": "Your Slack connection is missing the 'files:read' scope.",
            },
        )
        with patch("plugins.slack.upstream.get_file_info", AsyncMock(side_effect=exc)):
            res = json.loads(_run(_tool_slack_download_file(_ctx(), {"file_id": "F666"})))

        assert res["error"] == "missing_scope"
        assert res["needed"] == "files:read"
