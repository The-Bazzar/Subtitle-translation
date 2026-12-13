import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import batch_runtime
import translate_srt as t
from subtitle_translation import pipeline, windowed_mfa
from subtitle_translation.config import ProjectConfig
from subtitle_translation.harness.adapter import HarnessRunResult, HarnessRuntimeInfo
from subtitle_translation.harness.antigravity import AntigravityAdapter
from subtitle_translation.harness.arbiter import run_commit_review
from subtitle_translation.harness.codex import CodexAdapter
from subtitle_translation.harness.deepseek import DeepSeekHarnessAdapter
from subtitle_translation.harness.runner import resolve_harness_adapter, run_harness_semantic_workflow


def _make_project(root: Path) -> tuple[Path, Path, Path]:
    source = root / "video.json"
    source.write_text(
        json.dumps(
            {
                "language": "en",
                "segments": [
                    {
                        "start": 0.0,
                        "end": 2.0,
                        "text": "Hello world.",
                        "words": [
                            {"word": "Hello", "start": 0.0, "end": 0.8},
                            {"word": "world.", "start": 0.9, "end": 2.0},
                        ],
                    },
                    {
                        "start": 2.1,
                        "end": 4.2,
                        "text": "This is a test.",
                        "words": [
                            {"word": "This", "start": 2.1, "end": 2.5},
                            {"word": "is", "start": 2.5, "end": 2.8},
                            {"word": "a", "start": 2.8, "end": 3.0},
                            {"word": "test.", "start": 3.0, "end": 4.2},
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    video = root / "video.mkv"
    video.write_bytes(b"fake-video")
    template = root / "template.ass"
    template.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: bi-en,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n"
        "Style: bi-zh,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n",
        encoding="utf-8",
    )
    return source, video, template


class _FakeRepairingAdapter:
    provider = "antigravity"

    def __init__(self):
        self.calls = []

    def preflight(self, config):
        return HarnessRuntimeInfo("antigravity", "agy", "1.5.27", "gemini-4-neon-high", "high")

    def identity(self, config, runtime=None):
        return {"backend": "harness", "provider": "antigravity", "model": "gemini-4-neon-high", "effort": "high"}

    def run_job(self, job_dir, prompt, config, *, resume_conversation_id=None, timeout_seconds=1800.0, admission_guard=None):
        self.calls.append((resume_conversation_id, prompt))
        if len(self.calls) == 1:
            # First turn commits review, but intentionally leaves sentence #2 missing.
            (job_dir / "out" / "glossary.md").write_text("# Glossary\n- test: 测试\n", encoding="utf-8")
            (job_dir / "out" / "source_review.json").write_text(json.dumps({"edits": []}), encoding="utf-8")
            assert run_commit_review(job_dir)["ok"]
            (job_dir / "out" / "subtitles_part_001.json").write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "id": 1,
                                "zh": "你好世界",
                                "source_parts": ["Hello world."],
                                "target_parts": ["你好世界"],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return HarnessRunResult(exit_code=0, conversation_id="conv-repair-1")

        # Second turn fixes missing sentence #2 on resume.
        (job_dir / "out" / "subtitles_part_001.json").write_text(
            json.dumps(
                {
                    "items": [
                        {
                            "id": 1,
                            "zh": "你好世界",
                            "source_parts": ["Hello world."],
                            "target_parts": ["你好世界"],
                        },
                        {
                            "id": 2,
                            "zh": "这是一个测试",
                            "source_parts": ["This is", "a test."],
                            "target_parts": ["这是", "一个测试"],
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return HarnessRunResult(exit_code=0, conversation_id="conv-repair-1")


class HarnessIntegrationTests(unittest.TestCase):
    def test_runner_resumes_and_recovers_from_local_verification_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, _, _ = _make_project(root)
            source = t.load_transcript(str(source_path))
            ctx = t.TranscriptContext.from_json(str(source_path), "", "en", "zh")
            adapter = _FakeRepairingAdapter()
            config = ProjectConfig(root, {"SEMANTIC_BACKEND": "harness", "HARNESS_PROVIDER": "antigravity"})

            with patch("subtitle_translation.harness.runner.resolve_harness_adapter", return_value=adapter):
                outcome = run_harness_semantic_workflow(
                    source, ctx, config, mfa_enabled=True, split_enabled=True, skip_knowledge=False
                )
            self.assertEqual(len(adapter.calls), 2)
            self.assertIsNone(adapter.calls[0][0])
            self.assertEqual(adapter.calls[1][0], "conv-repair-1")
            self.assertIn("missing_ids", adapter.calls[1][1])
            self.assertEqual(len(outcome.imported.transcript.segments), 2)
            self.assertTrue(Path(ctx.glossary).is_file())

    def test_translate_main_harness_hands_off_to_windowed_mfa_and_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, video_path, template_path = _make_project(root)
            adapter = _FakeRepairingAdapter()

            def fake_finish_timing(transcript, review, media, runtime, config, ctx, video, scene_options, skip_scenes, force, guard):
                for seg in transcript.segments:
                    seg.segment_timing = {"quality": "aligned", "basis": "mfa_words", "text_planned": True}
                    step = (seg.end - seg.start) / len(seg.split_events)
                    for idx, ev in enumerate(seg.split_events):
                        ev.start = round(seg.start + idx * step, 3)
                        ev.end = round(seg.start + (idx + 1) * step, 3)
                marker = root / ".asr_work" / "text_events" / "timed.json"
                marker.parent.mkdir(parents=True, exist_ok=True)
                return transcript, marker, "timed-key-1"

            with patch.object(t, "load_env", return_value={}), \
                 patch("subtitle_translation.mfa.MfaRuntime.for_project", return_value=object()), \
                 patch("subtitle_translation.harness.runner.resolve_harness_adapter", return_value=adapter), \
                 patch.object(windowed_mfa, "finish_timing", side_effect=fake_finish_timing) as finish:
                code = t.main(
                    [str(source_path), "--video", str(video_path), "--template", str(template_path)],
                    stage_overrides={
                        "SEMANTIC_BACKEND": "harness",
                        "HARNESS_PROVIDER": "antigravity",
                        "MFA_ENABLED": "1",
                        "PROOFREAD": "0",
                    },
                )
            self.assertEqual(code, 0)
            finish.assert_called_once()
            self.assertTrue((root / "video.beautified.json").is_file())
            self.assertTrue((root / "video.en-zh.ass").is_file())
            self.assertTrue((root / "video.split.zh.srt").is_file())

    def test_translate_main_harness_works_with_mfa_disabled_asr_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, video_path, template_path = _make_project(root)
            adapter = _FakeRepairingAdapter()

            with patch.object(t, "load_env", return_value={}), \
                 patch("subtitle_translation.harness.runner.resolve_harness_adapter", return_value=adapter):
                code = t.main(
                    [str(source_path), "--video", str(video_path), "--template", str(template_path)],
                    stage_overrides={
                        "SEMANTIC_BACKEND": "harness",
                        "HARNESS_PROVIDER": "antigravity",
                        "MFA_ENABLED": "0",
                        "PIPELINE_SKIP_SCENE_DETECTION": "1",
                        "PROOFREAD": "0",
                    },
                )
            self.assertEqual(code, 0)
            bilingual = (root / "video.en-zh.ass").read_text(encoding="utf-8")
            self.assertIn("你好世界", bilingual)
            self.assertIn("一个测试", bilingual)

    def test_pipeline_and_batch_stage_plans_and_preflight_errors(self):
        args = pipeline.build_parser().parse_args(["https://example.com/v"])
        args.mfa = True
        args.semantic_backend = "harness"
        args.harness_provider = "antigravity"
        plan = pipeline.pipeline_stage_plan(args)
        self.assertIn("harness(antigravity)", plan)
        self.assertIn("mfa", plan)

        bplan = batch_runtime.batch_stage_plan(
            False, {"SEMANTIC_BACKEND": "harness", "HARNESS_PROVIDER": "antigravity", "MFA_ENABLED": "1"}
        )
        self.assertIn("harness(antigravity)", bplan)
        self.assertIn("mfa", bplan)

        with patch.object(t, "load_env", return_value={}), patch("sys.stderr", io.StringIO()), \
             self.assertRaises(SystemExit) as bad_backend:
            t.main(["missing.json"], stage_overrides={"SEMANTIC_BACKEND": "bogus"})
        self.assertEqual(bad_backend.exception.code, 2)

        with patch.object(t, "load_env", return_value={}), patch("sys.stderr", io.StringIO()), \
             self.assertRaises(SystemExit) as bad_timeout:
            t.main(["missing.json"], stage_overrides={"SEMANTIC_BACKEND": "harness", "HARNESS_TIMEOUT": "0"})
        self.assertEqual(bad_timeout.exception.code, 2)

    def test_env_example_contains_common_harness_keys_and_omits_advanced_or_dead_keys(self):
        example = (Path(__file__).resolve().parents[1] / "core" / "subtitle_translation" / "examples" / ".env.example").read_text(
            encoding="utf-8"
        )
        for key in (
            "SEMANTIC_BACKEND=api",
            "HARNESS_PROVIDER=antigravity",
            "HARNESS_MODEL=",
            "HARNESS_EFFORT=",
        ):
            self.assertIn(key, example)
        for omitted in (
            "HARNESS_TIMEOUT=",
            "HARNESS_SENTENCE_PART_SIZE=",
            "AGY_PATH_WIN=",
            "CODEX_PATH_WIN=",
            "DSH_PATH_WIN=",
            "BURN_BACKEND=",
            "BURN_OVC=",
            "PYTHON_PATH_WIN=",
            "EMBEDDING_STORE=",
            "OLLAMA_API_KEY=",
        ):
            self.assertNotIn(omitted, example)

    def test_resolve_harness_adapter_supports_all_three_vendors_and_rejects_unknown(self):
        root = Path.cwd()
        self.assertIsInstance(resolve_harness_adapter(ProjectConfig(root, {"HARNESS_PROVIDER": "antigravity"})), AntigravityAdapter)
        self.assertIsInstance(resolve_harness_adapter(ProjectConfig(root, {"HARNESS_PROVIDER": "codex"})), CodexAdapter)
        self.assertIsInstance(resolve_harness_adapter(ProjectConfig(root, {"HARNESS_PROVIDER": "deepseek"})), DeepSeekHarnessAdapter)
        with self.assertRaises(ValueError):
            resolve_harness_adapter(ProjectConfig(root, {"HARNESS_PROVIDER": "unknown-vendor"}))

    def test_runner_bundles_rendered_proofread_prompt_and_forwards_polish_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, _, _ = _make_project(root)
            source = t.load_transcript(str(source_path))
            ctx = t.TranscriptContext.from_json(str(source_path), "", "en", "zh")
            adapter = _FakeRepairingAdapter()
            config = ProjectConfig(root, {"SEMANTIC_BACKEND": "harness", "HARNESS_PROVIDER": "antigravity"})

            def fake_load_prompt(name, fallback):
                if name == "proofread_prompt":
                    return "Polish ${SOURCE_LANG} -> ${TARGET_LANG} fluently."
                return fallback

            with patch("subtitle_translation.harness.runner.resolve_harness_adapter", return_value=adapter), \
                 patch.object(t, "load_prompt", side_effect=fake_load_prompt):
                outcome = run_harness_semantic_workflow(
                    source, ctx, config, mfa_enabled=True, split_enabled=True, skip_knowledge=False
                )

            proofread_path = outcome.job_dir / "input" / "prompts" / "proofread_prompt.md"
            self.assertTrue(proofread_path.is_file())
            self.assertEqual(proofread_path.read_text(encoding="utf-8"), "Polish English -> Chinese fluently.")
            manifest = json.loads((outcome.job_dir / "job_manifest.json").read_text(encoding="utf-8"))
            self.assertIn("proofread", manifest["prompt_digests"])
            initial_prompt = adapter.calls[0][1]
            self.assertIn("proofread_prompt.md", initial_prompt)
            self.assertIn("Phase 2.5", initial_prompt)
            self.assertIn("subagents", initial_prompt)


if __name__ == "__main__":
    unittest.main()
