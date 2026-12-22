"""Tests for the video_render* tool handlers, their gate, and where the tools
and system:video are offered (chat/gemini_api/tool_handlers/video.py)."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import chat.video_renders as vr
import config.feature_gates as fg
from chat.gemini_api.tool_dispatch import ToolContext, _dispatch_tool_call, _get_connected_services
from chat.gemini_api.tool_handlers import video as handlers
from chat.llm.run_profiles import PUBLIC_SYSTEM_SKILLS, RUN_PROFILES, resolve_run_profile
from chat.llm.tool_registry import TOOL_REGISTRY

PNG = b"\x89PNG\r\n\x1a\nfake"
TOOLS = ["video_render", "video_render_status", "video_render_cancel"]
EMAIL = "ada@example.com"


def _run(coro):
    return asyncio.run(coro)


def _dispatch(tool, arguments):
    return _run(_dispatch_tool_call(
        None, FakeProvider(), {"id": 7, "email": EMAIL}, "conv-1", "UTC", "tool_call",
        {"tool_name": tool, "arguments": arguments}, model="claude-x",
    ))


class FakeProvider:
    def __init__(self):
        self.uploads = []

    async def upload_file(self, file_path, mime_type, display_name="", model=""):
        self.uploads.append((file_path, Path(file_path).read_bytes(), mime_type, display_name))
        return {"ok": True}

    def make_file_part(self, ref):
        return ("part", ref)


@pytest.fixture(autouse=True)
def gates_file(tmp_path, monkeypatch):
    monkeypatch.setattr(fg, "FEATURE_GATES_FILE", tmp_path / "feature_gates.json")
    fg.set_feature_enabled(fg.FEATURE_VIDEO_RENDERING, True)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A conversation workspace with a page, and a manager whose jobs end at
    once by writing their output (``manager.outcome`` overrides that)."""
    root = tmp_path / "ws"
    (root / "videos" / "intro").mkdir(parents=True)
    (root / "videos" / "intro" / "index.html").write_text("<html>")

    async def workspace_dir(conversation_id):
        return root

    manager = vr.VideoRenderManager()
    manager.outcome = None

    async def execute(job):
        if manager.outcome is not None:
            return await manager.outcome(job)
        (root / job.spec.output).write_bytes(PNG if job.spec.mode == "preview" else b"video")
        return vr._done_outcome(job, {"frames": 30, "duration": 2})

    monkeypatch.setattr(manager, "_execute", execute)
    monkeypatch.setattr(vr, "instance_key", lambda: "9200")
    monkeypatch.setattr(handlers, "video_renders", manager)
    monkeypatch.setattr(handlers, "conversation_workspace_dir", workspace_dir)
    return SimpleNamespace(root=root, manager=manager)


def _ctx(**kw):
    return ToolContext(**{
        "app": None, "provider": FakeProvider(), "timezone": "UTC", "model": "claude-x",
        "user": {"id": 7, "email": EMAIL, "api_key": ""}, "conversation_id": "conv-1", **kw,
    })


def _render(ctx=None, **args):
    args = {"path": "videos/intro/index.html", "duration": 2, **args}
    text, parts = _run(handlers.handle_video_render(ctx or _ctx(), args))
    return json.loads(text), parts


class TestRender:
    def test_finished_render(self, ws):
        body, parts = _render()
        assert body["status"] == "done" and body["output"] == "videos/intro.mp4"
        assert "[intro.mp4](videos/intro.mp4)" in body["note"] and "image syntax" in body["note"]
        assert parts == []

    def test_autoproject_run_is_told_to_copy_it(self, ws):
        body, _ = _render(_ctx(autoproject_id="ap"))
        assert "copy_file" in body["note"] and "(autoproject://videos/intro.mp4)" in body["note"]

    def test_defaults_and_string_numbers(self, ws):
        _render(duration="2.5", fps="24", frames="x")
        spec = next(iter(ws.manager._jobs.values())).spec
        assert (spec.width, spec.height, spec.fps, spec.duration) == (1920, 1080, 24, 2.5)

    @pytest.mark.parametrize("args", [
        {"duration": None}, {"duration": "long"}, {"duration": True}, {"fps": 29.97},
        {"width": 1921}, {"mode": "gif"}, {"mode": "preview", "frames": 99},
    ])
    def test_bad_arguments(self, ws, args):
        assert _render(**args)[0]["error"] == "invalid_arguments"
        assert ws.manager._jobs == {}

    def test_long_render_returns_running_then_status(self, ws, monkeypatch):
        monkeypatch.setattr(handlers, "RENDER_WAIT_SECONDS", 0.01)

        async def body():
            release = asyncio.Event()

            async def outcome(job):
                await release.wait()
                return vr._failure("page_error", "boom")
            ws.manager.outcome = outcome
            ctx = _ctx()
            text, _ = await handlers.handle_video_render(
                ctx, {"path": "videos/intro/index.html", "duration": 2})
            started = json.loads(text)
            assert started["status"] == "running" and "progress" in started
            args = {"job_id": started["job_id"], "wait_seconds": 0}
            assert json.loads((await handlers.handle_video_render_status(ctx, args))[0])["status"] == "running"
            # A second render is refused, not queued.
            again = await handlers.handle_video_render(
                ctx, {"path": "videos/intro/index.html", "duration": 2})
            assert json.loads(again[0])["error"] == "render_capacity"
            # Another conversation, or user, does not find it.
            for other in (_ctx(conversation_id="conv-2"), _ctx(user={"id": 8, "email": EMAIL})):
                for handler in (handlers.handle_video_render_status, handlers.handle_video_render_cancel):
                    out = await handler(other, args)
                    assert json.loads(out[0] if isinstance(out, tuple) else out)["error"] == "not_found"
            release.set()
            text, _ = await handlers.handle_video_render_status(ctx, {"job_id": started["job_id"]})
            assert json.loads(text)["error"] == "page_error"
        _run(body())

    def test_stopping_the_run_mid_wait_keeps_the_job(self, ws):
        async def body():
            release = asyncio.Event()

            async def outcome(job):
                await release.wait()
                return vr._failure("x", "x")
            ws.manager.outcome = outcome
            call = asyncio.create_task(handlers.handle_video_render(
                _ctx(), {"path": "videos/intro/index.html", "duration": 2}))
            while not ws.manager._jobs:
                await asyncio.sleep(0.01)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert ws.manager.is_active("conv-1")
            release.set()
            job = next(iter(ws.manager._jobs.values()))
            assert await ws.manager.wait(job, 5)
        _run(body())

    def test_cancel(self, ws):
        async def body():
            async def outcome(job):
                await job.stop_requested.wait()
                return ws.manager._stopped_outcome(job)
            ws.manager.outcome = outcome
            job = ws.manager.start(
                user_id=7, conversation_id="conv-1", project_id=None, workspace_dir=ws.root,
                spec=vr.RenderSpec("render", "a.html", "a.mp4", 100, 100, 30, 1, 9),
            )
            out = json.loads(await handlers.handle_video_render_cancel(_ctx(), {"job_id": job.id}))
            assert out["status"] == "cancelled"
        _run(body())

    def test_cancel_of_a_finished_job(self, ws):
        body, _ = _render()
        out = json.loads(_run(handlers.handle_video_render_cancel(_ctx(), {"job_id": body["job_id"]})))
        assert out["status"] == "done" and "already finished" in out["note"]


class TestPreview:
    def test_contact_sheet_is_attached(self, ws):
        ctx = _ctx()
        body, parts = _render(ctx, mode="preview", frames=4)
        assert body["output"] == "videos/intro-preview.png" and "attached" in body["note"]
        assert parts == [("part", {"ok": True})]
        [(path, data, mime, name)] = ctx.provider.uploads
        assert (data, mime, name) == (PNG, "image/png", "intro-preview.png")
        # A private copy outside the workspace, gone afterwards.
        assert not Path(path).is_relative_to(ws.root) and not Path(path).exists()

    @pytest.mark.parametrize("swap", ["link", "not_png"])
    def test_a_swapped_file_is_not_attached(self, ws, tmp_path, swap):
        secret = tmp_path / "secret.png"
        secret.write_bytes(PNG)

        async def outcome(job):
            target = ws.root / job.spec.output
            if swap == "link":
                target.symlink_to(secret)
            else:
                target.write_bytes(b"<svg>")
            return vr.DONE, {"bytes": 3}
        ws.manager.outcome = outcome
        ctx = _ctx()
        body, parts = _render(ctx, mode="preview")
        assert parts == [] and ctx.provider.uploads == []
        assert "could not be attached" in body["note"]

    def test_provider_without_inline_files(self, ws):
        ctx = _ctx()

        async def upload_file(**kw):
            return None
        ctx.provider.upload_file = upload_file
        body, parts = _render(ctx, mode="preview")
        assert body["status"] == "done" and parts == []

    def test_an_asset_is_not_overwritten_but_a_preview_is(self, ws):
        (ws.root / "logo.png").write_bytes(b"logo")
        body, _ = _render(mode="preview", output="logo.png")
        assert body["error"] == "output_exists"
        assert (ws.root / "logo.png").read_bytes() == b"logo"
        for _ in range(2):
            assert _render(mode="preview", output="sheet.png")[0]["status"] == "done"
            assert _render(mode="preview")[0]["output"] == "videos/intro-preview.png"

    def test_an_uploaded_file_with_a_preview_name_is_kept(self, ws):
        uploads = [ws.root / "videos" / n for n in ("intro-preview.png", "intro-preview-2.png")]
        for upload in uploads:
            upload.write_bytes(b"mine")
        # The default name moves on to a free one, and then stays there.
        for _ in range(2):
            assert _render(mode="preview")[0]["output"] == "videos/intro-preview-3.png"
        body, _ = _render(mode="preview", output="videos/intro-preview.png")
        assert body["error"] == "output_exists"
        assert [u.read_bytes() for u in uploads] == [b"mine"] * 2

    def test_cancel_during_the_read_leaves_no_temporary_file(self, ws, tmp_path, monkeypatch):
        import chat.file_storage as file_storage
        temp = tmp_path / "temp"
        temp.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(temp))
        reading, release = threading.Event(), threading.Event()

        def slow_read(root, path):
            reading.set()
            release.wait(10)
            return PNG, "x.png"
        monkeypatch.setattr(file_storage, "read_file_bytes", slow_read)

        async def body():
            call = asyncio.create_task(handlers.handle_video_render(
                _ctx(), {"path": "videos/intro/index.html", "duration": 2, "mode": "preview"}))
            assert await asyncio.to_thread(reading.wait, 10)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            release.set()
        _run(body())  # joins the reading thread
        assert list(temp.iterdir()) == []


class TestPaths:
    @pytest.mark.parametrize("html, mode, expected", [
        ("videos/intro/index.html", "render", "videos/intro.mp4"),
        ("videos/intro/index.html", "preview", "videos/intro-preview.png"),
        ("index.html", "render", "index.mp4"),
        ("a/v1.2.html", "render", "a/v1.2.mp4"),
    ])
    def test_default_output(self, html, mode, expected):
        assert handlers._default_output(html, mode) == expected

    @pytest.mark.parametrize("path", [
        "chat://videos/intro/index.html", "/workspace/videos/intro/index.html",
        "/videos/intro/index.html", "./videos//intro/index.html",
    ])
    def test_accepted_spellings(self, ws, path):
        assert _render(path=path)[0]["output"] == "videos/intro.mp4"

    @pytest.mark.parametrize("path, code", [
        ("../x.html", "invalid_path"), ("videos/../../x.html", "invalid_path"),
        ("", "invalid_path"), (None, "invalid_path"), ("a\x00.html", "invalid_path"),
        ("https://example.com/a.html", "invalid_path"), ("videos", "invalid_path"),
        ("nope.html", "file_not_found"),
    ])
    def test_refused_pages(self, ws, path, code):
        assert _render(path=path)[0]["error"] == code

    def test_symlink_escape(self, ws, tmp_path):
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "x.html").write_text("x")
        (ws.root / "link").symlink_to(tmp_path / "out")
        assert _render(path="link/x.html")[0]["error"] == "invalid_path"
        assert _render(output="link/x.mp4")[0]["error"] == "invalid_path"

    @pytest.mark.parametrize("args", [
        {"path": "x" * 300 + ".html"}, {"output": "x" * 300 + ".mp4"},
        {"output": "x" * 300 + "/a.mp4"},
        # The page exists, but the name derived from it is too long.
        {"path": "y" * 248 + ".html", "mode": "preview"},
        {"path": "proj://\ud83d.html"}, {"output": "\ud83d.txt"},
    ])
    def test_unusable_names_do_not_leak_the_host_path(self, ws, args):
        (ws.root / ("y" * 248 + ".html")).write_text("x")
        text, _ = _dispatch("video_render", {"path": "videos/intro/index.html", "duration": 1, **args})
        assert json.loads(text)["error"] == "invalid_path"
        assert str(ws.root) not in text

    @pytest.mark.parametrize("ctx, path, scheme", [
        ({"project_id": "p"}, "proj://a/index.html", "proj://"),
        ({"project_id": "p"}, "/project/a/index.html", "proj://"),
        ({"autoproject_id": "a"}, "autoproject://a/index.html", "autoproject://"),
        ({"autoproject_id": "a"}, "/autoproject/a/index.html", "autoproject://"),
    ])
    def test_other_file_spaces_point_at_copy_file(self, ws, ctx, path, scheme):
        body, _ = _render(_ctx(**ctx), path=path)
        assert "copy_file" in body["message"] and scheme in body["message"]
        assert "copy_file" in _render(_ctx(**ctx), path="missing.html")[0]["message"]

    @pytest.mark.parametrize("args", [
        {"output": "videos/intro/index.html"}, {"output": "notes.md"}, {"output": "x.png"},
        {"output": "x.mp4", "mode": "preview"}, {"output": "../x.mp4"},
    ])
    def test_refused_outputs(self, ws, args):
        assert _render(**args)[0]["error"] == "invalid_path"
        assert (ws.root / "videos/intro/index.html").read_text() == "<html>"

    def test_output_that_is_a_folder_or_under_a_file(self, ws):
        (ws.root / "d.mp4").mkdir()
        (ws.root / "f").write_text("x")
        assert _render(output="d.mp4")[0]["error"] == "invalid_path"
        assert _render(output="f/x.mp4")[0]["error"] == "invalid_path"

    def test_output_folder_is_created_and_video_replaced(self, ws):
        for _ in range(2):
            assert _render(output="new/dir/x.webm")[0]["status"] == "done"


class TestUntrustedText:
    """The page's text reaches the model through dispatch, whose result log
    encodes it: a lone surrogate must not cost the whole result."""

    @pytest.mark.parametrize("outcome", [
        lambda job: vr._done_outcome(job, {"warnings": ["half an emoji \ud83d", "ok"]}),
        lambda job: vr._error_outcome({"code": "page_\ud83d", "message": "threw \ud83d"}),
    ])
    def test_lone_surrogates(self, ws, outcome):
        async def execute(job):
            (ws.root / job.spec.output).write_bytes(b"video")
            return outcome(job)
        ws.manager.outcome = execute
        text, _ = _dispatch("video_render", {"path": "videos/intro/index.html", "duration": 1})
        body = json.loads(text)
        assert body["job_id"], body
        assert "half an emoji ?" in text or "threw ?" in text


class TestGateAndRunKinds:
    @pytest.mark.parametrize("narrowed", [False, True])
    def test_every_handler_refuses_while_closed(self, ws, narrowed):
        if narrowed:
            fg.set_feature_allowed_users(fg.FEATURE_VIDEO_RENDERING, ["other@example.com"])
        else:
            fg.set_feature_enabled(fg.FEATURE_VIDEO_RENDERING, False)
        assert _render()[0]["error"] == "video_rendering_disabled"
        for handler in (handlers.handle_video_render_status, handlers.handle_video_render_cancel):
            out = _run(handler(_ctx(), {"job_id": "x"}))
            assert "video_rendering_disabled" in (out[0] if isinstance(out, tuple) else out)
        assert ws.manager._jobs == {}

    def test_gate_is_registered(self):
        assert fg.FEATURE_VIDEO_RENDERING in fg.KNOWN_FEATURES
        assert fg.FEATURE_VIDEO_RENDERING in fg.PER_USER_ACCESS_FEATURES
        assert fg.FEATURE_LABELS[fg.FEATURE_VIDEO_RENDERING]["label"]
        fg.FEATURE_GATES_FILE.unlink()
        assert not fg.video_rendering_enabled_for(EMAIL)

    def test_enabling_needs_podman_and_the_image(self, monkeypatch):
        import chat.browser_sessions as bs
        from fastapi import HTTPException

        from chat.routes.admin import FeatureGateUpdate, admin_update_feature_gate
        monkeypatch.setattr(bs, "browser_availability", lambda: (False, "not built"))
        with pytest.raises(HTTPException) as exc:
            _run(admin_update_feature_gate(
                fg.FEATURE_VIDEO_RENDERING, FeatureGateUpdate(enabled=True), user={"id": 1, "email": "a@b"}))
        assert exc.value.detail["error"] == "feature_unavailable"

    def test_profiles(self):
        allowed = {n for n, p in RUN_PROFILES.items() if p.allow_video_rendering}
        assert allowed == set(RUN_PROFILES) - {"inference_api", "user_subagent", "script"}
        assert resolve_run_profile(is_sub_agent=True).allow_video_rendering
        for flag in ("is_inference_api", "is_user_subagent"):
            assert not resolve_run_profile(is_sub_agent=True, **{flag: True}).allow_video_rendering

    def test_allowlists(self):
        for autoproject_run in (False, True):
            assert set(TOOLS) <= TOOL_REGISTRY.public_tool_call_allowlist(autoproject_run=autoproject_run)
        assert not set(TOOLS) & TOOL_REGISTRY.script_tool_call_allowlist()
        assert "system:video" in PUBLIC_SYSTEM_SKILLS

    @pytest.mark.parametrize("flag", ["is_inference_api", "is_user_subagent"])
    @pytest.mark.parametrize("tool", TOOLS)
    def test_headless_runs_are_refused_at_dispatch(self, ws, flag, tool):
        text, _ = _run(_dispatch_tool_call(
            None, None, {"id": 7, "email": EMAIL}, "conv-1", "UTC", "tool_call",
            {"tool_name": tool, "arguments": {"path": "videos/intro/index.html", "duration": 1}},
            **{flag: True},
        ))
        assert "is not available in" in json.loads(text)["error"]
        assert ws.manager._jobs == {}

    @pytest.mark.parametrize("kind", [
        {}, {"project_id": "p"}, {"project_id": "p", "is_public": True}, {"is_routine": True},
        {"autoproject_id": "a"}, {"autoproject_id": "a", "is_public": True}, {"is_sub_agent": True},
    ])
    def test_other_runs_reach_the_handler(self, ws, kind):
        text, _ = _run(_dispatch_tool_call(
            None, None, {"id": 7, "email": EMAIL}, "conv-1", "UTC", "tool_call",
            {"tool_name": "video_render", "arguments": {
                "path": "videos/intro/index.html", "duration": 1, "intent_message": "x"}},
            **kind,
        ))
        assert json.loads(text)["status"] == "done"


class TestPrompts:
    def _services(self, enabled):
        from api.instructions import get_user_connected_services
        fg.set_feature_enabled(fg.FEATURE_VIDEO_RENDERING, enabled)
        return get_user_connected_services({"email": EMAIL})

    @pytest.mark.parametrize("enabled", [False, True])
    def test_private_prompts_follow_the_gate(self, enabled):
        from chat.gemini_api.system_prompt import get_sub_agent_system_prompt, get_system_prompt
        services = self._services(enabled)
        prompts = [
            get_system_prompt("k", connected_services=services),
            get_system_prompt("k", connected_services=services, has_project=True),
            get_system_prompt("k", connected_services=services, is_routine=True),
            get_system_prompt("k", connected_services=services, autoproject_context="## AutoProject\n\nx"),
            get_sub_agent_system_prompt("helper", "k", connected_services=services),
        ]
        for prompt in prompts:
            assert ("`system:video`" in prompt) is enabled
            for name in TOOLS:
                assert (f"`{name}`" in prompt) is enabled

    def test_missing_key_hides_and_none_shows(self):
        from chat.gemini_api.system_prompt import get_system_prompt
        assert "video_render" not in get_system_prompt("k", connected_services={})
        assert "video_render" in get_system_prompt("k", connected_services=None)

    def test_public_services_follow_the_gate(self):
        from api.instructions import get_public_connected_services
        assert get_public_connected_services({"email": EMAIL})["video_rendering"] is True
        fg.set_feature_enabled(fg.FEATURE_VIDEO_RENDERING, False)
        assert get_public_connected_services({"email": EMAIL})["video_rendering"] is False

    def test_headless_runs_never_have_the_skill(self):
        assert _get_connected_services(_ctx())["video_rendering"] is True
        for flag in ("is_inference_api", "is_user_subagent"):
            assert _get_connected_services(_ctx(**{flag: True}))["video_rendering"] is False


class TestSkill:
    def _load(self, connected, **kw):
        from chat.system_skills.loader import load_system_skills
        [skill] = load_system_skills(["system:video"], connected, "http://h", "sk-secret", **kw)
        return skill

    def test_content(self):
        content = self._load(None)["content"]
        for text in ("window.renderFrame", "window.videoReady", "pure function of `t`",
                     "no network", "[Intro video](videos/intro.mp4)", "## Tool reference"):
            assert text in content, text
        assert "{{" not in content and "sk-secret" not in content
        assert "In an AutoProject run" in self._load(None, is_autoproject_run=True)["content"]

    def test_gate_closed_is_a_load_error(self):
        assert "Settings > Features" in self._load({})["error"]


    @pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
    def test_starter_template_first_frame_is_not_blank(self):
        page = re.search(r"```html\n(.*?)```", self._load(None)["content"], re.S)[1]
        sections = [
            {"start": start, "end": end, "rise": body.count('class="rise"')}
            for start, end, body in re.findall(
                r'<section class="scene" data-start="(\d+)" data-end="(\d+)">(.*?)</section>', page, re.S)
        ]
        script = page.partition("<script>")[2].partition("</script>")[0]
        assert "renderFrame" in script
        out = subprocess.run(["node", "-e", f"""
            const els = {{}}, el = () => ({{style: {{}}}});
            const scenes = {json.dumps(sections)}.map(s => {{
              const rise = Array.from({{length: s.rise}}, el);
              return {{style: {{}}, dataset: s, rise, querySelectorAll: () => rise}};
            }});
            globalThis.window = globalThis;
            globalThis.document = {{querySelectorAll: () => scenes,
              getElementById: id => els[id] ??= el()}};
            {{ {script} }}
            const look = t => {{ window.renderFrame(t); return scenes.map(
              s => [+s.style.opacity, ...s.rise.map(r => +r.style.opacity)]); }};
            look(7);
            console.log(JSON.stringify([look(0), look(7)]));
        """], capture_output=True, text=True, check=True).stdout
        at_start, later = json.loads(out)
        assert len(at_start[0]) > 1 and set(at_start[0]) == {1} and at_start[1][0] == 0
        assert later[0][0] == 0 and set(later[1]) == {1}


class TestTeardown:
    """Every path that archives or deletes conversations stops their renders."""

    def test_autoproject_sweep(self, monkeypatch, tmp_path):
        import chat.autoprojects.service as service
        import chat.storage as storage
        monkeypatch.setattr(storage, "CHATS_DIR", tmp_path)
        cid = "11111111-1111-4111-8111-111111111111"
        (tmp_path / cid).mkdir()
        seen = []

        async def cancel(ids, reason="cancelled"):
            seen.append((list(ids), (tmp_path / cid).exists()))
        monkeypatch.setattr(vr.video_renders, "cancel_conversations", cancel)
        _run(service._sweep_conversations(7, [cid]))
        assert seen == [([cid], True)] and not (tmp_path / cid).exists()

    def test_archive_and_project_delete(self, isolated_db, monkeypatch, tmp_path):
        import chat.project_routes as project_routes
        import chat.routes.conversations as conversations
        import chat.storage as storage
        from db import conversation_store, project_store, user_store
        monkeypatch.setattr(storage, "CHATS_DIR", tmp_path / "chats")
        monkeypatch.setattr(storage, "PROJECTS_DIR", tmp_path / "projects")
        seen = []

        async def cancel(ids, reason="cancelled"):
            seen.append(list(ids))
        monkeypatch.setattr(vr.video_renders, "cancel_conversations", cancel)

        async def body():
            user = await user_store.create_user(EMAIL, "Ada", "k")
            project = await project_store.create_project(user["id"], "P")
            archived, kept = (f"{n}2222222-2222-4222-8222-222222222222" for n in "12")
            for cid in (archived, kept):
                await conversation_store.create_conversation(
                    user["id"], cid, datetime.now(timezone.utc), project_id=project["id"])
            await conversations.archive_conversation_endpoint(archived, user=user)
            await project_routes.delete_user_project(project["id"], user=user)
            assert seen == [[archived], [kept]]
        _run(body())
