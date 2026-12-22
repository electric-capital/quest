"""FFmpeg in the sandbox images: the Dockerfile's shared ``base`` stage
installs it once for both, and the model-facing instructions carry the limits
that keep an encode inside the container's memory (ffmpeg's default thread
count follows the host's CPUs and gets it OOM-killed)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MP4_FLAGS = "-pix_fmt yuv420p -movflags +faststart"


class TestImage:
    def test_ffmpeg_is_in_the_shared_base_stage(self):
        text = (ROOT / "Dockerfile.script-runner").read_text()
        installs = re.findall(
            r"apt-get install -y --no-install-recommends ffmpeg\b", text)
        assert len(installs) == 1
        assert text.index(installs[0]) < text.index("FROM base AS")

    def test_ffmpeg_has_its_own_layer_after_libreoffice(self):
        text = (ROOT / "Dockerfile.script-runner").read_text()
        assert text.index("COPY script-runner-soffice.sh") < text.index(
            "--no-install-recommends ffmpeg")


class TestInstructions:
    def test_workspace_skill_covers_ffmpeg(self):
        from chat.system_skills.catalog import _workspace_content
        text = _workspace_content("http://localhost", "")
        assert "`ffmpeg` / `ffprobe`" in text
        assert "1 CPU, 512 MB" in text
        assert MP4_FLAGS in text
        assert "720p or lower" in text and "-preset veryfast" in text
        assert "generates\nspeech or music" in text
        # The example limits the decoder and the encoder, the animation the
        # encoder.
        example = next(l for l in text.splitlines() if '["ffmpeg", ' in l)
        assert example.count('"-threads", "2"') == 2
        assert example.index('"-threads"') < example.index('"-i"')
        writer = next(l for l in text.splitlines() if "FFMpegWriter(" in l)
        assert '"-threads", "2"' in writer

    def test_workspace_skill_states_the_real_limits(self):
        from chat.gemini_api.constants import SCRIPT_RUNNER_MAX_TIMEOUT
        from chat.system_skills.catalog import _workspace_content
        sandbox = (ROOT / "chat/gemini_api/tool_handlers/sandbox.py").read_text()
        assert '"--memory=512m"' in sandbox and '"--cpus=1"' in sandbox
        text = _workspace_content("http://localhost", "")
        assert f"at most\n{SCRIPT_RUNNER_MAX_TIMEOUT} s" in text
        assert f"timeout={SCRIPT_RUNNER_MAX_TIMEOUT}" in text

    def test_private_prompts_point_at_the_skill(self):
        from chat.gemini_api.system_prompt import (
            get_sub_agent_system_prompt,
            get_system_prompt,
        )
        kwargs = dict(base_url="http://localhost", connected_services={})
        for prompt in (
            get_system_prompt("KEY", **kwargs),
            get_sub_agent_system_prompt("Agent", "KEY", **kwargs),
        ):
            line = next(l for l in prompt.splitlines() if "`ffmpeg`" in l)
            assert "system:workspace" in line
            # The flags live in the skill, not in every run's prompt.
            assert "yuv420p" not in prompt

    def test_public_prompt_states_the_flags_itself(self):
        # The public prompt lists no system:workspace skill to point at.
        from chat.gemini_api.system_prompt import get_public_project_system_prompt
        prompt = get_public_project_system_prompt()
        assert "system:workspace" not in prompt
        line = next(l for l in prompt.splitlines() if "`ffmpeg`" in l)
        assert "-threads 2" in line and MP4_FLAGS in line
