"""The pure half of the in-container video renderer
(``video-render-agent.py``): job validation, frame times, path containment,
output placement, FFmpeg argv, contact-sheet layout, the event stream and the
ordered parallel capture. The browser half needs the image (Chromium,
Playwright, FFmpeg), which CI does not have.
"""

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "video-render-agent.py"


def _load():
    spec = importlib.util.spec_from_file_location("video_render_agent", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


agent = _load()


def _job(**changes):
    raw = {"mode": "render", "html": "videos/a/index.html", "output": "videos/a.mp4",
           "width": 1920, "height": 1080, "fps": 30, "duration": 12.5}
    raw.update(changes)
    return agent.parse_job(json.dumps(raw))


def test_valid_jobs():
    job = _job()
    assert (job.frame_count, job.width, job.fps) == (375, 1920, 30)
    assert _job(output="./x/../b.webm").output == "b.webm"
    assert _job(duration=0.01).frame_count == 1
    preview = _job(mode="preview", output="p.png", frames=9, width=1281)
    assert preview.frames == 9


@pytest.mark.parametrize("changes", [
    {"mode": "gif"}, {"html": "/etc/passwd.html"}, {"html": "../x.html"},
    {"html": "a/../../x.html"}, {"html": "a.txt"}, {"html": ""}, {"html": "a\0.html"},
    {"output": "a.mov"}, {"output": "../a.mp4"}, {"output": "a.png"},
    {"mode": "preview"}, {"mode": "preview", "output": "a.png"},
    {"mode": "preview", "output": "a.png", "frames": 0},
    {"width": 1921}, {"height": 0}, {"width": "1920"}, {"width": True}, {"width": 99999},
    {"width": 100.5}, {"fps": 0}, {"fps": float("nan")}, {"duration": -1},
    {"duration": float("inf")}, {"duration": 39_999, "fps": 60},
])
def test_invalid_jobs(changes):
    with pytest.raises(agent.RenderError) as caught:
        _job(**changes)
    assert caught.value.code == "invalid_job"


@pytest.mark.parametrize("text", ["", "{", "[]", "null"])
def test_job_that_is_not_an_object(text):
    with pytest.raises(agent.RenderError):
        agent.parse_job(text)


def test_preview_indices_span_first_to_last():
    assert agent.preview_indices(300, 9) == [0, 37, 75, 112, 150, 187, 224, 262, 299]
    assert agent.preview_indices(3, 9) == [0, 1, 2]
    assert agent.preview_indices(300, 1) == [0]
    assert agent.preview_indices(1, 9) == [0]


def test_workspace_reads_are_contained(tmp_path):
    root = tmp_path / "ws"
    (root / "d").mkdir(parents=True)
    (root / "d/a.json").write_bytes(b"{}")
    (tmp_path / "secret").write_bytes(b"s")
    (root / "out").symlink_to(tmp_path / "secret")
    (root / "in").symlink_to(root / "d/a.json")
    os.mkfifo(root / "fifo")
    assert agent.read_workspace_file(root, "d/a.json") == b"{}"
    assert agent.read_workspace_file(root, "/d/a.json") == b"{}"
    assert agent.read_workspace_file(root, "in") == b"{}"
    for bad in ("out", "../secret", "d/../../secret", "d", "", "missing", "fifo", "a\0b"):
        assert agent.read_workspace_file(root, bad) is None, bad
    # A sibling that shares the root's name as a prefix is outside.
    (tmp_path / "ws2").mkdir()
    assert agent.contained_path(root, "../ws2") is None


def test_urls_and_mime_types():
    assert agent.page_url("a b/ü#.html") == "http://video.local/a%20b/%C3%BC%23.html"
    assert agent.local_path_of(agent.page_url("a b/ü#.html")) == "a b/ü#.html"
    assert agent.local_path_of("http://video.local/x.js?v=1#h") == "x.js"
    for other in ("https://example.com/x.js", "http://video.local.evil.com/x",
                  "http://video.local:81/x", "ftp://video.local/x"):
        assert agent.local_path_of(other) is None, other
    assert agent.mime_type("m.MJS").startswith("text/javascript")
    assert agent.mime_type("f.woff2") == "font/woff2"
    assert agent.mime_type("x.unknownext") == "application/octet-stream"


def test_place_output_creates_parents_and_replaces(tmp_path):
    root, source = tmp_path / "ws", tmp_path / "src"
    root.mkdir()
    source.write_bytes(b"new")
    seen = []
    assert agent.place_output(root, "a/b/v.mp4", source, seen.append) == 3
    (root / "a/b/v.mp4").write_bytes(b"old content")
    agent.place_output(root, "a/b/v.mp4", source)
    assert (root / "a/b/v.mp4").read_bytes() == b"new"
    assert os.listdir(root / "a/b") == ["v.mp4"]
    assert os.path.dirname(seen[0]) == str(root / "a/b")
    assert len(seen) == 1


def test_place_output_refuses_links_and_non_files(tmp_path):
    root, source, victim = tmp_path / "ws", tmp_path / "src", tmp_path / "victim"
    root.mkdir()
    source.write_bytes(b"new")
    victim.write_bytes(b"keep")
    (root / "link.mp4").symlink_to(victim)
    (root / "dir.mp4").mkdir()
    (root / "file").write_bytes(b"x")
    (root / "away").symlink_to(tmp_path)
    for output in ("link.mp4", "dir.mp4", "file/v.mp4", "away/v.mp4"):
        with pytest.raises(agent.RenderError) as caught:
            agent.place_output(root, output, source)
        assert caught.value.code == "output_not_writable", output
    assert victim.read_bytes() == b"keep"
    assert not [n for n in os.listdir(root) if n.endswith(".partial")]


def test_place_output_removes_the_partial_file_on_failure(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    with pytest.raises(agent.RenderError):
        agent.place_output(root, "v.mp4", tmp_path / "missing")
    assert os.listdir(root) == []


def test_ffmpeg_commands():
    mp4 = agent.ffmpeg_command(_job(), "/tmp/o.mp4", 4)
    assert mp4[-1] == "/tmp/o.mp4" and "libx264" in mp4 and "+faststart" in mp4
    assert mp4[mp4.index("-framerate") + 1] == "30" and "-an" in mp4
    filters = mp4[mp4.index("-vf") + 1]
    assert "in_color_matrix=bt601" in filters and "out_color_matrix=bt709" in filters
    assert "format=yuv420p" in filters
    webm = agent.ffmpeg_command(_job(output="a.webm"), "/tmp/o.webm", 4)
    assert "libvpx-vp9" in webm and "-movflags" not in webm


@pytest.mark.parametrize("count,width,height,grid", [
    (9, 1920, 1080, (3, 3)), (9, 1080, 1920, (5, 2)), (1, 1920, 1080, (1, 1)),
    (64, 1920, 1080, None), (64, 4096, 16, None), (64, 16, 4096, None), (4, 100, 100, None),
])
def test_sheet_layout_fits(count, width, height, grid):
    layout = agent.sheet_layout(count, width, height)
    assert max(layout.width, layout.height) <= agent.SHEET_MAX_SIDE
    assert layout.columns * layout.rows >= count
    assert 1 <= layout.cell_width <= width and 1 <= layout.cell_height <= height
    if grid:
        assert (layout.columns, layout.rows) == grid


def test_warnings_are_deduplicated_capped_and_truncated():
    warnings = agent.Warnings()
    for i in range(30):
        warnings.add(f"w{i}")
        warnings.add(f"w{i}")
    warnings.add("x" * 1000)
    items = warnings.list()
    assert len(items) == agent.MAX_WARNINGS
    assert items[0] == "w0" and items[-1] == "... and 12 more warnings."
    long = agent.Warnings()
    long.add("x" * 1000)
    assert len(long.list()[0]) == agent.MAX_WARNING_CHARS


def test_events_throttle_and_end_once():
    read, write = os.pipe()
    clock = [0.0]
    events = agent.Events(write, clock=lambda: clock[0])
    events.progress("frames", 1, 9)
    events.progress("frames", 2, 9)  # throttled
    clock[0] = 1.5
    events.progress("frames", 3, 9)
    events.progress("encoding", 0, 9)  # a new stage is never throttled
    events.error("cancelled", "stop\n now")
    events.finish({"event": "done"})
    events.progress("encoding", 9, 9)
    os.close(write)
    with os.fdopen(read) as handle:
        lines = [json.loads(line) for line in handle]
    assert [(e["event"], e.get("done")) for e in lines] == [
        ("progress", 1), ("progress", 3), ("progress", 0), ("error", None)]
    assert lines[-1]["message"] == "stop now" and not events.succeeded


class _FakePage:
    """Captures with uneven delays; fails from frame ``bad`` on."""

    def __init__(self, ahead, delay, bad=None):
        self.ahead, self.delay, self.bad = ahead, delay, bad

    async def capture(self, index, t):
        self.ahead["now"] += 1
        self.ahead["max"] = max(self.ahead["max"], self.ahead["now"])
        await asyncio.sleep(self.delay * (index % 3))
        if self.bad is not None and index >= self.bad:
            raise agent.RenderError("render_frame_failed", str(index))
        return index


def test_capture_is_ordered_and_bounded():
    ahead = {"now": 0, "max": 0}
    written = []

    async def write(position, data):
        await asyncio.sleep(0.001)
        ahead["now"] -= 1
        written.append((position, data))

    async def run():
        pages = [_FakePage(ahead, d) for d in (0.0, 0.002, 0.004)]
        await asyncio.wait_for(
            agent.capture_in_order(pages, [(i, i / 30) for i in range(50)], write, 6), 20)

    asyncio.run(run())
    assert written == [(i, i) for i in range(50)]
    assert ahead["max"] <= 6


def test_capture_reports_the_earliest_failure():
    written = []

    async def write(position, data):
        written.append(data)

    async def run():
        ahead = {"now": 0, "max": 0}
        pages = [_FakePage(ahead, d, bad=10) for d in (0.0, 0.003, 0.006)]
        await asyncio.wait_for(
            agent.capture_in_order(pages, [(i, i / 30) for i in range(50)], write, 6), 20)

    with pytest.raises(agent.RenderError, match="^10$"):
        asyncio.run(run())
    assert written == list(range(10))


@pytest.mark.parametrize("argument,code", [
    ("nonsense", "invalid_job"),
    (json.dumps({"mode": "render", "html": "no-such.html", "output": "a.mp4", "width": 640,
                 "height": 360, "fps": 30, "duration": 1}), "html_not_found"),
])
def test_program_reports_errors_as_one_event(argument, code):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), argument], capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stderr
    [event] = [json.loads(line) for line in result.stdout.splitlines()]
    assert (event["event"], event["code"]) == ("error", code)


def test_oversized_files_are_refused_unread(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_ASSET_BYTES", 2 * 1024 * 1024)
    with open(tmp_path / "big.png", "wb") as handle:
        handle.truncate(2 * 1024 * 1024)
    assert len(agent.read_workspace_file(tmp_path, "big.png")) == 2 * 1024 * 1024
    with open(tmp_path / "big.png", "wb") as handle:
        handle.truncate(5 * 1024 * 1024)
    with pytest.raises(agent.AssetTooLarge, match="big.png is 5 MB, over the limit of 2 MB"):
        agent.read_workspace_file(tmp_path, "big.png")


# main() with the browser work replaced by placing a ready file, and a SIGTERM
# sent to itself at one chosen point.
_SIGNAL_DRIVER = """
import importlib.util, json, os, signal, sys
script, root, point = sys.argv[1:]
spec = importlib.util.spec_from_file_location("agent", script)
agent = importlib.util.module_from_spec(spec)
sys.modules["agent"] = agent
spec.loader.exec_module(agent)
stop = lambda: os.kill(os.getpid(), signal.SIGTERM)
real_write, real_replace, real_copy = os.write, os.replace, agent.shutil.copyfileobj

def write(fd, data):
    if point == "final event" and b'"done"' in data:
        stop()
    return real_write(fd, data)

def replace(a, b):
    real_replace(a, b)
    if point == "after rename":
        stop()

def copy(a, b, n):
    real_copy(a, b, n)
    if point == "copy":
        stop()

async def run(self):
    source = os.path.join(self.tmp, "x")
    open(source, "wb").write(b"new")
    size = self._place(source)
    self.events.finish({"event": "done", "bytes": size})

os.write, os.replace, agent.shutil.copyfileobj = write, replace, copy
agent.Renderer.run = run
agent.WORKSPACE = root
agent.Renderer.__init__.__defaults__ = (root,)
agent.main(["render", json.dumps({"mode": "render", "html": "a.html", "output": "v.mp4",
    "width": 640, "height": 360, "fps": 30, "duration": 1})])
"""


@pytest.mark.parametrize("point,event,content", [
    ("never", "done", b"new"), ("copy", "error", b"old"),
    ("after rename", "done", b"new"), ("final event", "done", b"new"),
])
def test_sigterm_agrees_with_the_output_file(tmp_path, point, event, content):
    (tmp_path / "v.mp4").write_bytes(b"old")
    result = subprocess.run(
        [sys.executable, "-c", _SIGNAL_DRIVER, str(SCRIPT), str(tmp_path), point],
        capture_output=True, text=True, timeout=60)
    [last] = [json.loads(line) for line in result.stdout.splitlines()]
    assert last["event"] == event, result.stderr
    assert result.returncode == (0 if event == "done" else 1)
    assert (tmp_path / "v.mp4").read_bytes() == content
    assert os.listdir(tmp_path) == ["v.mp4"]
