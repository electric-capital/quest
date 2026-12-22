"""Video rendering tool handlers: ``video_render``, ``video_render_status``
and ``video_render_cancel`` over the jobs of ``chat/video_renders.py``.

Every handler applies the ``video_rendering`` feature gate for the acting
user first. The run kinds that never render (inference API, cross-user
subagents, scripts) are refused by dispatch before a handler runs. See
docs/architecture/video-rendering.md.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import math
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from chat.gemini_api.tool_handlers._common import conversation_workspace_dir
from chat.llm.tools.video import (
    RENDER_WAIT_SECONDS,
    STATUS_DEFAULT_WAIT_SECONDS,
    STATUS_MAX_WAIT_SECONDS,
)
from chat.video_renders import (
    DONE,
    PREVIEW_SUFFIX,
    RENDER_SUFFIXES,
    RenderJob,
    RenderSpec,
    VideoRenderError,
    check_limits,
    video_rendering_disabled_message,
    video_renders,
)

logger = logging.getLogger(__name__)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_DEFAULT_PREVIEW_ENDING = "-preview" + PREVIEW_SUFFIX


def _error(code: str, message: str) -> str:
    return json.dumps({"error": code, "message": message}, ensure_ascii=False)


def _gate(ctx) -> str | None:
    """The error JSON refusing this call, or None when it may proceed."""
    from config.feature_gates import video_rendering_enabled_for
    if not video_rendering_enabled_for(ctx.user.get("email") or ""):
        return _error("video_rendering_disabled", video_rendering_disabled_message())
    if not ctx.conversation_id:
        return _error(
            "video_rendering_unavailable", "A render needs a conversation to belong to.",
        )
    return None


def _number(args: dict, key: str, default: Any = None, *, whole: bool = True) -> Any:
    """A numeric argument; models also send numbers as strings."""
    raw = args.get(key)
    if raw is None:
        raw = default
    try:
        if raw is None or isinstance(raw, bool):
            raise ValueError
        value = float(raw)
        if not math.isfinite(value) or (whole and value != int(value)):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        kind = "a whole number" if whole else "a number"
        raise VideoRenderError("invalid_arguments", f"{key} must be {kind}.") from None
    return int(value) if whole or value == int(value) else value


def _workspace_path(ctx, root: Path, raw: Any, field: str) -> str:
    """*raw* as a normalised path relative to the conversation workspace.

    Accepts the bare form and its ``chat://`` and ``/workspace/`` spellings.
    Raises :class:`VideoRenderError` (``invalid_path``) for a path in another
    file space, a traversal, or a link leading outside.
    """
    def bad(message: str) -> VideoRenderError:
        return VideoRenderError("invalid_path", f"Invalid {field}: {message}")

    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise bad("give a path relative to this conversation's workspace.")
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        raise bad("the name is not valid text.") from None
    path = raw.strip()
    foreign = next((
        scheme for scheme, mount, available in (
            ("proj://", "/project/", ctx.project_id),
            ("autoproject://", "/autoproject/", ctx.autoproject_id),
        )
        if path.startswith(scheme) or (available and path.startswith(mount))
    ), None)
    if foreign:
        raise bad(
            f"'{path}' is not in this conversation's workspace, the only one the "
            "renderer sees. Copy the page's folder, assets included, with "
            f"copy_file from {foreign} to chat:// and render the copy; a finished "
            "video can be copied back the same way."
        )
    for prefix in ("chat://", "/workspace/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    if "://" in path:
        raise bad(f"'{path}' is a URL; the renderer has no network. Use a workspace file.")
    path = path.lstrip("/\\")
    if ".." in PurePosixPath(path).parts:
        raise bad("path traversal not allowed.")
    base = root.resolve()
    try:
        relative = (base / path).resolve().relative_to(base)
    except (ValueError, OSError, RuntimeError):
        raise bad("outside the workspace directory.") from None
    if not relative.parts:
        raise bad("name a file, not the workspace itself.")
    return relative.as_posix()


def _default_output(html: str, mode: str) -> str:
    """``videos/intro/index.html`` -> ``videos/intro.mp4``: a folder's index
    page stands for the folder; any other page for itself."""
    page = PurePosixPath(html)
    base = page.with_suffix("")
    if page.stem.lower() == "index" and page.parent.name:
        base = page.parent
    ending = _DEFAULT_PREVIEW_ENDING if mode == "preview" else RENDER_SUFFIXES[0]
    return str(base.with_name(base.name + ending))


def _replaceable_preview(ctx, root: Path, output: str) -> bool:
    """Whether a preview may write *output*: nothing is there, or a preview
    this process remembers. Any other PNG may be the user's, whatever its name."""
    return not (root / output).exists() or video_renders.produced(ctx.conversation_id, output)


def _free_preview_output(ctx, root: Path, output: str) -> str:
    """The default preview *output*, or its first replaceable numbered variant
    (``intro-preview-2.png``)."""
    if _replaceable_preview(ctx, root, output):
        return output
    stem = output.removesuffix(PREVIEW_SUFFIX)
    return next(
        name for n in itertools.count(2)
        if _replaceable_preview(ctx, root, name := f"{stem}-{n}{PREVIEW_SUFFIX}")
    )


def _check_output(ctx, root: Path, output: str, mode: str) -> None:
    """Refuse an output of the wrong type or one that would replace a file
    that is not a render's own, and create its folder."""
    suffixes = (PREVIEW_SUFFIX,) if mode == "preview" else RENDER_SUFFIXES
    if PurePosixPath(output).suffix not in suffixes:
        raise VideoRenderError(
            "invalid_path",
            f"Invalid output: a {mode} writes {' or '.join(suffixes)}, not '{output}'.",
        )
    target = root / output
    if target.exists():
        if not target.is_file():
            raise VideoRenderError("invalid_path", f"Invalid output: '{output}' is not a file.")
        # A video is replaced as documented.
        if mode == "preview" and not _replaceable_preview(ctx, root, output):
            raise VideoRenderError(
                "output_exists",
                f"'{output}' exists and is not a preview made here recently; choose another output, "
                "or leave it out.",
            )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise VideoRenderError(
            "invalid_path", f"Invalid output: the folder of '{output}' cannot be created.",
        ) from None


def _prepare(ctx, root: Path, args: dict) -> RenderSpec:
    """The validated spec of a video_render call (blocking file checks)."""
    mode = args.get("mode") or "render"
    # Preview-only and ignored by a render, so a stray value there is harmless.
    frames = _number(args, "frames", 9) if mode == "preview" else 9
    html = _workspace_path(ctx, root, args.get("path"), "path")
    if PurePosixPath(html).suffix.lower() not in (".html", ".htm"):
        raise VideoRenderError("invalid_path", f"Invalid path: '{html}' is not an .html page.")
    if not (root / html).is_file():
        hint = ""
        if ctx.project_id or ctx.autoproject_id:
            space = "autoproject://" if ctx.autoproject_id else "proj://"
            hint = f" If it is a {space} file, copy it to chat:// with copy_file first."
        raise VideoRenderError(
            "file_not_found", f"No page '{html}' in this conversation's workspace.{hint}",
        )
    if args.get("output"):
        output = _workspace_path(ctx, root, args["output"], "output")
    else:
        output = _default_output(html, mode)
        if mode == "preview":
            output = _free_preview_output(ctx, root, output)
    spec = RenderSpec(
        mode=mode, html=html, output=output,
        width=_number(args, "width", 1920), height=_number(args, "height", 1080),
        fps=_number(args, "fps", 30), duration=_number(args, "duration", whole=False),
        frames=frames,
    )
    check_limits(spec)
    _check_output(ctx, root, output, mode)
    return spec


async def _preview_part(ctx, job: RenderJob) -> list:
    """The contact sheet as an inline part; empty when the model cannot take it.

    ``read_file_bytes`` refuses links and special files, and the provider
    uploads a private copy, which cannot be swapped before it is opened. The
    copy is written here and not in the reading thread: a thread outlives a
    cancelled call, and would leave its file behind.
    """
    from chat.file_storage import read_file_bytes
    from chat.llm.file_limits import get_attach_limit_for_model

    try:
        data, _ = await asyncio.to_thread(
            read_file_bytes, job.workspace_dir, job.spec.output,
        )
        limit, _ = get_attach_limit_for_model(ctx.model, "image/png")
        if not data.startswith(_PNG_MAGIC) or len(data) > limit:
            return []
        with tempfile.NamedTemporaryFile(
            prefix="quest-video-preview-", suffix=PREVIEW_SUFFIX,
        ) as copy:
            copy.write(data)
            copy.flush()
            uploaded = await ctx.provider.upload_file(
                file_path=copy.name, mime_type="image/png",
                display_name=PurePosixPath(job.spec.output).name, model=ctx.model,
            )
        return [] if uploaded is None else [ctx.provider.make_file_part(uploaded)]
    except Exception:
        logger.warning(
            "Video preview could not be attached inline (conversation=%s)",
            ctx.conversation_id, exc_info=True,
        )
        return []


async def _job_result(ctx, job: RenderJob) -> tuple[str, list]:
    body = job.view()
    parts: list = []
    if job.active:
        body["note"] = (
            "Still rendering in the background. Call video_render_status with this "
            "job_id to wait for it."
        )
    elif job.status == DONE and job.spec.mode == "preview":
        parts = await _preview_part(ctx, job)
        body["note"] = (
            "The contact sheet is attached for you to look at. Fix what is wrong in the "
            "page and preview again, or render the video."
            if parts else
            "The contact sheet was saved to the workspace but could not be attached "
            "inline for this model."
        )
    elif job.status == DONE:
        name = PurePosixPath(job.spec.output).name
        link = (
            f"Copy the video to autoproject:// with copy_file, then link it as "
            f"[{name}](autoproject://{job.spec.output})"
            if ctx.autoproject_id else
            f"Give it to the user as [{name}]({job.spec.output})"
        )
        body["note"] = (
            f"{link}, which opens the player; image syntax (![...]) does not work "
            "for videos. It has no sound."
        )
    return json.dumps(body, ensure_ascii=False), parts


async def handle_video_render(ctx, args: dict) -> tuple[str, list]:
    refused = _gate(ctx)
    if refused:
        return refused, []
    try:
        try:
            root = await conversation_workspace_dir(ctx.conversation_id)
            spec = await asyncio.to_thread(_prepare, ctx, root, args)
        except OSError:
            # Its text would show the model the host path.
            logger.info("Unusable video path (conversation=%s)", ctx.conversation_id, exc_info=True)
            raise VideoRenderError(
                "invalid_path",
                "The file system cannot use the path or the output name; a name may be too "
                "long. Use shorter ones.",
            ) from None
        job = video_renders.start(
            user_id=ctx.user["id"], conversation_id=ctx.conversation_id,
            project_id=ctx.project_id, spec=spec, workspace_dir=root,
        )
    except VideoRenderError as exc:
        return _error(exc.code, exc.message), []
    await video_renders.wait(job, RENDER_WAIT_SECONDS)
    return await _job_result(ctx, job)


async def handle_video_render_status(ctx, args: dict) -> tuple[str, list]:
    refused = _gate(ctx)
    if refused:
        return refused, []
    try:
        job = video_renders.get(args.get("job_id"), ctx.user["id"], ctx.conversation_id)
        seconds = _number(args, "wait_seconds", STATUS_DEFAULT_WAIT_SECONDS, whole=False)
    except VideoRenderError as exc:
        return _error(exc.code, exc.message), []
    await video_renders.wait(job, min(max(seconds, 0), STATUS_MAX_WAIT_SECONDS))
    return await _job_result(ctx, job)


async def handle_video_render_cancel(ctx, args: dict) -> str:
    refused = _gate(ctx)
    if refused:
        return refused
    try:
        job = video_renders.get(args.get("job_id"), ctx.user["id"], ctx.conversation_id)
    except VideoRenderError as exc:
        return _error(exc.code, exc.message)
    was_active = job.active
    if was_active:
        await video_renders.cancel(job)
    body = job.view()
    if job.status == DONE:
        body["note"] = (
            "The render finished before it could be stopped; its output was kept."
            if was_active else "The render had already finished; nothing was stopped."
        )
    return json.dumps(body, ensure_ascii=False)
