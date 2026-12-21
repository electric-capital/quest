#!/usr/bin/env python3
"""Video renderer: the program inside the video render container (built into
the browser sidecar image, see Dockerfile.browser-sidecar).

``python3 -u /opt/quest-video/render.py '<job JSON>'`` turns an HTML page in
the mounted ``/workspace`` into an .mp4 / .webm (mode ``render``) or into one
contact-sheet .png of evenly spaced frames (mode ``preview``). The container
has no network and no credential; it is single-use, one job per run.

How a page becomes frames: the frame at time ``t`` is a pure function of
``t``. For every frame the renderer seeks all animations of the page (CSS
animations, transitions, WAAPI, SMIL) to ``t`` while paused, awaits
``window.renderFrame(t)`` when the page defines it, then takes a screenshot.
Nothing is recorded in real time, so a slow page renders slowly but never
drops a frame, and several copies of the page can work on different frames
at once. Frames go to FFmpeg in order through a bounded buffer.

stdout carries JSON lines only: ``progress`` events, then exactly one
``done`` (exit 0) or ``error`` (exit 1). Diagnostics go to stderr.

Everything up to "The browser half" is importable without Playwright, which
only the image has; tests/test_video_render_agent.py covers that part.
"""

import os
import signal

if __name__ == "__main__":
    # Before the slow imports: the kernel drops a SIGTERM sent to a
    # container's first process while it has no handler. main() installs the
    # real one.
    def _stopped_early(_signum, _frame):
        os.write(1, b'{"event": "error", "code": "cancelled", '
                    b'"message": "The render was stopped before it started."}\n')
        os._exit(1)

    signal.signal(signal.SIGTERM, _stopped_early)

import asyncio
import base64
import json
import math
import mimetypes
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

WORKSPACE = "/workspace"
ORIGIN_HOST = "video.local"
ORIGIN = f"http://{ORIGIN_HOST}"

# Defensive ceilings, deliberately above anything the host allows: the host
# owns the real limits and words them for the user.
MIN_SIDE, MAX_SIDE = 16, 4096
MAX_FPS = 120
MAX_FRAMES = 40_000
MAX_PREVIEW_FRAMES = 64

LOAD_TIMEOUT = 30
READY_TIMEOUT = 60
FRAME_TIMEOUT = 15
ENCODE_FINISH_TIMEOUT = 300
PROGRESS_INTERVAL = 1.0

MAX_WARNINGS = 20
MAX_WARNING_CHARS = 300
MAX_ERROR_CHARS = 1500

JPEG_QUALITY = 95

# Every copy of the page loads every file, through two processes and base64.
MAX_ASSET_BYTES = 25 * 1024 * 1024

MAX_READS = 2

MEDIA_WARNING = (
    "The page has <video> or <audio> elements. They are not synchronised with the "
    "frames and were not loaded, and the output has no sound.")

SHEET_MAX_SIDE = 2000
SHEET_GAP = 12
SHEET_LABEL = 30


class RenderError(Exception):
    """A failure to report as the job's ``error`` event."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class AssetTooLarge(Exception):
    def __init__(self, path, size):
        super().__init__(
            f"{path} is {size / 1024 / 1024:.0f} MB, over the limit of "
            f"{MAX_ASSET_BYTES // 1024 // 1024} MB per file")


# ---------------------------------------------------------------------------
# Job validation and frame times
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    mode: str
    html: str
    output: str
    width: int
    height: int
    fps: float
    duration: float
    frames: int  # preview only

    @property
    def frame_count(self):
        return max(1, round(self.duration * self.fps))


def _number(raw, name, low, high, integer=False):
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise RenderError("invalid_job", f"{name} must be a number.")
    if integer:
        if value != int(value):
            raise RenderError("invalid_job", f"{name} must be a whole number.")
        value = int(value)
    if not low <= value <= high:
        raise RenderError("invalid_job", f"{name} must be between {low} and {high}.")
    return value


def _relative_path(raw, name, extensions):
    value = raw.get(name)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RenderError("invalid_job", f"{name} must be a workspace-relative path.")
    path = os.path.normpath(value)
    if os.path.isabs(path) or path.split(os.sep)[0] == "..":
        raise RenderError(
            "invalid_job",
            f"{name} must be a path relative to the workspace, inside it: {value!r}.")
    if not path.lower().endswith(extensions):
        raise RenderError(
            "invalid_job", f"{name} must end in {' or '.join(extensions)}: {value!r}.")
    return path


def parse_job(text):
    """Validate the job JSON into a ``Job``; raises ``RenderError``."""
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise RenderError("invalid_job", f"The job is not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise RenderError("invalid_job", "The job must be a JSON object.")
    mode = raw.get("mode")
    if mode not in ("render", "preview"):
        raise RenderError("invalid_job", "mode must be 'render' or 'preview'.")
    job = Job(
        mode=mode,
        html=_relative_path(raw, "html", (".html", ".htm")),
        output=_relative_path(
            raw, "output", (".mp4", ".webm") if mode == "render" else (".png",)),
        width=_number(raw, "width", MIN_SIDE, MAX_SIDE, integer=True),
        height=_number(raw, "height", MIN_SIDE, MAX_SIDE, integer=True),
        fps=_number(raw, "fps", 1, MAX_FPS),
        duration=_number(raw, "duration", 0.01, MAX_FRAMES),
        frames=_number(raw, "frames", 1, MAX_PREVIEW_FRAMES, integer=True)
        if mode == "preview" else 0,
    )
    if job.frame_count > MAX_FRAMES:
        raise RenderError(
            "invalid_job",
            f"{job.frame_count} frames is too many; shorten the video or lower fps.")
    if mode == "render" and (job.width % 2 or job.height % 2):
        raise RenderError(
            "invalid_job",
            f"width and height must be even for video, got {job.width}x{job.height}.")
    return job


def preview_indices(count, wanted):
    """``wanted`` evenly spaced frame indices from the first to the last."""
    if wanted <= 1 or count <= 1:
        return [0]
    return sorted({round(i * (count - 1) / (wanted - 1)) for i in range(wanted)})


# ---------------------------------------------------------------------------
# Workspace files: containment, MIME types, output placement
# ---------------------------------------------------------------------------


MIME_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8", ".tsv": "text/tab-separated-values; charset=utf-8",
    ".xml": "application/xml", ".svg": "image/svg+xml", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".wasm": "application/wasm", ".mp4": "video/mp4", ".webm": "video/webm",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
}


def mime_type(path):
    ext = os.path.splitext(path)[1].lower()
    return (MIME_TYPES.get(ext) or mimetypes.guess_type(path)[0]
            or "application/octet-stream")


def contained_path(root, relative):
    """Real path of ``relative`` under ``root``, or None when it leaves it."""
    root = os.path.realpath(root)
    try:
        real = os.path.realpath(os.path.join(root, relative.lstrip("/")))
    except (ValueError, OSError):
        return None
    return real if real == root or real.startswith(root + os.sep) else None


def read_workspace_file(root, relative):
    """Bytes of a regular workspace file, or None (missing, a directory, a
    device, or outside the workspace). Raises ``AssetTooLarge`` unread."""
    path = contained_path(root, relative)
    if path is None:
        return None
    try:
        # O_NONBLOCK: opening a FIFO must not hang the renderer.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        return None
    if info.st_size > MAX_ASSET_BYTES:
        os.close(fd)
        raise AssetTooLarge(relative, info.st_size)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def page_url(html):
    return f"{ORIGIN}/{quote(html)}"


def local_path_of(url):
    """Workspace path a URL of the synthetic origin names, or None for any
    other URL."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc != ORIGIN_HOST:
        return None
    return unquote(parts.path).lstrip("/")


def check_output(root, output):
    """Absolute destination for ``output``; refuses anything but a new file
    or a plain existing one, inside the workspace."""
    parent, name = os.path.split(output)
    real_parent = contained_path(root, parent)
    if real_parent is None:
        raise RenderError("output_not_writable", f"{output} is outside the workspace.")
    target = os.path.join(real_parent, name)
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        return target
    except OSError as exc:
        raise RenderError(
            "output_not_writable",
            f"Cannot write {output}: {exc.strerror}. Choose another output path.") from None
    if not stat.S_ISREG(mode):
        raise RenderError(
            "output_not_writable",
            f"{output} exists and is not a regular file. Choose another output path.")
    return target


def place_output(root, output, source, on_partial=lambda path: None,
                 on_commit=lambda: None):
    """Copy ``source`` to ``output`` atomically and return its size.

    ``on_partial`` is told the temporary sibling before it exists, so a
    signal handler can remove it; ``on_commit`` is called right before the
    rename, from where on the job must not be cancelled.
    """
    try:
        os.makedirs(os.path.dirname(check_output(root, output)), exist_ok=True)
        # Again: the parents exist now, so their real path is final.
        target = check_output(root, output)
        partial = os.path.join(
            os.path.dirname(target), f".video-{secrets.token_hex(6)}.partial")
        on_partial(partial)
        try:
            fd = os.open(
                partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as dst, open(source, "rb") as src:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                size = dst.tell()
            on_commit()
            os.replace(partial, target)
        except BaseException:
            try:
                os.unlink(partial)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise RenderError(
            "output_not_writable", f"Could not write {output}: {exc.strerror or exc}.") from None
    return size


# ---------------------------------------------------------------------------
# FFmpeg command lines and the contact sheet
# ---------------------------------------------------------------------------


def cpu_limit():
    """CPUs this container may use (its cgroup quota, else the machine's)."""
    try:
        with open("/sys/fs/cgroup/cpu.max") as handle:
            quota, period = handle.read().split()
        if quota != "max":
            return max(1, round(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return os.cpu_count() or 1


def ffmpeg_command(job, destination, threads):
    """Encoder argv: JPEG frames on stdin, a finished file at ``destination``.

    Chromium's JPEGs are full-range BT.601; video players assume limited-range
    BT.709 for HD, so the matrix is converted and the stream tagged. The
    scaler's accurate_rnd / full_chroma_int flags cost ten times the rest of
    the pipeline for no visible difference.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
        "-f", "image2pipe", "-c:v", "mjpeg", "-framerate", str(job.fps), "-i", "pipe:0",
        "-vf",
        "scale=in_color_matrix=bt601:in_range=full:out_color_matrix=bt709:out_range=limited"
        ",format=yuv420p,"
        "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        "-an", "-threads", str(threads), "-g", str(max(1, round(job.fps * 2))),
    ]
    if destination.lower().endswith(".webm"):
        cmd += [
            "-c:v", "libvpx-vp9", "-crf", "24", "-b:v", "0", "-deadline", "realtime",
            "-cpu-used", "6", "-row-mt", "1", "-tile-columns", "2",
        ]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-movflags", "+faststart"]
    return cmd + [destination]


@dataclass(frozen=True)
class SheetLayout:
    columns: int
    rows: int
    cell_width: int
    cell_height: int
    width: int
    height: int


def sheet_layout(count, width, height, max_side=SHEET_MAX_SIDE):
    """The grid that shows ``count`` frames of ``width`` x ``height`` largest
    within ``max_side`` square; frames are never enlarged."""
    best = None
    for columns in range(1, count + 1):
        rows = math.ceil(count / columns)
        scale = min(
            1.0,
            (max_side - SHEET_GAP * (columns + 1)) / (columns * width),
            (max_side - (SHEET_GAP + SHEET_LABEL) * rows - SHEET_GAP) / (rows * height),
        )
        if scale <= 0:
            continue
        cell_w, cell_h = max(1, int(width * scale)), max(1, int(height * scale))
        layout = SheetLayout(
            columns, rows, cell_w, cell_h,
            columns * (cell_w + SHEET_GAP) + SHEET_GAP,
            rows * (cell_h + SHEET_GAP + SHEET_LABEL) + SHEET_GAP,
        )
        rank = (cell_w * cell_h, -(columns * rows - count),
                -abs(math.log(layout.width / layout.height)))
        if best is None or rank > best[0]:
            best = (rank, layout)
    return best[1]


def sheet_html(layout, times, jpegs):
    cells = "".join(
        f'<figure><figcaption>{t:.2f} s</figcaption>'
        f'<img src="data:image/jpeg;base64,{base64.b64encode(jpeg).decode()}"></figure>'
        for t, jpeg in zip(times, jpegs))
    return f"""<!doctype html><style>
body {{ margin: 0; padding: {SHEET_GAP}px 0 0 {SHEET_GAP}px; background: #202124; color: #fff;
  box-sizing: border-box; display: grid; align-content: start;
  grid-template-columns: repeat({layout.columns}, {layout.cell_width}px); column-gap: {SHEET_GAP}px;
  font: 600 20px/{SHEET_LABEL}px "Liberation Sans", sans-serif; }}
figure {{ margin: 0 0 {SHEET_GAP}px; }}
figcaption {{ height: {SHEET_LABEL}px; white-space: nowrap; }}
img {{ display: block; width: {layout.cell_width}px; height: {layout.cell_height}px; }}
</style>{cells}"""


# ---------------------------------------------------------------------------
# Events and warnings
# ---------------------------------------------------------------------------


def shorten(text, limit):
    text = re.sub(r"\s+", " ", str(text)).strip()
    return text if len(text) <= limit else text[:limit - 3] + "..."


class Warnings:
    """Deduplicated, capped, truncated; every copy of the page reports the
    same problems."""

    def __init__(self):
        self._seen = {}

    def add(self, text):
        self._seen.setdefault(shorten(text, MAX_WARNING_CHARS))

    def list(self):
        items = list(self._seen)
        if len(items) > MAX_WARNINGS:
            hidden = len(items) - (MAX_WARNINGS - 1)
            items = items[:MAX_WARNINGS - 1] + [f"... and {hidden} more warnings."]
        return items


class Events:
    """The JSON-lines stream. ``finish`` emits the one terminal event."""

    def __init__(self, fd, clock=time.monotonic):
        self._fd = fd
        self._clock = clock
        self._last = None
        self.finished = False
        self.succeeded = False

    def _write(self, event):
        # Straight to the descriptor: also called from the signal handler,
        # where a buffered writer could be re-entered.
        data = (json.dumps(event) + "\n").encode()
        while data:
            data = data[os.write(self._fd, data):]

    def progress(self, stage, done, total):
        now = self._clock()
        if self.finished:
            return
        if self._last and self._last[0] == stage and now - self._last[1] < PROGRESS_INTERVAL:
            return
        self._last = (stage, now)
        self._write({"event": "progress", "stage": stage, "done": done, "total": total})

    def finish(self, event):
        if not self.finished:
            self.finished = True
            self.succeeded = event["event"] == "done"
            self._write(event)

    def error(self, code, message):
        self.finish({"event": "error", "code": code,
                     "message": shorten(message, MAX_ERROR_CHARS)})


# ---------------------------------------------------------------------------
# Ordered parallel capture
# ---------------------------------------------------------------------------


async def capture_in_order(pages, frames, write, buffer):
    """Capture ``frames`` (``(index, t)`` pairs) on all ``pages`` at once and
    hand them to ``await write(position, data)`` in order.

    At most ``buffer`` frames are captured ahead of the writer. A failed
    frame surfaces when the writer reaches it, so the error reported is the
    earliest one, whichever page hit it first.
    """
    slots = asyncio.Semaphore(buffer)
    results = [asyncio.get_running_loop().create_future() for _ in frames]
    positions = iter(range(len(frames)))

    async def work(page):
        while True:
            await slots.acquire()
            position = next(positions, None)
            if position is None:
                slots.release()  # wake the next idle worker
                return
            try:
                data = await page.capture(*frames[position])
            except Exception as exc:
                results[position].set_exception(exc)
                return
            results[position].set_result(data)

    workers = [asyncio.create_task(work(page)) for page in pages]
    try:
        for position in range(len(frames)):
            data = await results[position]
            results[position] = None
            await write(position, data)
            slots.release()
    finally:
        for worker in workers:
            worker.cancel()
        for result in results:
            if result is not None and result.done() and not result.cancelled():
                result.exception()  # mark retrieved


# ---------------------------------------------------------------------------
# The browser half (needs the image: Playwright, Chromium, FFmpeg)
# ---------------------------------------------------------------------------


CHROMIUM_ARGS = [
    # The container is the sandbox (no capabilities, no-new-privileges), so
    # Chromium's own sandboxes cannot start.
    "--no-sandbox",
    "--disable-gpu",
    # WebGL on the CPU.
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    # Text moves smoothly instead of snapping to whole pixels.
    "--font-render-hinting=none",
    "--disable-lcd-text",
    # Never paint a frame before its images are decoded.
    "--disable-checker-imaging",
]

# Runs before any page script. Animations start with the document, so they
# are caught and paused from the first animation frame on: one that finished
# before the first seek would no longer be listed by getAnimations().
INIT_SCRIPT = """
(() => {
  window.VIDEO = Object.freeze(%s);
  // An animation the page pauses is the page's to control: never seek it.
  const pause = Animation.prototype.pause;
  Animation.prototype.pause = function () {
    try { window.top.__questVideo.release(this); } catch (e) {}
    return pause.call(this);
  };
  if (window !== window.top) return;
  const raf = window.requestAnimationFrame.bind(window);
  const later = window.setTimeout.bind(window);
  const now = performance.now.bind(performance);
  const sleep = ms => new Promise(done => later(done, ms));
  const within = (promise, ms) => Promise.race([promise, sleep(ms)]);

  // Every copy of the page must draw the same "random" picture, and a frame
  // must not depend on which frames were drawn before it.
  let seed = 0;
  Math.random = () => {
    seed = (seed + 0x6D2B79F5) | 0;
    let x = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    x = (x + Math.imul(x ^ (x >>> 7), 61 | x)) ^ x;
    return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
  };

  // will-change: transform makes Chromium keep the resolution a layer was
  // first drawn at: blurry when it grows, and differently so in each copy of
  // the page. will-change: filter has the same effect on layout (stacking
  // context, containing block) without that.
  // (On a preserve-3d element, which has the layout effect anyway, filter
  // would flatten the 3D scene.)
  const styleOf = element => element.ownerDocument.defaultView.getComputedStyle(element);
  const sharpen = element => {
    const style = styleOf(element);
    if (!/transform|scale|rotate|translate/.test(style.willChange)) return;
    const value = style.transformStyle === 'preserve-3d' ? 'auto' : 'filter';
    element.style.setProperty('will-change', value, 'important');
  };

  // The document, open shadow roots and same-origin iframes, nested too.
  const roots = () => {
    const found = [document];
    for (const root of found) {
      for (const e of root.querySelectorAll('*')) {
        if (e.shadowRoot) found.push(e.shadowRoot);
        if (e.localName === 'iframe' || e.localName === 'frame') {
          let inner = null;
          try { inner = e.contentDocument; } catch (error) {}
          if (inner && inner.defaultView) found.push(inner);
        }
      }
    }
    return found;
  };
  const inRoots = selector => roots().flatMap(root => [...root.querySelectorAll(selector)]);

  // The animations this renderer paused and therefore seeks. Interfaces
  // differ per iframe, so kinds are told apart by property, not instanceof.
  const held = new Set();
  let animated = false;
  const hold = () => {
    const fresh = [];
    for (const a of new Set(roots().flatMap(root => root.getAnimations()))) {
      if (a.playState === 'paused') continue;  // held already, or the page's own
      if (a.timeline && 'source' in a.timeline) continue;  // scroll-driven
      try { pause.call(a); } catch (e) { continue; }
      if (held.has(a)) continue;
      held.add(a); fresh.push(a); animated = true;
      if (a.effect && a.effect.target && !a.effect.pseudoElement) sharpen(a.effect.target);
    }
    return fresh;
  };
  const seek = (animations, t) => {
    for (const a of animations) {
      // Cancelled: its element or style is gone; a seek would revive it.
      if (a.playState === 'idle') { held.delete(a); continue; }
      try {
        const start = a.playbackRate < 0 ? a.effect.getComputedTiming().endTime : 0;
        a.currentTime = start + t * 1000 * a.playbackRate;
      } catch (e) {}
    }
  };
  // Animations that appeared while drawing. A transition would blend in
  // what this copy of the page drew before, so it goes straight to its end;
  // that can start another one further down the tree.
  const seekNew = t => {
    for (let round = 0; round < 5; round++) {
      const fresh = hold();
      if (!fresh.length) return;
      for (const a of fresh) {
        if ('transitionProperty' in a) {
          held.delete(a);
          try { a.finish(); } catch (e) { a.cancel(); }
        } else seek([a], t);
      }
    }
  };
  let watching = true, drawn = false;
  const watch = () => { if (watching) { hold(); raf(watch); } };
  raf(watch);

  const seekSvg = t => {
    for (const svg of inRoots('svg')) {
      if (svg.ownerSVGElement || !svg.querySelector('animate,animateTransform,animateMotion,set')) continue;
      animated = true;
      svg.pauseAnimations(); svg.setCurrentTime(t);
    }
  };
  const fontSets = () => roots().filter(root => root.fonts).map(root => root.fonts);
  const settle = async () => {
    const loading = inRoots('img').filter(i => !i.complete);
    if (loading.length) {
      for (const i of loading) i.loading = 'eager';
      await within(Promise.allSettled(loading.map(i => i.decode())), 10000);
    }
    for (const fonts of fontSets()) {
      if (fonts.status === 'loading') await within(fonts.ready, 10000);
    }
  };
  const describe = e => e instanceof Error
    ? `${e.name}: ${e.message}` + ((e.stack || '').split('\\n').filter(l => /^\\s*at /.test(l) && !l.includes('__questVideo')).slice(0, 2).map(l => ' ' + l.trim()).join(''))
    : String(e);

  Object.defineProperty(window, '__questVideo', { value: {
    async ready(timeout) {
      const drawable = () => typeof window.renderFrame === 'function' || animated;
      const start = now();
      while (!drawable() && window.videoReady === undefined && now() - start < 2000) {
        hold(); seekSvg(0); await sleep(50);
      }
      if (window.videoReady !== undefined) {
        const late = {};
        try {
          const got = await Promise.race([window.videoReady, sleep(timeout).then(() => late)]);
          if (got === late) return { code: 'video_ready_timeout' };
        } catch (e) { return { code: 'video_ready_failed', error: describe(e) }; }
      }
      // Also fonts and images that only appear later in the video.
      await within(Promise.allSettled(fontSets().flatMap(fonts => [...fonts]).map(f => f.load())), 10000);
      await settle();
      return null;
    },
    async frame(t, index) {
      watching = false;
      seed = Math.imul(index + 1, 0x9E3779B1) | 0;
      // Transitions started while loading play from t = 0; later ones do not.
      if (drawn) seekNew(t); else hold();
      seek(held, t); seekSvg(t);
      if (typeof window.renderFrame === 'function') {
        try { await window.renderFrame(t); } catch (e) { return describe(e); }
      }
      seekNew(t); seekSvg(t);
      if (!drawn) { drawn = true; inRoots('*').forEach(sharpen); }
      await settle();
      return null;
    },
    async repaint() {
      await settle();
      await within(new Promise(done => raf(() => raf(done))), 1000);
    },
    release(animation) { held.delete(animation); },
    facts() {
      return {
        animated, renderFrame: typeof window.renderFrame === 'function',
        media: inRoots('video,audio').length,
      };
    },
  }});
})();
"""

# Requests that change what is painted without the page's code waiting.
PAINTED_TYPES = ("image", "font", "stylesheet")


class Page:
    """One loaded copy of the job's page, in a browser context of its own."""

    def __init__(self, job, root, warnings, reads):
        self._job = job
        self._root = root
        self._warnings = warnings
        self._reads = reads  # shared by all copies: files in transit at once
        self._painted = 0    # requests of PAINTED_TYPES so far
        self._inflight = 0
        self._crashed = False
        self._loaded = False

    async def open(self, browser):
        job = self._job
        self.context = await browser.new_context(
            viewport={"width": job.width, "height": job.height},
            device_scale_factor=1, service_workers="block", accept_downloads=False)
        await self.context.add_init_script(INIT_SCRIPT % json.dumps({
            "width": job.width, "height": job.height,
            "fps": job.fps, "duration": job.duration}))
        await self.context.route("**/*", self._route)
        await self.context.route_web_socket(re.compile(".*"), self._web_socket)
        self.page = await self.context.new_page()
        self.page.on("console", self._console)
        self.page.on("pageerror", lambda exc: self._warnings.add(f"Page error: {exc}"))
        self.page.on("crash", self._crash)
        self._cdp = await self.context.new_cdp_session(self.page)
        await self._load()

    def _crash(self, *_):
        self._crashed = True

    def _console(self, message):
        # Failed requests are reported by _route, with better words.
        if message.type == "error" and not message.text.startswith("Failed to load resource"):
            self._warnings.add(f"Console error: {message.text}")

    def _external(self, url):
        self._warnings.add(
            f"Blocked {shorten(url, 160)}: there is no network: bundle this file in the "
            "workspace and use a relative path.")

    async def _web_socket(self, socket):
        self._external(socket.url)
        await socket.close()

    async def _route(self, route):
        request = route.request
        if request.resource_type in PAINTED_TYPES:
            self._painted += 1
        self._inflight += 1
        try:
            if self._loaded and request.is_navigation_request() \
                    and request.frame == self.page.main_frame:
                # "aborted" leaves the current document in place.
                await route.abort("aborted")
                self._warnings.add(
                    "The page tried to reload or navigate while rendering; that was ignored.")
                return
            path = local_path_of(request.url)
            if path is None:
                self._external(request.url)
                await route.abort("internetdisconnected")
                return
            if request.resource_type == "media":
                self._warnings.add(MEDIA_WARNING)
                await route.abort("failed")
                return
            async with self._reads:
                await self._serve(route, path)
        except Exception as exc:  # the page or browser went away
            print(f"route {request.url}: {exc}", file=sys.stderr)
        finally:
            self._inflight -= 1

    async def _serve(self, route, path):
        try:
            body = await asyncio.to_thread(read_workspace_file, self._root, path)
        except AssetTooLarge as exc:
            self._warnings.add(f"{exc}; it was left out. Use a smaller file.")
            await route.abort("failed")
            return
        if body is None:
            if path != "favicon.ico":
                self._warnings.add(f"File not found in the workspace: {path}")
            await route.fulfill(status=404, content_type="text/plain", body="Not found")
            return
        await route.fulfill(
            status=200, body=body,
            headers={"Content-Type": mime_type(path), "Access-Control-Allow-Origin": "*"})

    def _failure(self, exc, what):
        """The RenderError for a Playwright exception while doing ``what``."""
        if self._crashed or "crash" in str(exc).lower():
            return RenderError(
                "page_crashed",
                f"The browser tab crashed while {what}, most likely out of memory. Use fewer "
                "or smaller images and canvases, or a smaller video size.")
        if "context was destroyed" in str(exc) or "navigat" in str(exc).lower():
            return RenderError(
                "page_navigated",
                f"The page navigated or reloaded itself while {what}. Remove the "
                "location change or reload.")
        return RenderError("capture_failed", f"The browser failed while {what}: {exc}")

    async def _load(self):
        html = self._job.html
        what = f"loading {html}"
        try:
            async with asyncio.timeout(LOAD_TIMEOUT):
                await self.page.goto(page_url(html), wait_until="load", timeout=0)
            try:
                # A module may still be fetching its data (top-level await)
                # before it defines renderFrame.
                await self.page.wait_for_load_state("networkidle", timeout=5000)
            except Exception as exc:
                print(f"networkidle: {exc}", file=sys.stderr)
            # Inner timeouts report first; the outer one catches a blocked
            # main thread.
            async with asyncio.timeout(READY_TIMEOUT + 35):
                problem = await self.page.evaluate(
                    "ms => window.__questVideo.ready(ms)", READY_TIMEOUT * 1000)
        except TimeoutError:
            raise RenderError(
                "page_load_timeout",
                f"{html} did not finish loading in time. Look for an endless loop in its "
                "scripts, or large images, fonts or data files that need to be smaller.",
            ) from None
        except Exception as exc:
            raise self._failure(exc, what) from exc
        if problem and problem["code"] == "video_ready_timeout":
            raise RenderError(
                "video_ready_timeout",
                f"window.videoReady did not resolve within {READY_TIMEOUT} s. Make sure the "
                "promise resolves; there is no network, so load everything from the workspace.")
        if problem:
            raise RenderError(
                "video_ready_failed", f"window.videoReady rejected: {problem['error']}")
        self._loaded = True

    async def _idle(self):
        while self._inflight:
            await asyncio.sleep(0.005)

    async def capture(self, index, t):
        """JPEG bytes of the frame at ``t`` seconds."""
        stage = "renderFrame"
        try:
            async with asyncio.timeout(FRAME_TIMEOUT):
                painted = self._painted
                error = await self.page.evaluate(
                    "([t, i]) => window.__questVideo.frame(t, i)", [t, index])
                if error is not None:
                    raise RenderError(
                        "render_frame_failed",
                        f"window.renderFrame({t:g}) threw at t = {t:.3f} s "
                        f"(frame {index}): {error}")
                stage = "the screenshot"
                data = None
                # A frame can be the first to need a CSS background or a
                # font; wait for the file and paint again.
                for _ in range(4):
                    if self._painted != painted:
                        painted = self._painted
                        await self._idle()
                        await self.page.evaluate("() => window.__questVideo.repaint()")
                    shot = await self._cdp.send("Page.captureScreenshot", {
                        "format": "jpeg", "quality": JPEG_QUALITY, "optimizeForSpeed": True})
                    data = shot["data"]
                    if self._painted == painted:
                        break
                return base64.b64decode(data)
        except RenderError:
            raise
        except TimeoutError:
            raise RenderError(
                "render_frame_timeout",
                f"The frame at t = {t:.3f} s (frame {index}) took longer than "
                f"{FRAME_TIMEOUT} s in {stage}. Make sure window.renderFrame returns, or that "
                "the promise it returns resolves, and that it does little work per frame.",
            ) from None
        except Exception as exc:
            raise self._failure(exc, f"drawing the frame at t = {t:.3f} s") from exc

    async def facts(self):
        try:
            async with asyncio.timeout(FRAME_TIMEOUT):
                return await self.page.evaluate("() => window.__questVideo.facts()")
        except Exception as exc:
            raise self._failure(exc, "finishing") from exc


class Encoder:
    """The FFmpeg process; ``write`` blocks while it is behind."""

    def __init__(self, process):
        self.process = process
        self._stderr = asyncio.create_task(process.stderr.read())

    @classmethod
    async def start(cls, command):
        return cls(await asyncio.create_subprocess_exec(
            *command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE))

    async def _failed(self):
        await self.process.wait()
        text = (await self._stderr).decode(errors="replace")
        print(text, file=sys.stderr)
        return RenderError(
            "encode_failed",
            f"FFmpeg failed (exit {self.process.returncode}): {text.strip()[-500:] or 'no output'}")

    async def write(self, _position, data):
        try:
            self.process.stdin.write(data)
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise await self._failed() from None

    async def finish(self):
        self.process.stdin.close()
        try:
            async with asyncio.timeout(ENCODE_FINISH_TIMEOUT):
                await self.process.wait()
        except TimeoutError:
            raise RenderError("encode_failed", "FFmpeg did not finish in time.") from None
        if self.process.returncode:
            raise await self._failed()


async def gray_pixels(jpeg):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-f", "mjpeg", "-i", "pipe:0",
        "-vf", "scale=480:-2:flags=area,format=gray", "-f", "rawvideo", "pipe:1",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    return (await process.communicate(jpeg))[0]


async def visibly_different(first, second):
    """Whether two JPEG frames differ by more than antialiasing noise."""
    if first == second:
        return False
    a, b = await asyncio.gather(gray_pixels(first), gray_pixels(second))
    return len(a) != len(b) or sum(abs(x - y) > 32 for x, y in zip(a, b)) > 8


class Renderer:
    def __init__(self, job, events, root=WORKSPACE):
        self.job = job
        self.events = events
        self.root = root
        self.warnings = Warnings()
        self.encoder = None
        self.partial = None
        self.committed = False
        self.tmp = tempfile.mkdtemp(prefix="quest-video-")

    def abort(self):
        """Synchronous cleanup, safe in a signal handler."""
        if self.encoder is not None and self.encoder.process.returncode is None:
            try:
                self.encoder.process.kill()
            except OSError:
                pass
        if self.partial is not None:
            try:
                os.unlink(self.partial)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _place(self, source):
        def on_partial(path):
            self.partial = path

        def on_commit():
            self.committed = True

        return place_output(self.root, self.job.output, source, on_partial, on_commit)

    async def run(self):
        job = self.job
        try:
            if read_workspace_file(self.root, job.html) is None:
                raise RenderError(
                    "html_not_found", f"{job.html} does not exist in the workspace.")
        except AssetTooLarge as exc:
            raise RenderError(
                "html_too_large", f"{exc}. Move embedded data into separate files.") from None
        check_output(self.root, job.output)  # before the work, not after it
        from playwright.async_api import async_playwright

        if job.mode == "render":
            indices = range(job.frame_count)
        else:
            indices = preview_indices(job.frame_count, job.frames)
        frames = [(i, i / job.fps) for i in indices]

        # Two pages per browser: screenshots of one browser queue up in its
        # single compositor process, so a second browser scales further than
        # more pages do.
        cpus = cpu_limit()
        page_count = max(1, min(cpus, 4, math.ceil(len(frames) / 3)))
        self.events.progress("loading", 0, page_count)
        # Never stopped: the process exits instead (see main).
        pw = await async_playwright().start()
        browsers = await asyncio.gather(*[
            pw.chromium.launch(args=CHROMIUM_ARGS) for _ in range(math.ceil(page_count / 2))])
        reads = asyncio.Semaphore(MAX_READS)
        pages = [Page(job, self.root, self.warnings, reads) for _ in range(page_count)]
        await asyncio.gather(*[
            page.open(browsers[i % len(browsers)]) for i, page in enumerate(pages)])

        if job.mode == "render":
            size, width, height = await self._video(pages, frames, cpus)
        else:
            size, width, height = await self._sheet(browsers[0], pages, frames)

        self.events.finish({
            "event": "done", "output": job.output, "width": width, "height": height,
            "frames": len(frames), "duration": round(job.frame_count / job.fps, 3),
            "bytes": size, "warnings": self.warnings.list(),
        })

    async def _capture(self, pages, frames, write):
        """Capture all frames, then look for the usual authoring mistakes."""
        total = len(frames)
        check_at = total // 3
        kept = None
        distinct = set()

        async def write_and_count(position, data):
            nonlocal kept
            if position == check_at:
                kept = data
            distinct.add(hash(data))
            await write(position, data)
            self.events.progress("frames", position + 1, total)

        self.events.progress("frames", 0, total)
        await capture_in_order(pages, frames, write_and_count, buffer=len(pages) * 2)

        facts = await pages[0].facts()
        if facts["media"]:
            self.warnings.add(MEDIA_WARNING)
        if not facts["animated"] and not facts["renderFrame"]:
            nothing = ("The page has no running CSS, Web or SVG animations and does not "
                       "define window.renderFrame, so ")
            self.warnings.add(nothing + (
                "every frame shows the same still picture." if len(distinct) == 1 else
                "what moves in it follows real time and plays at the wrong speed. Draw it from "
                "t in window.renderFrame."))
        elif total > 1 and len(distinct) == 1:
            self.warnings.add(
                "All captured frames are identical: nothing visible changes with t.")
        elif total > 1:
            index, t = frames[check_at]
            try:
                again = await pages[0].capture(index, t)
                changed = await visibly_different(kept, again)
            except RenderError as exc:
                print(f"re-rendering t={t}: {exc}", file=sys.stderr)
                changed = True
            if changed:
                self.warnings.add(
                    f"Rendering t = {t:.2f} s a second time gave a different picture, so frames "
                    "may flicker or be out of order. Compute everything from t: no state kept "
                    "between renderFrame calls, no timers, clocks or requestAnimationFrame.")

    async def _video(self, pages, frames, cpus):
        job = self.job
        destination = os.path.join(self.tmp, "out" + os.path.splitext(job.output)[1].lower())
        self.encoder = await Encoder.start(ffmpeg_command(job, destination, cpus))
        await self._capture(pages, frames, self.encoder.write)
        self.events.progress("encoding", 0, len(frames))
        await self.encoder.finish()
        size = self._place(destination)
        return size, job.width, job.height

    async def _sheet(self, browser, pages, frames):
        job = self.job
        jpegs = []

        async def keep(_position, data):
            jpegs.append(data)

        await self._capture(pages, frames, keep)
        layout = sheet_layout(len(frames), job.width, job.height)
        context = await browser.new_context(
            viewport={"width": layout.width, "height": layout.height}, device_scale_factor=1)
        page = await context.new_page()
        await page.set_content(sheet_html(layout, [t for _, t in frames], jpegs))
        destination = os.path.join(self.tmp, "sheet.png")
        await page.screenshot(path=destination, type="png")
        size = self._place(destination)
        return size, layout.width, layout.height


def main(argv):
    # Keep the real stdout for events; a stray print goes to stderr.
    events = Events(os.dup(1))
    os.dup2(2, 1)
    renderer = None

    def leave():
        # Without unwinding: a page stuck in a loop would block an orderly
        # browser shutdown. As the container's first process, this takes
        # every child down with it.
        if renderer is not None:
            renderer.abort()
        sys.stderr.flush()
        os._exit(0 if events.succeeded else 1)

    def on_signal(_signum, _frame):
        # Python runs this between two steps of the code below. Past the
        # point of no return let that code go on to its final event; masking
        # the signal would not do, the file-reading threads still get it.
        if events.finished or (renderer is not None and renderer.committed):
            return
        events.error("cancelled", "The render was stopped before it finished.")
        leave()

    async def work():
        nonlocal renderer
        try:
            if len(argv) != 2:
                raise RenderError("invalid_job", "Expected the job JSON as the only argument.")
            renderer = Renderer(parse_job(argv[1]), events)
            await renderer.run()
        except RenderError as exc:
            events.error(exc.code, exc.message)
        except Exception as exc:
            traceback.print_exc()
            events.error("internal_error", f"The renderer failed: {type(exc).__name__}: {exc}")
        leave()

    # Explicit handlers: a container's first process ignores signals it has
    # no handler for.
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    asyncio.run(work())


if __name__ == "__main__":
    main(sys.argv)
