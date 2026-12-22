"""Video rendering tool definitions (HTML page -> MP4 / WebM background jobs)."""

from chat.llm.tool_registry import ToolDefinition
from chat.video_renders import (
    VIDEO_JOB_SECONDS,
    VIDEO_MAX_DURATION,
    VIDEO_MAX_FPS,
    VIDEO_MAX_FRAMES,
    VIDEO_MAX_PREVIEW_FRAMES,
    VIDEO_MAX_SIDE,
    VIDEO_MIN_SIDE,
    VIDEO_SERVICE_KEY,
)

# How long the tools block for a job: video_render after starting one,
# video_render_status at most and by default.
RENDER_WAIT_SECONDS = 60
STATUS_MAX_WAIT_SECONDS = 120
STATUS_DEFAULT_WAIT_SECONDS = 60


def _video_intent(example: str) -> dict:
    """The intent_message property of a video tool spec."""
    return {
        "type": "string",
        "description": (
            "A brief, user-friendly summary of this step (max 50 "
            f"characters). Example: '{example}'."
        ),
    }


_JOB_ID = {
    "type": "string",
    "description": "The job_id video_render returned in this conversation.",
}

_COMMON = {
    "skill": "system:video",
    "requires_service": VIDEO_SERVICE_KEY,
    "capability": "video_rendering",
    "public_allowed": True,
}

VIDEO_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="video_render",
        spec={
            "name": "video_render",
            "description": (
                "Render an HTML page of this conversation's workspace into a "
                "silent MP4 or WebM video, or with mode 'preview' into a PNG "
                "contact sheet of still frames, which is attached to the "
                "result for you to look at. The page must draw the frame at "
                "t seconds as a pure function of t and has no network: load "
                "system:video for the contract first, and preview before a "
                f"full render. Waits up to {RENDER_WAIT_SECONDS} seconds; a "
                "longer job goes on in the background and comes back as "
                "{job_id, status: 'running', progress} for "
                "video_render_status. An existing video at the output path is "
                "replaced."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "The .html page, relative to this conversation's "
                            "workspace, e.g. 'videos/intro/index.html'. Files "
                            "of a project or AutoProject workspace must be "
                            "copied into it first."
                        ),
                    },
                    "output": {
                        "type": "string",
                        "description": (
                            "Workspace path of the result: .mp4 or .webm for a "
                            "render, .png for a preview. Default: derived from "
                            "path ('videos/intro/index.html' gives "
                            "'videos/intro.mp4' or 'videos/intro-preview.png', "
                            "numbered when a file that is not a preview has "
                            "that name)."
                        ),
                    },
                    "duration": {
                        "type": "number",
                        "description": (
                            f"Length in seconds (at most {VIDEO_MAX_DURATION}, "
                            f"and duration x fps at most {VIDEO_MAX_FRAMES} "
                            "frames). For a preview too: its frames are "
                            "spread over it."
                        ),
                    },
                    "width": {
                        "type": "integer",
                        "default": 1920,
                        "description": (
                            f"Width in pixels, even, {VIDEO_MIN_SIDE}-{VIDEO_MAX_SIDE}."
                        ),
                    },
                    "height": {
                        "type": "integer",
                        "default": 1080,
                        "description": (
                            f"Height in pixels, even, {VIDEO_MIN_SIDE}-{VIDEO_MAX_SIDE}."
                        ),
                    },
                    "fps": {
                        "type": "integer",
                        "default": 30,
                        "description": f"Frames per second, 1-{VIDEO_MAX_FPS}.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["render", "preview"],
                        "default": "render",
                        "description": "'preview' for a contact sheet, 'render' for the video.",
                    },
                    "frames": {
                        "type": "integer",
                        "default": 9,
                        "description": (
                            "Preview only: how many stills, "
                            f"1-{VIDEO_MAX_PREVIEW_FRAMES}."
                        ),
                    },
                    "intent_message": _video_intent("Preview the intro video"),
                },
                "required": ["path", "duration"],
            },
        },
        handler="chat.gemini_api.tool_handlers.video:handle_video_render",
        **_COMMON,
    ),
    ToolDefinition(
        name="video_render_status",
        spec={
            "name": "video_render_status",
            "description": (
                "The state of a video_render job of this conversation, waiting "
                "for it to end first. Returns status running (with progress), "
                "done (with the output path and size), error or cancelled. "
                f"A job may take up to {VIDEO_JOB_SECONDS // 60} minutes; call "
                "it again while it is running. Jobs do not survive a server "
                "restart."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": _JOB_ID,
                    "wait_seconds": {
                        "type": "integer",
                        "default": STATUS_DEFAULT_WAIT_SECONDS,
                        "description": (
                            "How long to wait for the job to end, "
                            f"0-{STATUS_MAX_WAIT_SECONDS}. Returns as soon as "
                            "it has ended."
                        ),
                    },
                    "intent_message": _video_intent("Wait for the video"),
                },
                "required": ["job_id"],
            },
        },
        handler="chat.gemini_api.tool_handlers.video:handle_video_render_status",
        **_COMMON,
    ),
    ToolDefinition(
        name="video_render_cancel",
        spec={
            "name": "video_render_cancel",
            "description": (
                "Stop a running video_render job of this conversation, e.g. "
                "because the page needs a fix, which frees the user's render "
                "slot. A job that has already ended keeps its result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": _JOB_ID,
                    "intent_message": _video_intent("Stop the render"),
                },
                "required": ["job_id"],
            },
        },
        handler="chat.gemini_api.tool_handlers.video:handle_video_render_cancel",
        **_COMMON,
    ),
)
