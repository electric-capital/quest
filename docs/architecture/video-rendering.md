# Video Rendering

## Overview

The `video_render*` tools turn an HTML page the model wrote into a silent MP4 or WebM, or into a PNG contact sheet to check it first. Each render is a background job: one offline container per job, tracked in the server process, polled by the model. This doc covers the container and its contract with the host, the job manager, the tools, and the gating.

## Key Files

| File | Role |
|------|------|
| `chat/video_renders.py` | Limits, the `podman run` argv, the container output reader, and the job manager (`video_renders`) |
| `video-render-agent.py` | The script inside the container (`/opt/quest-video/render.py`): serves the page, captures frames, encodes; its module docstring has the job and event formats |
| `chat/llm/tools/video.py` | Tool specs |
| `chat/gemini_api/tool_handlers/video.py` | Gate, argument and path checks, waiting, the inline contact sheet |
| `chat/system_skills/catalog.py` | `system:video`: when to use it, the page contract, a starter page, design advice (`_video_content`) |
| `Dockerfile.browser-sidecar` | The image, shared with the [browser](public-browser.md) |
| `config/feature_gates.py` | The `video_rendering` gate |

## The Container

`build_render_podman_cmd()` runs the browser sidecar image with the render script (`RENDER_SCRIPT`) in place of the browser agent. It has no network, no capability, no credential and one mount, the conversation workspace; its argument is the job as JSON (`RenderSpec.to_json()`). The page is therefore as confined in a private conversation as in a public one.

The script writes the output file itself and reports on stdout, one JSON object per line: `progress` events, then exactly one `done` or `error`. The host treats that stream as untrusted, since the page is arbitrary HTML: `_OutputReader` caps lines and buffers and skips junk, and a `done` counts only when the output is a regular file on disk. A container that ends without a final event becomes an error naming the likely cause (`_died_outcome()`: out of memory, image missing or without the renderer).

**Page contract.** The frame at `t` seconds must be a pure function of `t`. The renderer seeks CSS and WAAPI animations to `t`, awaits the page's `window.renderFrame(t)` and captures, possibly out of order and on several copies of the page. The model learns the contract from `system:video`.

## Jobs

`VideoRenderManager` drives each job in its own task, so a user's Stop ends the waiting tool call and not the render, and the output is announced (`file_list_changed`) even after the model's run has ended. These invariants hold the rest together:

- **Only the job's task ends a job, and only after its container has exited or podman was told to stop and remove it.** Capacity and the mount label below count on that. Cancel, timeout and completion can race freely: the first final event wins, and a job that completes before a cancel lands keeps its result.
- **Containers are stopped by name.** Killing the `podman` client would leave the container running. The stop is retried because a container still being created cannot be found yet (`_kill()`).
- **podman enforces a time limit of its own**, a little above the job's (`--timeout`). If podman fails to stop and remove a container, the job ends and its slot is released while the container may still run, and a crashed server stops nothing; this limit bounds both cases.
- **Jobs belong to a user and a conversation.** Any other lookup reads as not found, and a capacity refusal never names another conversation's files.
- **Nothing is queued.** A start over the per-user or server cap is refused with what to do instead.

Renders of a conversation are stopped when it is archived, and before its directory is removed when its project, AutoProject or account is deleted (`cancel_conversations()`). Shutdown stops all of them; at startup `remove_stale_containers()` removes, by this instance's label, the containers a crashed process left. Finishing an AutoProject run does not stop its render.

Every limit is a constant in `chat/video_renders.py`, most with a `QUEST_VIDEO_*` environment override.

### Workspace mount label

On an SELinux host the sandbox mounts a conversation workspace with a private label, which would take the workspace away from a render in progress. While the conversation has an active render, `_workspace_shared()` in `chat/gemini_api/tool_handlers/sandbox.py` makes the sandbox use the shared label, as the render does. The label is chosen just before podman creates the container, so a script and a render starting at the same moment can still collide. See [Script Runner -- Mounts](script-runner.md#mounts).

## Tools and Gating

`video_render` waits a short while, so previews and short clips come back finished, and otherwise returns a job id for `video_render_status` and `video_render_cancel`. Paths are those of the conversation workspace only; project and AutoProject files are refused with a pointer to `copy_file`. A preview replaces a PNG only when this process remembers a preview writing it; otherwise the default name gets a number and an explicit one is refused. A finished contact sheet is attached for the model to look at, from a copy read without following links.

- **Gate**: `video_rendering`, off by default, with per-user access. It can be turned on only while podman and the browser image are present. Every handler checks it.
- **Prompt**: the pseudo-key `VIDEO_SERVICE_KEY` in the connected-services map hides the tools and the skill while the gate is closed, in private, public, sub-agent and AutoProject prompts alike. `system:video` is one of the `PUBLIC_SYSTEM_SKILLS`.
- **Run kinds**: `RunProfile.allow_video_rendering` (the tools' `capability`) refuses inference API and cross-user subagent runs, and the tools are not on the script allowlist.

Closing the gate does not stop renders already running. The user gets a video as an ordinary markdown link, which opens the file viewer's player; image syntax renders images only.

## Design Decisions

**Why frames driven by `t` instead of recording the page in real time?** A screen recording drops frames whenever the machine is slow. Seeking to each `t` gives every frame exactly once at any speed, gives the same video every time, and lets several page instances capture in parallel.

**Why no network, even in public projects?** A render needs none, since assets are workspace files, and an offline container cannot leak the workspace of a private conversation. Pages that depend on a CDN would also fail or change between renders.

**Why reuse the browser image?** It already has the Chromium a renderer needs. A separate image would add a second large Chromium build to every server start.

**Why a container per job instead of the browser's live one?** The browser container exists for public conversations only and has internet access, and a render needs far more memory and CPU for a few minutes.

**Why keep jobs in memory instead of the database?** A restart kills the containers, so a stored job could only ever say that it was lost. The output is a workspace file and survives on its own; the not-found message says so.
