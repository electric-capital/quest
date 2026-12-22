"""Tests for the video render job manager (chat/video_renders.py).

``podman`` is a fake executable on PATH, so the manager runs against real
processes and pipes: ``run`` executes the scenario of the test as the
"container", ``stop`` / ``rm`` signal it by container name.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap
import time

import pytest

import chat.gemini_api.sandbox_runtime as sandbox_runtime
import chat.gemini_api.sandbox_seccomp as sandbox_seccomp
import chat.video_renders as vr
from chat.gemini_api.tool_handlers import _common
from chat.video_renders import RenderSpec, VideoRenderError, VideoRenderManager

FAKE_PODMAN = '''#!{python} -S
import json, os, signal, sys, time
base = {base!r}
argv = sys.argv[1:]
with open(base + "/log", "a") as f:
    f.write(json.dumps(argv) + "\\n")
verb = next(a for a in argv if a in ("run", "stop", "rm"))
if verb == "run":
    if os.path.exists(base + "/slow_create"):
        time.sleep(0.4)
    name = argv[argv.index("--name") + 1]
    pidfile = base + "/" + name + ".pid"
    job = json.loads(argv[-1])
    workspace = argv[argv.index("-v") + 1].split(":")[0]
    def emit(**event):
        print(json.dumps(event), flush=True)
    def write(data=b"video"):
        with open(os.path.join(workspace, job["output"]), "wb") as f:
            f.write(data)
    def done(**extra):
        emit(event="done", output=job["output"], width=job["width"], height=job["height"],
             frames=30, duration=1.0, bytes=5, warnings=[], **extra)
    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))
    exec(open(base + "/scenario").read())
else:
    pidfile = base + "/" + argv[-1] + ".pid"
    try:
        os.kill(int(open(pidfile).read()), signal.SIGTERM if verb == "stop" else signal.SIGKILL)
    except (OSError, ValueError):
        sys.exit("Error: no such container")
'''

HANG = "emit(event='progress', stage='frames', done=3, total=30); time.sleep(60)"


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "podman"
    (base / "bin").mkdir(parents=True)
    exe = base / "bin" / "podman"
    exe.write_text(FAKE_PODMAN.format(python=sys.executable, base=str(base)))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{base / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(vr, "instance_key", lambda: "9200")
    monkeypatch.setattr(vr, "_KILL_RETRY_SECONDS", 0.5)
    monkeypatch.setattr(sandbox_runtime, "get_sandbox_runtime", lambda: "crun")
    monkeypatch.setattr(sandbox_seccomp, "get_sandbox_seccomp_profile_path", lambda: "/seccomp.json")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    published = []
    monkeypatch.setattr(_common, "_publish_file_list_changed", lambda *a: published.append(a))

    class Env:
        def __init__(self):
            self.base, self.workspace, self.published = base, workspace, published
            self.manager = VideoRenderManager()

        def scenario(self, code):
            (base / "scenario").write_text(textwrap.dedent(code))

        def start(self, user=7, conversation="c1", **spec):
            return self.manager.start(
                user_id=user, conversation_id=conversation, project_id="p1",
                spec=_spec(**spec), workspace_dir=workspace,
            )

        def finish(self, code, **spec):
            """Run one job of the scenario to its end."""
            self.scenario(code)

            async def body():
                job = self.start(**spec)
                assert await self.manager.wait(job, 20)
                await job.task
                return job
            return asyncio.run(body())

        def log(self, verb):
            path = base / "log"
            calls = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
            return [c for c in calls if verb in c]

    return Env()


def _spec(**overrides):
    return RenderSpec(**{
        "mode": "render", "html": "a/index.html", "output": "a.mp4", "width": 1920,
        "height": 1080, "fps": 30, "duration": 1.0, "frames": 9, **overrides,
    })


async def _until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


def _alive(env, job):
    try:
        os.kill(int((env.base / f"{job.container}.pid").read_text()), 0)
    except (OSError, ValueError):
        return False
    return True


class TestArgv:
    def test_exact_argv(self, monkeypatch, env):
        monkeypatch.setattr(vr.os, "cpu_count", lambda: 16)
        spec = _spec(duration=12.5)
        cmd = vr.build_render_podman_cmd("n1", "/ws", "img", "9200", spec)
        assert cmd == [
            "podman", "--runtime", "crun", "run", "--rm", "--timeout=960", "--name", "n1",
            "--label", "quest.video.instance=9200", "--network=none", "--userns=keep-id",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--security-opt=seccomp=/seccomp.json",
            "--memory=4g", "--cpus=4", "--shm-size=512m", "-v", "/ws:/workspace:z",
            "-w", "/workspace", "-e", "HOME=/tmp", "--entrypoint", "python3", "img",
            "-u", "/opt/quest-video/render.py", spec.to_json(),
        ]
        assert json.loads(cmd[-1]) == {
            "mode": "render", "html": "a/index.html", "output": "a.mp4", "width": 1920,
            "height": 1080, "fps": 30, "duration": 12.5, "frames": 9,
        }

    def test_cpus_capped_at_the_host(self, monkeypatch, env):
        monkeypatch.setattr(vr.os, "cpu_count", lambda: 2)
        assert "--cpus=2" in vr.build_render_podman_cmd("n", "/ws", "i", "1", _spec())


class TestLimits:
    @pytest.mark.parametrize("bad", [
        {"width": 14}, {"width": 1922}, {"height": 101}, {"fps": 0}, {"fps": 61},
        {"duration": 0}, {"duration": -1}, {"duration": 121}, {"duration": float("nan")},
        {"duration": 61, "fps": 60}, {"mode": "gif"},
        {"mode": "preview", "frames": 0}, {"mode": "preview", "frames": 17},
    ])
    def test_refused(self, bad):
        with pytest.raises(VideoRenderError) as exc:
            vr.check_limits(_spec(**bad))
        assert exc.value.code == "invalid_arguments"

    @pytest.mark.parametrize("good", [
        {"width": 16, "height": 1920}, {"duration": 120, "fps": 30}, {"duration": 60, "fps": 60},
        # A preview renders a few frames, however long the video.
        {"mode": "preview", "duration": 120, "fps": 60, "frames": 16},
    ])
    def test_accepted(self, good):
        vr.check_limits(_spec(**good))


class TestOutcomes:
    def test_success(self, env):
        job = env.finish("""
            emit(event="progress", stage="frames", done=10, total=30)
            write(b"12345678")
            emit(event="done", output="../../etc/passwd", width=1920, height=1080,
                 frames=30, duration=1.0, bytes=999, warnings=["font missing", 7])
        """)
        assert (job.status, job.stage, job.done) == ("done", "frames", 10)
        view = job.view()
        # The path is the requested one and the size the real one.
        assert view["output"] == "a.mp4" and view["bytes"] == 8
        assert view["frames"] == 30 and view["warnings"] == ["font missing"]
        assert "progress" not in view and "error" not in view
        assert env.published == [(7, "conversation", "c1", "p1")]

    def test_progress_is_visible_while_running(self, env):
        env.scenario(HANG)

        async def body():
            job = env.start()
            await _until(lambda: job.done == 3)
            assert await env.manager.wait(job, 0.01) is False
            assert job.view()["progress"] == {"stage": "frames", "done": 3, "total": 30}
            await env.manager.cancel(job)
        asyncio.run(body())

    def test_renderer_error(self, env):
        job = env.finish("emit(event='error', code='page_error', message='x is not defined'); sys.exit(1)")
        assert job.view()["error"] == "page_error"
        assert job.view()["message"] == "x is not defined"
        assert env.published == []

    def test_first_final_event_wins(self, env):
        job = env.finish("write(); done(); emit(event='error', code='late', message='x')")
        assert job.status == "done"

    def test_junk_and_huge_output_is_tolerated(self, env):
        job = env.finish("""
            out = sys.stdout.buffer
            out.write(b"\\xff\\x00 junk\\n[1]\\n{broken\\n" + b"[" * 50000 + b"\\n{}\\n")
            out.write(b'{"event":"done","x":"' + b"a" * 3_000_000 + b'"}\\n')
            out.write(b'{"event":"progress","stage":["x"],"done":1}\\n')
            out.write(b'{"event":"progress","stage":"frames","done":"9","total":1e999}\\n')
            out.flush()
            sys.stderr.write("e" * 2_000_000)
            write(); done()
        """)
        assert job.status == "done"
        assert (job.stage, job.done, job.total) == ("frames", 0, 0)

    def test_final_event_without_newline(self, env):
        job = env.finish("write(); sys.stdout.write(json.dumps({'event': 'done'}))")
        assert job.status == "done"
        assert job.result["width"] == 1920 and job.result["duration"] == 1.0

    @pytest.mark.parametrize("code", [
        "done()",
        "write(b''); done()",
        "os.mkdir(workspace + '/a.mp4'); done()",
        "os.symlink('/etc/passwd', workspace + '/a.mp4'); done()",
    ])
    def test_done_without_a_real_file_is_an_error(self, env, code):
        job = env.finish(code)
        assert job.error["code"] == "output_missing"

    def test_out_of_memory(self, env):
        job = env.finish("sys.exit(137)")
        assert job.error["code"] == "out_of_memory" and "4g" in job.error["message"]

    @pytest.mark.parametrize("stderr, code, expected, text", [
        ("Error: quest-x: image not known", 125, "renderer_unavailable", "not built"),
        ("Error: statfs /srv/data/ws: boom", 125, "renderer_unavailable", "could not start"),
        ("Error: crun: open /srv/data/ws: boom", 126, "renderer_unavailable", "could not start"),
        ("python3: can't open file '/opt/quest-video/render.py': [Errno 2] No such file or directory",
         2, "renderer_unavailable", "no video renderer"),
        ("Traceback: kaput", 1, "render_crashed", "kaput"),
    ])
    def test_died_without_a_final_event(self, env, stderr, code, expected, text):
        job = env.finish(f"sys.stderr.write({stderr!r}); sys.exit({code})")
        assert job.error["code"] == expected and text in job.error["message"]
        assert "/srv/data" not in job.error["message"]  # no host path for the model
        assert env.log("rm")  # a dead client may have left its container

    def test_podman_missing(self, env, monkeypatch):
        monkeypatch.setenv("PATH", "/nonexistent")
        job = env.finish("")
        assert job.error["code"] == "renderer_unavailable"

    def test_unexpected_failure_still_releases(self, env, monkeypatch):
        monkeypatch.setattr(vr, "build_render_podman_cmd", lambda *a: 1 / 0)
        job = env.finish("")
        assert job.error["code"] == "internal_error"
        assert not env.manager.is_active("c1")

    def test_container_lingering_after_done_is_killed(self, env, monkeypatch):
        monkeypatch.setattr(vr, "_EXIT_GRACE_SECONDS", 0.1)
        job = env.finish("write(); done(); time.sleep(60)")
        assert job.status == "done" and env.log("stop")
        assert not _alive(env, job)


class TestStopping:
    def test_timeout_kills_the_container(self, env, monkeypatch):
        monkeypatch.setattr(vr, "VIDEO_JOB_SECONDS", 1)
        # Its SIGTERM handler reports an error, which must not mask the timeout.
        job = env.finish("""
            def bye(*_):
                emit(event="error", code="terminated", message="x"); os._exit(1)
            signal.signal(signal.SIGTERM, bye)
            time.sleep(60)
        """)
        assert job.error["code"] == "render_timeout"
        assert env.log("stop")[0][-1] == job.container
        assert not _alive(env, job)

    def test_cancel(self, env):
        env.scenario(HANG)

        async def body():
            job = env.start()
            await _until(lambda: job.done == 3)
            await env.manager.cancel(job)
            assert job.status == "cancelled" and not _alive(env, job)
            assert not env.manager.is_active("c1")
            env.start()  # the slot is free at once
            await env.manager.stop_all()
        asyncio.run(body())
        assert env.published == []

    def test_cancel_before_the_container_exists(self, env):
        (env.base / "slow_create").touch()
        env.scenario(HANG)

        async def body():
            job = env.start()
            await _until(lambda: env.log("run"))
            await env.manager.cancel(job)
            assert job.status == "cancelled"
            assert len(env.log("stop")) > 1 and not _alive(env, job)
        asyncio.run(body())

    def test_cancel_before_podman_starts(self, env):
        async def body():
            job = env.start()
            await env.manager.cancel(job)
            assert job.status == "cancelled" and env.log("run") == []
        asyncio.run(body())

    def test_a_container_that_ignores_sigterm_is_killed(self, env):
        env.scenario("signal.signal(signal.SIGTERM, signal.SIG_IGN); " + HANG)

        async def body():
            job = env.start()
            await _until(lambda: job.done == 3)
            await env.manager.cancel(job)
            assert job.status == "cancelled"
            await _until(lambda: not _alive(env, job))
        asyncio.run(body())
        assert env.log("rm")

    def test_completion_beats_a_late_cancel(self, env):
        # Done was reported while the stop was on its way.
        env.scenario("""
            def finish(*_):
                write(); done(); os._exit(0)
            signal.signal(signal.SIGTERM, finish)
            emit(event="progress", stage="encoding", done=1, total=1)
            time.sleep(60)
        """)

        async def body():
            job = env.start()
            await _until(lambda: job.stage == "encoding")
            await env.manager.cancel(job)
            assert job.status == "done" and job.error is None
            await env.manager.cancel(job)  # and again on a finished job
            assert job.status == "done"
        asyncio.run(body())

    def test_cancelled_waiters_leave_the_job_running(self, env):
        env.scenario("emit(event='progress', stage='frames', done=1, total=2); time.sleep(0.5); write(); done()")

        async def body():
            job = env.start()
            waiters = [asyncio.create_task(env.manager.wait(job, 60)) for _ in range(2)]
            await _until(lambda: job.done == 1)
            waiters[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiters[0]
            assert job.active
            assert await waiters[1] is True and job.status == "done"
        asyncio.run(body())

    def test_cancelled_cancel_still_stops_the_job(self, env):
        env.scenario(HANG)

        async def body():
            job = env.start()
            await _until(lambda: job.done == 3)
            cancelling = asyncio.create_task(env.manager.cancel(job))
            await asyncio.sleep(0)
            cancelling.cancel()
            assert await env.manager.wait(job, 20)
            assert job.status == "cancelled"
        asyncio.run(body())

    def test_cancel_conversations_only_touches_those(self, env, monkeypatch):
        monkeypatch.setattr(vr, "VIDEO_MAX_PER_USER", 2)
        env.scenario(HANG)

        async def body():
            one, two = env.start(conversation="c1"), env.start(conversation="c2")
            await _until(lambda: one.done == two.done == 3)
            await env.manager.cancel_conversations(["c1", "other"])
            assert one.status == "cancelled" and two.active
            await env.manager.cancel_conversations([])
            assert two.active
            await env.manager.stop_all()
        asyncio.run(body())

    def test_shutdown_stops_everything_and_refuses_new_jobs(self, env):
        env.scenario(HANG)

        async def body():
            jobs = [env.start(user=1), env.start(user=2, conversation="c2")]
            await _until(lambda: all(j.done == 3 for j in jobs))
            await env.manager.stop_all()
            assert [j.status for j in jobs] == ["cancelled"] * 2
            assert "shutting down" in jobs[0].error["message"]
            assert not any(_alive(env, j) for j in jobs)
            with pytest.raises(VideoRenderError) as exc:
                env.start()
            assert exc.value.code == "shutting_down"
            env.manager.resume()
            await env.manager.cancel(env.start())
        asyncio.run(body())


class TestCapacityAndOwnership:
    def test_per_user_and_server_caps(self, env):
        env.scenario(HANG)

        async def body():
            first = env.start(user=1, output="secret-plan.mp4")
            with pytest.raises(VideoRenderError) as exc:
                env.start(user=1)
            assert exc.value.code == "render_capacity"
            assert first.id in exc.value.message and "secret-plan" in exc.value.message
            # From another conversation, which may be public, nothing leaks.
            with pytest.raises(VideoRenderError) as exc:
                env.start(user=1, conversation="c2")
            assert first.id not in exc.value.message and "secret-plan" not in exc.value.message
            second = env.start(user=2, conversation="c2")
            with pytest.raises(VideoRenderError) as exc:
                env.start(user=3, conversation="c3")
            assert "server" in exc.value.message
            await env.manager.cancel(second)
            env.start(user=3, conversation="c3")
            await env.manager.stop_all()
        asyncio.run(body())

    def test_same_output_twice(self, env, monkeypatch):
        monkeypatch.setattr(vr, "VIDEO_MAX_PER_USER", 2)
        env.scenario(HANG)

        async def body():
            env.start()
            with pytest.raises(VideoRenderError) as exc:
                env.start()
            assert exc.value.code == "output_busy"
            await env.manager.stop_all()
        asyncio.run(body())

    def test_refused_spec_takes_no_slot(self, env):
        with pytest.raises(VideoRenderError):
            env.start(fps=0)
        assert not env.manager.is_active("c1")

    def test_lookup_is_scoped_to_user_and_conversation(self, env):
        job = env.finish("write(); done()")
        assert env.manager.get(job.id, 7, "c1") is job
        for job_id, user, conversation in (
            (job.id, 8, "c1"), (job.id, 7, "c2"), ("nope", 7, "c1"), (None, 7, "c1"), ([], 7, "c1"),
        ):
            with pytest.raises(VideoRenderError) as exc:
                env.manager.get(job_id, user, conversation)
            assert exc.value.code == "not_found" and "restart" in exc.value.message
        assert env.manager.produced("c1", "a.mp4") and not env.manager.produced("c2", "a.mp4")

    def test_results_are_bounded(self, env, monkeypatch):
        monkeypatch.setattr(vr, "VIDEO_MAX_RESULTS", 2)
        jobs = [env.finish("write(); done()") for _ in range(3)]
        with pytest.raises(VideoRenderError):
            env.manager.get(jobs[0].id, 7, "c1")
        assert env.manager.get(jobs[2].id, 7, "c1")
        monkeypatch.setattr(vr, "VIDEO_RESULT_TTL_SECONDS", -1)
        with pytest.raises(VideoRenderError):
            env.manager.get(jobs[2].id, 7, "c1")


def test_orphans_are_reaped_by_the_video_label(monkeypatch):
    from types import SimpleNamespace

    import chat.browser_sessions as bs

    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="id1\n" if argv[1] == "ps" else "", stderr="")

    monkeypatch.setattr(bs.shutil, "which", lambda name: "/usr/bin/podman")
    monkeypatch.setattr(bs, "instance_key", lambda: "9200")
    monkeypatch.setattr(bs.subprocess, "run", fake_run)
    assert bs.remove_stale_containers(vr.INSTANCE_LABEL) == 1
    assert calls[0][-1] == "label=quest.video.instance=9200"
    assert calls[1] == ["podman", "rm", "-f", "id1"]
