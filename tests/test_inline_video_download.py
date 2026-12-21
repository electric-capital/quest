"""``GET .../files/download`` for videos: what the file viewer's ``<video>`` needs.

.mp4 and .webm are served inline with their video MIME type, and Range
requests answer 206 / 416 through the same middlewares ``quest.app`` mounts
(iOS Safari plays nothing else). The three workspace route sets share
``_download()``; the range tests drive all of them.
"""

from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import chat.file_routes as file_routes
from auth.session import ImpersonationAuditMiddleware
from chat.security_headers import SecurityHeadersMiddleware

# Larger than FileResponse's 64 KiB chunk, so a range spans several sends.
BODY = bytes(range(256)) * 1024
SIZE = len(BODY)

PREFIXES = [
    "/app/api/conversations/c1",
    "/app/api/projects/p1",
    "/app/api/autoprojects/a1",
]


@pytest.fixture()
def root(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    for name in ("clip.mp4", "clip.webm", "LOUD.MP4", "clip.mov", "page.html", "pic.svg", "pic.png"):
        (root / name).write_bytes(BODY)
    return root


@pytest.fixture()
def client(root, monkeypatch):
    async def resolve(*_args, **_kwargs):
        return {}, root

    for name in (
        "resolve_owned_workspace",
        "resolve_owned_project_workspace",
        "resolve_autoproject_workspace_for_route",
    ):
        monkeypatch.setattr(file_routes, name, resolve, raising=True)

    app = FastAPI()
    app.add_middleware(ImpersonationAuditMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(file_routes.router)

    async def user():
        return {"id": 1, "email": "a@example.test"}

    app.dependency_overrides[file_routes.get_current_user_cookie_or_apikey_checked] = user
    return TestClient(app)


def _get(client, path, prefix=PREFIXES[0], **headers):
    return client.get(f"{prefix}/files/download", params={"path": path}, headers=headers)


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("name, mime", [
    ("clip.mp4", "video/mp4"),
    ("clip.webm", "video/webm"),
    ("LOUD.MP4", "video/mp4"),
])
def test_video_is_inline_with_its_mime(client, prefix, name, mime):
    r = _get(client, name, prefix)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == mime
    assert r.headers["content-disposition"] == f'inline; filename="{name}"'
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "content-encoding" not in r.headers
    assert r.content == BODY


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("requested, start, end", [
    ("bytes=0-1", 0, 1),  # Safari's opening probe
    ("bytes=1000-150000", 1000, 150000),
    (f"bytes={SIZE - 10}-", SIZE - 10, SIZE - 1),
    ("bytes=-500", SIZE - 500, SIZE - 1),
    (f"bytes=5-{SIZE * 2}", 5, SIZE - 1),
])
def test_range_is_a_206_with_those_bytes(client, prefix, requested, start, end):
    r = _get(client, "clip.mp4", prefix, Range=requested)
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes {start}-{end}/{SIZE}"
    assert r.headers["content-length"] == str(end - start + 1)
    assert r.headers["content-type"] == "video/mp4"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "content-encoding" not in r.headers
    assert r.content == BODY[start:end + 1]


def test_range_past_the_end_is_416(client):
    r = _get(client, "clip.mp4", Range=f"bytes={SIZE}-")
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{SIZE}"


@pytest.mark.parametrize("name, mime, disposition", [
    ("pic.png", "image/png", "inline"),
    ("pic.svg", "application/octet-stream", "attachment"),
    ("page.html", "application/octet-stream", "attachment"),
    ("clip.mov", "application/octet-stream", "attachment"),
])
def test_other_types_are_unchanged(client, name, mime, disposition):
    r = _get(client, name)
    assert r.status_code == 200
    assert r.headers["content-type"] == mime
    assert r.headers["content-disposition"] == f'{disposition}; filename="{name}"'


def test_only_regular_files_inside_the_workspace(client, root, tmp_path):
    (tmp_path / "outside.mp4").write_bytes(b"secret")
    (root / "link.mp4").symlink_to(tmp_path / "outside.mp4")
    os.mkfifo(root / "pipe.mp4")
    (root / "dir.mp4").mkdir()
    for path in ("../outside.mp4", "link.mp4", "pipe.mp4", "dir.mp4"):
        r = _get(client, path, Range="bytes=0-1")
        assert r.status_code == 400, path
        assert b"secret" not in r.content
    assert _get(client, "missing.mp4").status_code == 404
