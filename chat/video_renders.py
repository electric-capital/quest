"""Video render jobs: an HTML page of a conversation workspace turned into an
MP4 / WebM (or a contact sheet of still frames) by a background container.

A job is one ``podman run`` of the browser sidecar image
(``Dockerfile.browser-sidecar``) with the render script
(``/opt/quest-video/render.py``) as its command. The container has no network,
no capability and no credential, and mounts the conversation workspace alone;
it writes the output file there itself and reports on stdout as JSON lines
(``progress`` events, then exactly one ``done`` or ``error``).

:class:`VideoRenderManager` (singleton :data:`video_renders`) holds the jobs
of this server process. Each job is driven by its own task, independent of
the tool call that started it: a user's Stop ends the waiting call, never the
render. That task is the only place a job's status becomes final, and it does
so once the container has exited or podman has been told to stop and remove
it. Capacity and the workspace mount label
(:meth:`VideoRenderManager.is_active`) both rely on it. When podman itself
fails to do either, the job still ends (a slot held for good would help
nobody) and the container runs on until podman's own time limit
(:data:`CONTAINER_TIMEOUT_MARGIN_SECONDS`).

Everything read from the container is untrusted (the page is arbitrary
HTML): lines and buffers are capped, junk is skipped, and the output file is
checked on disk instead of believed.

See docs/architecture/video-rendering.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chat.browser_sessions import _run_podman, instance_key

logger = logging.getLogger(__name__)

# Wall-clock limit of one job, container start included.
VIDEO_JOB_SECONDS = int(os.environ.get("QUEST_VIDEO_JOB_SECONDS", "900"))
# podman ends the container by itself this long after that limit: the backstop
# for a container this process could not stop, or did not live to stop.
CONTAINER_TIMEOUT_MARGIN_SECONDS = 60
# Renders at the same time per user and per server: each holds up to
# VIDEO_CONTAINER_MEMORY and VIDEO_CONTAINER_CPUS while it runs.
VIDEO_MAX_PER_USER = int(os.environ.get("QUEST_VIDEO_MAX_PER_USER", "1"))
VIDEO_MAX_TOTAL = int(os.environ.get("QUEST_VIDEO_MAX_TOTAL", "2"))
# What one job may ask for.
VIDEO_MIN_SIDE = int(os.environ.get("QUEST_VIDEO_MIN_SIDE", "16"))
VIDEO_MAX_SIDE = int(os.environ.get("QUEST_VIDEO_MAX_SIDE", "1920"))
VIDEO_MAX_FPS = int(os.environ.get("QUEST_VIDEO_MAX_FPS", "60"))
VIDEO_MIN_DURATION = 0.1
VIDEO_MAX_DURATION = int(os.environ.get("QUEST_VIDEO_MAX_DURATION", "120"))
VIDEO_MAX_FRAMES = int(os.environ.get("QUEST_VIDEO_MAX_FRAMES", "3600"))
VIDEO_MAX_PREVIEW_FRAMES = int(os.environ.get("QUEST_VIDEO_MAX_PREVIEW_FRAMES", "16"))
# How long, and how many, finished jobs can still be looked up.
VIDEO_RESULT_TTL_SECONDS = int(os.environ.get("QUEST_VIDEO_RESULT_TTL_SECONDS", "3600"))
VIDEO_MAX_RESULTS = int(os.environ.get("QUEST_VIDEO_MAX_RESULTS", "100"))

VIDEO_CONTAINER_MEMORY = "4g"
VIDEO_CONTAINER_CPUS = 4
VIDEO_CONTAINER_SHM = "512m"
RENDER_SCRIPT = "/opt/quest-video/render.py"

# The connected-services pseudo-key (api/instructions.py PSEUDO_SERVICE_KEYS)
# the video tools and system:video are gated on: set from the
# ``video_rendering`` feature gate, never a connector.
VIDEO_SERVICE_KEY = "video_rendering"

# Podman label marking this server instance's render containers.
INSTANCE_LABEL = "quest.video.instance"

RENDER_SUFFIXES = (".mp4", ".webm")
PREVIEW_SUFFIX = ".png"
_STAGES = frozenset({"loading", "frames", "encoding"})

# Bounds on what is kept of a container's output.
_READ_CHUNK = 64 * 1024
_MAX_LINE_BYTES = 64 * 1024
_STDERR_TAIL_BYTES = 8 * 1024
_MAX_MESSAGE_CHARS = 2000
_MAX_WARNINGS = 20
_MAX_WARNING_CHARS = 500

# A container that reported its final event but does not exit is killed
# after this long.
_EXIT_GRACE_SECONDS = 10.0
_KILL_ATTEMPTS = 3
_KILL_RETRY_SECONDS = 2.0
_PIPE_DRAIN_SECONDS = 5.0
# How long a caller tearing something down waits for its renders to stop.
_TEARDOWN_WAIT_SECONDS = 30.0

RUNNING, DONE, ERROR, CANCELLED = "running", "done", "error", "cancelled"


def video_rendering_disabled_message() -> str:
    """The one gate-closed text, used by the tool handlers and the system
    skill loader (which also answers for the run kinds that never have it)."""
    return (
        "Video rendering is not enabled here: an admin turns it on under "
        "Settings > Features > Video rendering, and inference API and "
        "cross-user subagent runs never have it."
    )


class VideoRenderError(Exception):
    """A refusal worth relaying to the model verbatim."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RenderSpec:
    """What to render. ``html`` and ``output`` are workspace-relative."""

    mode: str
    html: str
    output: str
    width: int
    height: int
    fps: int
    duration: float
    frames: int

    def to_json(self) -> str:
        return json.dumps({
            "mode": self.mode, "html": self.html, "output": self.output,
            "width": self.width, "height": self.height, "fps": self.fps,
            "duration": self.duration, "frames": self.frames,
        })


def check_limits(spec: RenderSpec) -> None:
    """Raise :class:`VideoRenderError` (``invalid_arguments``) when *spec* is
    outside the limits above."""
    def bad(message: str) -> VideoRenderError:
        return VideoRenderError("invalid_arguments", message)

    if spec.mode not in ("render", "preview"):
        raise bad("mode must be 'render' or 'preview'.")
    for name, side in (("width", spec.width), ("height", spec.height)):
        if not VIDEO_MIN_SIDE <= side <= VIDEO_MAX_SIDE or side % 2:
            raise bad(
                f"{name} must be an even number of pixels from {VIDEO_MIN_SIDE} "
                f"to {VIDEO_MAX_SIDE} (got {side})."
            )
    if not 1 <= spec.fps <= VIDEO_MAX_FPS:
        raise bad(f"fps must be from 1 to {VIDEO_MAX_FPS} (got {spec.fps}).")
    if not math.isfinite(spec.duration) or not VIDEO_MIN_DURATION <= spec.duration <= VIDEO_MAX_DURATION:
        raise bad(
            f"duration must be {VIDEO_MIN_DURATION} to {VIDEO_MAX_DURATION} "
            f"seconds (got {spec.duration})."
        )
    if spec.mode == "preview":
        if not 1 <= spec.frames <= VIDEO_MAX_PREVIEW_FRAMES:
            raise bad(
                f"frames must be from 1 to {VIDEO_MAX_PREVIEW_FRAMES} "
                f"(got {spec.frames})."
            )
        return
    # The epsilon keeps a product like 0.1 * 30 from counting an extra frame.
    total = math.ceil(spec.duration * spec.fps - 1e-6)
    if total > VIDEO_MAX_FRAMES:
        raise bad(
            f"{spec.duration:g} s at {spec.fps} fps is {total} frames; the limit is "
            f"{VIDEO_MAX_FRAMES}. Lower fps or shorten the video."
        )


def build_render_podman_cmd(
    name: str, workspace_dir: Path, image: str, instance: str, spec: RenderSpec,
) -> list[str]:
    """The ``podman run`` argv of one render.

    Unlike the script and browser containers there is no network at all, so
    no iptables rule to install and no root entrypoint: the container starts
    as the host uid with every capability dropped. The workspace mount
    carries the SHARED ``:z`` label because scripts of the same conversation
    may run beside the render (see ``_build_script_podman_cmd``).
    """
    from chat.gemini_api.sandbox_runtime import get_sandbox_runtime
    from chat.gemini_api.sandbox_seccomp import get_sandbox_seccomp_profile_path

    cmd = ["podman"]
    runtime = get_sandbox_runtime()
    if runtime:
        cmd += ["--runtime", runtime]
    # podman refuses more CPUs than the host has.
    cpus = min(VIDEO_CONTAINER_CPUS, os.cpu_count() or 1)
    return cmd + [
        "run", "--rm",
        f"--timeout={VIDEO_JOB_SECONDS + CONTAINER_TIMEOUT_MARGIN_SECONDS}",
        "--name", name,
        "--label", f"{INSTANCE_LABEL}={instance}",
        "--network=none",
        "--userns=keep-id",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--security-opt=seccomp={get_sandbox_seccomp_profile_path()}",
        f"--memory={VIDEO_CONTAINER_MEMORY}",
        f"--cpus={cpus}",
        f"--shm-size={VIDEO_CONTAINER_SHM}",
        "-v", f"{workspace_dir}:/workspace:z",
        "-w", "/workspace",
        "-e", "HOME=/tmp",
        "--entrypoint", "python3",
        image,
        "-u", RENDER_SCRIPT, spec.to_json(),
    ]


@dataclass
class RenderJob:
    id: str
    user_id: int
    conversation_id: str
    project_id: str | None
    spec: RenderSpec
    workspace_dir: Path
    container: str
    status: str = RUNNING
    stage: str = "starting"
    done: int = 0
    total: int = 0
    result: dict[str, Any] | None = None
    error: dict[str, str] | None = None
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    # Why the job was asked to stop; set once, before stop_requested.
    stop_reason: str | None = None
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None

    @property
    def active(self) -> bool:
        return self.status == RUNNING

    def request_stop(self, reason: str) -> None:
        if self.active and self.stop_reason is None:
            self.stop_reason = reason
            self.stop_requested.set()

    def view(self) -> dict[str, Any]:
        """The job as the model sees it."""
        out: dict[str, Any] = {
            "job_id": self.id, "status": self.status, "mode": self.spec.mode,
            "output": self.spec.output,
            "elapsed_seconds": round((self.ended or time.monotonic()) - self.started, 1),
        }
        if self.active:
            out["progress"] = {"stage": self.stage, "done": self.done, "total": self.total}
        if self.result is not None:
            out.update(self.result)
        if self.error is not None:
            out["error"] = self.error["code"]
            out["message"] = self.error["message"]
        return out


# ---------------------------------------------------------------------------
# Container output
# ---------------------------------------------------------------------------


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and 0 <= value < 1e12 else None


def _count(value: Any) -> int:
    return int(_number(value) or 0)


def _text(value: Any, limit: int) -> str:
    """An untrusted string of the stream, capped and encodable: a JSON escape
    can carry a lone surrogate (half an emoji), which would later fail every
    consumer that encodes the result."""
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", "replace").decode("utf-8").strip()[:limit]


class _OutputReader:
    """Drains a render container's pipes with bounded memory, applying
    progress to the job and keeping the first final event."""

    def __init__(self, job: RenderJob):
        self._job = job
        self.final: dict[str, Any] | None = None
        self.final_seen = asyncio.Event()
        self.stderr_tail = b""

    async def read_stdout(self, stream: asyncio.StreamReader) -> None:
        buffer = b""
        skipping = False  # inside a line that outgrew the cap
        while chunk := await stream.read(_READ_CHUNK):
            *lines, rest = (buffer + chunk).split(b"\n")
            for line in lines:
                if not skipping and len(line) <= _MAX_LINE_BYTES:
                    self._line(line)
                skipping = False
            if skipping or len(rest) > _MAX_LINE_BYTES:
                skipping, rest = True, b""
            buffer = rest
        if buffer and not skipping:
            self._line(buffer)

    async def read_stderr(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(_READ_CHUNK):
            self.stderr_tail = (self.stderr_tail + chunk)[-_STDERR_TAIL_BYTES:]

    def stderr_text(self) -> str:
        return self.stderr_tail.decode("utf-8", errors="replace").strip()

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if self.final is not None or not line.startswith(b"{"):
            return
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        kind = event.get("event")
        if kind == "progress":
            stage = event.get("stage")
            if isinstance(stage, str) and stage in _STAGES:
                self._job.stage = stage
                self._job.done = _count(event.get("done"))
                self._job.total = _count(event.get("total"))
        elif kind in ("done", "error"):
            self.final = event
            self.final_seen.set()


def _failure(code: str, message: str) -> tuple[str, dict[str, str]]:
    return ERROR, {"code": code, "message": message}


def _output_size(job: RenderJob) -> int | None:
    """Size of the job's output when it is a non-empty regular file, opened
    without following a link; None otherwise."""
    try:
        fd = os.open(
            job.workspace_dir / job.spec.output,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    return st.st_size if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None


def _done_outcome(job: RenderJob, event: dict) -> tuple[str, dict[str, Any]]:
    """The result of a ``done`` event: the file is checked on disk, and the
    event only supplies figures."""
    size = _output_size(job)
    if size is None:
        return _failure(
            "output_missing",
            f"The renderer reported success but '{job.spec.output}' is not there. Try again.",
        )
    raw = event.get("warnings")
    warnings = [
        text for w in (raw[:_MAX_WARNINGS] if isinstance(raw, list) else [])
        if (text := _text(w, _MAX_WARNING_CHARS))
    ]
    duration = _number(event.get("duration"))
    return DONE, {
        "width": _count(event.get("width")) or job.spec.width,
        "height": _count(event.get("height")) or job.spec.height,
        "frames": _count(event.get("frames")),
        "duration": job.spec.duration if duration is None else duration,
        "bytes": size,
        "warnings": warnings,
    }


def _error_outcome(event: dict) -> tuple[str, dict[str, str]]:
    return _failure(
        _text(event.get("code"), 64) or "render_failed",
        _text(event.get("message"), _MAX_MESSAGE_CHARS) or "The render failed.",
    )


def _died_outcome(
    job: RenderJob, image: str, returncode: int | None, stderr: str,
) -> tuple[str, dict[str, str]]:
    """The error for a container that ended without a final event."""
    lowered = stderr.lower()
    if returncode == 137:
        return _failure(
            "out_of_memory",
            f"The render was killed, most likely for using more than its "
            f"{VIDEO_CONTAINER_MEMORY} of memory. Use smaller asset files, a smaller "
            "width and height, or a simpler page.",
        )
    # podman's and the OCI runtime's own failures (125-127). Their text names
    # host paths, so it goes to the log only.
    if returncode in (125, 126, 127):
        if any(s in lowered for s in (
            "no such image", "image not known", "short-name", "pull access denied",
        )):
            detail = f"its container image '{image}' is not built"
        else:
            detail = "podman could not start the container (the server log has the details)"
        return _failure(
            "renderer_unavailable", f"Video rendering is not available on this server: {detail}.",
        )
    if RENDER_SCRIPT in stderr and "no such file" in lowered:
        return _failure(
            "renderer_unavailable",
            f"The container image '{image}' has no video renderer; an admin must "
            "restart the server so that run.py rebuilds it.",
        )
    return _failure(
        "render_crashed",
        f"The renderer stopped without a result (exit code {returncode}, during "
        f"'{job.stage}'). Last output: {stderr[-500:] or 'none'}",
    )


_STOP_MESSAGES = {
    "cancelled": "The render was cancelled.",
    "shutdown": "The server is shutting down, so the render was stopped. Start it again.",
}


# ---------------------------------------------------------------------------
# The manager
# ---------------------------------------------------------------------------


class VideoRenderManager:
    """This process's render jobs. All bookkeeping is synchronous on the
    event loop, so a capacity check and its reservation cannot interleave."""

    def __init__(self) -> None:
        self._jobs: dict[str, RenderJob] = {}
        self._accepting = True

    # -- queries ----------------------------------------------------------

    def _active(self) -> list[RenderJob]:
        return [job for job in self._jobs.values() if job.active]

    def is_active(self, conversation_id: str | None) -> bool:
        """Whether a render container of this conversation may be running,
        i.e. may have its workspace mounted."""
        return any(job.conversation_id == conversation_id for job in self._active())

    def get(self, job_id: Any, user_id: int, conversation_id: str) -> RenderJob:
        """The job, for its own user in its own conversation only.

        Raises :class:`VideoRenderError` (``not_found``), the same for a job
        that never existed and one that belongs to someone else.
        """
        self._prune()
        job = self._jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None or job.user_id != user_id or job.conversation_id != conversation_id:
            raise VideoRenderError(
                "not_found",
                "No such render job in this conversation. Jobs are kept in "
                "memory: a server restart loses them, and finished ones are "
                "forgotten after a while. Look for the output file in the "
                "workspace, and start the render again if it is missing.",
            )
        return job

    def produced(self, conversation_id: str, output: str) -> bool:
        """Whether a remembered job of the conversation wrote *output*."""
        return any(
            job.status == DONE and job.conversation_id == conversation_id
            and job.spec.output == output
            for job in self._jobs.values()
        )

    # -- lifecycle --------------------------------------------------------

    def start(
        self, *, user_id: int, conversation_id: str, project_id: str | None,
        spec: RenderSpec, workspace_dir: Path,
    ) -> RenderJob:
        """Reserve capacity and start the job's task. Must run on the loop.

        Raises :class:`VideoRenderError` for a spec outside the limits or
        when the user or the server is at capacity (nothing is queued).
        """
        check_limits(spec)
        self._prune()
        if not self._accepting:
            raise VideoRenderError("shutting_down", _STOP_MESSAGES["shutdown"])
        active = self._active()
        own = [job for job in active if job.user_id == user_id]
        if len(own) >= VIDEO_MAX_PER_USER:
            here = next((j for j in own if j.conversation_id == conversation_id), None)
            # Another conversation's file names are not this one's to see (it
            # may be a public one).
            detail = (
                f"job {here.id} ('{here.spec.output}') in this conversation. Wait for it "
                "with video_render_status or stop it with video_render_cancel"
                if here else "one in another conversation. Wait for it to finish"
            )
            raise VideoRenderError(
                "render_capacity",
                f"The user already has {len(own)} render(s) running, the limit: "
                f"{detail}, then try again.",
            )
        if len(active) >= VIDEO_MAX_TOTAL:
            raise VideoRenderError(
                "render_capacity",
                "The server is rendering as many videos as it can right now. "
                "Try again in a few minutes.",
            )
        if any(
            job.conversation_id == conversation_id and job.spec.output == spec.output
            for job in active
        ):
            raise VideoRenderError(
                "output_busy", f"Another render is already writing '{spec.output}'.",
            )
        job_id = uuid.uuid4().hex[:12]
        job = RenderJob(
            id=job_id, user_id=user_id, conversation_id=conversation_id,
            project_id=project_id, spec=spec, workspace_dir=workspace_dir,
            container=f"quest-video-{instance_key()}-{job_id}",
        )
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._drive(job))
        logger.info(
            "Video %s started (job=%s, conversation=%s, user_id=%s, %dx%d, %d fps, %g s)",
            spec.mode, job_id, conversation_id, user_id,
            spec.width, spec.height, spec.fps, spec.duration,
        )
        return job

    async def wait(self, job: RenderJob, seconds: float) -> bool:
        """Wait up to *seconds* for the job to end; whether it did.
        Cancelling the wait leaves the job alone."""
        try:
            await asyncio.wait_for(job.finished.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        return not job.active

    async def cancel(self, job: RenderJob) -> None:
        """Stop the job and wait until its container is gone. A job that
        completes first keeps its result."""
        job.request_stop("cancelled")
        await job.finished.wait()

    async def cancel_conversations(self, conversation_ids, reason: str = "cancelled") -> None:
        """Stop the renders of conversations being archived or deleted, so
        no container still writes into a directory about to go. Bounded, and
        never raises."""
        ids = set(conversation_ids)
        await self._stop([j for j in self._active() if j.conversation_id in ids], reason)

    async def stop_all(self) -> None:
        """Server shutdown: refuse new jobs and stop the running ones."""
        self._accepting = False
        await self._stop(self._active(), "shutdown")

    def resume(self) -> None:
        """Accept jobs (again): server startup."""
        self._accepting = True

    async def _stop(self, jobs: list[RenderJob], reason: str) -> None:
        for job in jobs:
            job.request_stop(reason)
        tasks = [job.task for job in jobs if job.task is not None]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=_TEARDOWN_WAIT_SECONDS)
        if pending:
            logger.warning("%d video render(s) did not stop in time", len(pending))

    def _prune(self) -> None:
        now = time.monotonic()
        ended = sorted(
            (job for job in self._jobs.values() if not job.active),
            key=lambda job: job.ended or 0.0, reverse=True,
        )
        for index, job in enumerate(ended):
            if index >= VIDEO_MAX_RESULTS or now - (job.ended or 0.0) > VIDEO_RESULT_TTL_SECONDS:
                del self._jobs[job.id]

    # -- one job ----------------------------------------------------------

    async def _drive(self, job: RenderJob) -> None:
        outcome = _failure("internal_error", "The render failed unexpectedly. Try again.")
        try:
            outcome = await self._execute(job)
        except Exception:
            logger.exception("Video render %s failed unexpectedly", job.id)
        finally:
            # No await here: the status, the released capacity and the wake-up
            # of the waiters happen as one step.
            status, payload = outcome
            job.ended = time.monotonic()
            if status == DONE:
                job.result = payload
            else:
                job.error = payload
            job.status = status
            job.finished.set()
            self._prune()
        logger.info(
            "Video %s ended (job=%s, conversation=%s, status=%s%s, %.1f s)",
            job.spec.mode, job.id, job.conversation_id, job.status,
            f", code={job.error['code']}" if job.error else "", job.ended - job.started,
        )
        if job.status == DONE:
            # From here rather than the tool handler: the run that started
            # the job may be over by the time the file lands.
            from chat.gemini_api.tool_handlers._common import _publish_file_list_changed
            _publish_file_list_changed(
                job.user_id, "conversation", job.conversation_id, job.project_id,
            )

    async def _execute(self, job: RenderJob) -> tuple[str, dict[str, Any]]:
        from chat.gemini_api.constants import get_browser_sidecar_image

        image = get_browser_sidecar_image()
        # Off the loop: the runtime probe and the seccomp profile touch disk.
        cmd = await asyncio.to_thread(
            build_render_podman_cmd,
            job.container, job.workspace_dir, image, instance_key(), job.spec,
        )
        if job.stop_reason is not None:
            return self._stopped_outcome(job)
        deadline = job.started + VIDEO_JOB_SECONDS
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            logger.warning("Video render %s: podman did not start", job.id, exc_info=True)
            return _failure(
                "renderer_unavailable",
                "Video rendering is not available on this server: podman did not start.",
            )

        reader = _OutputReader(job)
        readers = [
            asyncio.create_task(reader.read_stdout(proc.stdout)),
            asyncio.create_task(reader.read_stderr(proc.stderr)),
        ]
        exited = asyncio.create_task(proc.wait())
        stop = asyncio.create_task(job.stop_requested.wait())
        final_seen = asyncio.create_task(reader.final_seen.wait())
        try:
            await asyncio.wait(
                {exited, stop, final_seen}, return_when=asyncio.FIRST_COMPLETED,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            if final_seen.done() and not exited.done():
                await asyncio.wait(
                    {exited, stop}, return_when=asyncio.FIRST_COMPLETED,
                    timeout=_EXIT_GRACE_SECONDS,
                )
            # An event sent before the kill is the job's own outcome; an
            # error sent in answer to it only echoes the stop.
            killed = not exited.done()
            before_kill = reader.final
            if killed:
                await self._kill(job, proc, exited)
            elif proc.returncode != 0:
                # A podman client that died can leave its container behind.
                await self._remove_container(job)
            _, pending = await asyncio.wait(readers, timeout=_PIPE_DRAIN_SECONDS)
            if pending:
                logger.warning("Video render %s: output pipes stayed open", job.id)
        except asyncio.CancelledError:
            # The event loop is going away; do what needs no waiting.
            if proc.returncode is None:
                proc.kill()
            raise
        finally:
            for task in (*readers, exited, stop, final_seen):
                task.cancel()

        event = before_kill or reader.final
        stderr = reader.stderr_text()
        if stderr and (event is None or event.get("event") != "done"):
            logger.info("Video render %s stderr: %s", job.id, stderr[-2000:])
        if event is not None and event.get("event") == "done":
            return await asyncio.to_thread(_done_outcome, job, event)
        if killed and before_kill is None:
            if job.stop_reason is not None:
                return self._stopped_outcome(job)
            return _failure(
                "render_timeout",
                f"The render did not finish within {VIDEO_JOB_SECONDS} seconds and was "
                f"stopped during '{job.stage}' ({job.done}/{job.total}). Lower the "
                "resolution or fps, shorten the video, or simplify the page.",
            )
        if event is not None:
            return _error_outcome(event)
        return _died_outcome(job, image, proc.returncode, stderr)

    def _stopped_outcome(self, job: RenderJob) -> tuple[str, dict[str, str]]:
        reason = job.stop_reason or "cancelled"
        return CANCELLED, {
            "code": "cancelled",
            "message": _STOP_MESSAGES.get(reason, _STOP_MESSAGES["cancelled"]),
        }

    async def _podman(self, *args: str) -> None:
        """A best-effort podman call: a container already gone is fine."""
        try:
            code, _, err = await _run_podman(*args, timeout=20.0)
        except Exception:
            logger.warning("podman %s failed", " ".join(args), exc_info=True)
            return
        if code != 0 and "no such container" not in err.lower() and "no container with" not in err.lower():
            logger.warning("podman %s failed: %s", " ".join(args), err.strip()[:300])

    async def _remove_container(self, job: RenderJob) -> None:
        await self._podman("rm", "-f", job.container)

    async def _kill(
        self, job: RenderJob, proc: asyncio.subprocess.Process, exited: asyncio.Task,
    ) -> None:
        """Stop the container by name: killing the podman client would leave
        it running. Retried because a stop during ``podman run``'s setup
        finds no container yet and would otherwise miss the one about to
        start; the client is killed only once that has not helped."""
        for _ in range(_KILL_ATTEMPTS):
            await self._podman("stop", "-t", "5", job.container)
            await asyncio.wait({exited}, timeout=_KILL_RETRY_SECONDS)
            if exited.done():
                break
        else:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await asyncio.wait({exited}, timeout=_KILL_RETRY_SECONDS)
        await self._remove_container(job)


video_renders = VideoRenderManager()
