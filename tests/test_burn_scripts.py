import pathlib
import tempfile
import unittest
from unittest import mock

from subtitle_translation.config import ProjectConfig
from subtitle_translation.process import CommandResult
from subtitle_translation.stages import burn_video


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class BurnStageTests(unittest.TestCase):
    def test_wrappers_forward_only_project_arguments(self):
        for name in ("ffmpeg-burn", "mpv-burn"):
            for suffix in ("ps1", "sh"):
                content = (SCRIPTS / f"{name}.{suffix}").read_text(encoding="utf-8")
                with self.subTest(wrapper=f"{name}.{suffix}"):
                    self.assertIn("burn", content)
                    self.assertNotIn("--backend", content)

    def test_ffmpeg_burn_uses_h265_and_opus_with_nvenc_and_cpu_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            video = root / "video.mkv"
            subtitle = root / "video.ass"
            output = root / "burned.mkv"
            video.write_bytes(b"video")
            subtitle.write_text("ass", encoding="utf-8")

            seen_cmds = []

            def fake_run(command, **kwargs):
                seen_cmds.append(list(command))
                if "hevc_nvenc" in command:
                    return CommandResult(tuple(command), 1)
                output.write_bytes(b"burned")
                return CommandResult(tuple(command), 0)

            with mock.patch("subtitle_translation.stages.ProjectConfig.resolve_tool", return_value="ffmpeg"), \
                 mock.patch("subtitle_translation.stages._has_nvidia", return_value=True), \
                 mock.patch("subtitle_translation.stages._has_encoder", return_value=True), \
                 mock.patch("subtitle_translation.stages._source_bitrate_kbps", return_value=1000), \
                 mock.patch("subtitle_translation.stages.run_command", side_effect=fake_run):
                result = burn_video(
                    video,
                    subtitle,
                    ProjectConfig(root, {"FFMPEG_PATH": "ffmpeg", "BURN_RES": "1920x1080"}),
                )
        self.assertTrue(result.success)
        self.assertEqual(len(seen_cmds), 2)
        self.assertEqual(seen_cmds[0][seen_cmds[0].index("-c:v") + 1], "hevc_nvenc")
        self.assertEqual(seen_cmds[0][seen_cmds[0].index("-c:a") + 1], "libopus")
        self.assertEqual(seen_cmds[1][seen_cmds[1].index("-c:v") + 1], "libx265")
        self.assertEqual(seen_cmds[1][seen_cmds[1].index("-c:a") + 1], "libopus")
        self.assertIn("scale=1920:1080", seen_cmds[1][seen_cmds[1].index("-vf") + 1])


if __name__ == "__main__":
    unittest.main()
