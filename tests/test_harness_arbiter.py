import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import translate_srt as t
from subtitle_translation import cli
from subtitle_translation.chapters import Chapter
from subtitle_translation.harness.arbiter import (
    import_verified_bundle,
    run_commit_review,
    run_verify_bundle,
    write_translated_metadata,
)
from subtitle_translation.harness.bundle import prepare_job_bundle, verify_input_integrity
from subtitle_translation.source_review import SourceUnit, load_review


def _write_sample_whisper_json(directory: Path) -> Path:
    path = directory / "sample.json"
    payload = {
        "language": "en",
        "segments": [
            {
                "start": 0.0,
                "end": 3.5,
                "text": "Welcome back to Pie thon pep eight.",
                "words": [
                    {"word": "Welcome", "start": 0.0, "end": 0.5},
                    {"word": "back", "start": 0.5, "end": 0.9},
                    {"word": "to", "start": 0.9, "end": 1.1},
                    {"word": "Pie", "start": 1.1, "end": 1.6},
                    {"word": "thon", "start": 1.6, "end": 2.0},
                    {"word": "pep", "start": 2.0, "end": 2.6},
                    {"word": "eight.", "start": 2.6, "end": 3.5},
                ],
            },
            {
                "start": 3.6,
                "end": 7.2,
                "text": "It defines the official style guide for Python code.",
                "words": [
                    {"word": "It", "start": 3.6, "end": 3.9},
                    {"word": "defines", "start": 3.9, "end": 4.4},
                    {"word": "the", "start": 4.4, "end": 4.6},
                    {"word": "official", "start": 4.6, "end": 5.2},
                    {"word": "style", "start": 5.2, "end": 5.7},
                    {"word": "guide", "start": 5.7, "end": 6.1},
                    {"word": "for", "start": 6.1, "end": 6.3},
                    {"word": "Python", "start": 6.3, "end": 6.8},
                    {"word": "code.", "start": 6.8, "end": 7.2},
                ],
            },
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class HarnessArbiterTests(unittest.TestCase):
    def _create_bundle(
        self,
        directory: Path,
        *,
        mfa_enabled: bool = True,
        split_enabled: bool = True,
        part_size: int = 1,
        proofread_prompt: str = "",
        source_lang_code: str = "en",
        target_lang_code: str = "zh",
        source_lang_name: str = "English",
        target_lang_name: str = "Chinese",
    ):
        source_path = _write_sample_whisper_json(directory)
        source = t.load_transcript(str(source_path))
        units = [
            SourceUnit(id=s.index, text=s.text, start=s.start, end=s.end, source_id=f"whisperx:{s.index}")
            for s in source.segments
        ]
        chapters = [Chapter(id=1, start_time=0.0, title="Intro"), Chapter(id=2, start_time=65.9, title="Style Guide")]
        job_dir = prepare_job_bundle(
            project_dir=directory,
            source_json_path=source_path,
            source_units=units,
            source_lang_code=source_lang_code,
            target_lang_code=target_lang_code,
            source_lang_name=source_lang_name,
            target_lang_name=target_lang_name,
            mfa_enabled=mfa_enabled,
            split_enabled=split_enabled,
            skip_knowledge=False,
            glossary_prompt="Build glossary.",
            translate_prompt="Translate subtitles.",
            split_prompt="Split naturally.",
            proofread_prompt=proofread_prompt,
            metadata={"title": "PEP 8 Guide", "url": "https://example.com/v", "description": "About PEP 8", "tags": ["python"]},
            chapters=chapters,
            sentence_part_size=part_size,
        )
        return source_path, source, chapters, job_dir

    def test_bundle_hides_timestamps_and_detects_input_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, job_dir = self._create_bundle(Path(tmp))
            raw_asr = json.loads((job_dir / "input" / "raw_asr.json").read_text(encoding="utf-8"))
            self.assertEqual(set(raw_asr["units"][0]), {"id", "text"})
            meta = json.loads((job_dir / "input" / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["chapters"], [{"id": 1, "title": "Intro"}, {"id": 2, "title": "Style Guide"}])

            verify_input_integrity(job_dir)
            (job_dir / "input" / "raw_asr.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_input_integrity(job_dir)

    def test_commit_review_rejects_local_edit_violation_and_fallback_glossary(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, job_dir = self._create_bundle(Path(tmp))
            (job_dir / "out" / "glossary.md").write_text(f"{t.GLOSSARY_FALLBACK_MARKER}\n## fallback", encoding="utf-8")
            (job_dir / "out" / "source_review.json").write_text(
                json.dumps(
                    {
                        "edits": [
                            {
                                "id": 1,
                                "en": "pep eight Pie thon Welcome back to.",
                                "basis": "readability",
                                "reason": "reordered",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            report = run_commit_review(job_dir)
            self.assertFalse(report["ok"])
            codes = {e["code"] for e in report["errors"]}
            self.assertIn("fallback_glossary", codes)
            self.assertIn("review_validation_failed", codes)

    def test_full_two_gate_roundtrip_and_import_to_pending_mfa_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, source, chapters, job_dir = self._create_bundle(root, mfa_enabled=True, split_enabled=True, part_size=1)
            (job_dir / "out" / "glossary.md").write_text("# Glossary\n- PEP 8: Python 官方风格指南\n", encoding="utf-8")
            (job_dir / "out" / "source_review.json").write_text(
                json.dumps(
                    {
                        "edits": [
                            {
                                "id": 1,
                                "en": "Welcome back to Python PEP 8.",
                                "basis": "context",
                                "reason": "Fix ASR homophone Pie thon pep eight -> Python PEP 8",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = cli.main(["_harness-tool", "commit-review", "--job-dir", str(job_dir)])
            self.assertEqual(exit_code, 0)
            commit_out = json.loads(stdout.getvalue())
            self.assertTrue(commit_out["ok"])
            self.assertEqual(commit_out["sentence_count"], 2)
            self.assertEqual(len(commit_out["parts"]), 2)

            # Part 1 and Part 2 outputs
            (job_dir / "out" / "subtitles_part_001.json").write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "id": 1,
                                "zh": "欢迎回到 Python PEP 8",
                                "source_parts": ["Welcome back to", "Python PEP 8."],
                                "target_parts": ["欢迎回到", "Python PEP 8"],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_dir / "out" / "subtitles_part_002.json").write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "id": 2,
                                "zh": "它定义了 Python 代码的官方风格指南",
                                "source_parts": ["It defines the official style guide", "for Python code."],
                                "target_parts": ["它定义了官方风格指南", "适用于 Python 代码"],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_dir / "out" / "metadata.json").write_text(
                json.dumps(
                    {
                        "title": "PEP 8 指南",
                        "description": "关于 PEP 8",
                        "tags": ["Python"],
                        "chapters": [{"id": 1, "title": "简介"}, {"id": 2, "title": "风格指南"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            stdout2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2):
                verify_code = cli.main(["_harness-tool", "verify-bundle", "--job-dir", str(job_dir)])
            self.assertEqual(verify_code, 0)
            verify_out = json.loads(stdout2.getvalue())
            self.assertTrue(verify_out["ok"])
            self.assertEqual(verify_out["event_count"], 4)

            ctx = t.TranscriptContext.from_json(str(source_path), "", "en", "zh")
            imported = import_verified_bundle(
                job_dir,
                source,
                ctx,
                {"backend": "harness", "provider": "antigravity", "model": "gemini-4-neon-high"},
            )
            self.assertTrue(imported.text_checkpoint.is_file())
            self.assertEqual(len(imported.transcript.segments), 2)
            self.assertEqual(imported.transcript.segments[0].text, "Welcome back to Python PEP 8.")
            self.assertEqual(imported.transcript.segments[0].split_status, t.SplitStatus.OK)
            for seg in imported.transcript.segments:
                self.assertEqual(seg.segment_timing["quality"], "pending")
                self.assertTrue(seg.translation_key)
                self.assertTrue(seg.event_plan_key)
                for ev in seg.split_events:
                    self.assertIsNone(ev.start)
                    self.assertIsNone(ev.end)
                    self.assertEqual(len(ev.id), 24)
            # Immutable source_review pointer is published and valid.
            self.assertIsNotNone(imported.review)
            pointer = root / "sample.source_review.json"
            self.assertTrue(pointer.is_file())
            loaded_review = load_review(
                pointer,
                imported.review["input_sha256"],
                Path(ctx.glossary).read_text(encoding="utf-8"),
                [
                    SourceUnit(id=s.index, text=s.text, start=s.start, end=s.end, source_id=f"whisperx:{s.index}")
                    for s in source.segments
                ],
            )
            self.assertIsNotNone(loaded_review)

            # Metadata output uses floored original chapter timestamps (65.9 -> 00:01:05).
            desc_path = write_translated_metadata(ctx, imported.translated_metadata, chapters)
            self.assertIsNotNone(desc_path)
            desc_content = Path(desc_path).read_text(encoding="utf-8")
            self.assertIn("00:00:00 简介", desc_content)
            self.assertIn("00:01:05 风格指南", desc_content)

    def test_verify_bundle_catches_source_span_mismatch_and_glossary_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, job_dir = self._create_bundle(Path(tmp), mfa_enabled=True, split_enabled=True, part_size=10)
            (job_dir / "out" / "glossary.md").write_text("# Glossary\n- PEP 8: PEP 8\n", encoding="utf-8")
            (job_dir / "out" / "source_review.json").write_text(json.dumps({"edits": []}), encoding="utf-8")
            self.assertTrue(run_commit_review(job_dir)["ok"])

            # Bad source_parts (skips a word) and placeholder translation
            (job_dir / "out" / "subtitles_part_001.json").write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "id": 1,
                                "zh": "欢迎回来",
                                "source_parts": ["Welcome", "pep eight."],
                                "target_parts": ["欢迎", "pep 8"],
                            },
                            {
                                "id": 2,
                                "zh": "TODO",
                                "source_parts": ["It defines the official style guide for Python code."],
                                "target_parts": ["..."],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (job_dir / "out" / "metadata.json").write_text(
                json.dumps({"title": "T", "description": "D", "tags": [], "chapters": [{"id": 1, "title": "A"}]}),
                encoding="utf-8",
            )
            report = run_verify_bundle(job_dir)
            self.assertFalse(report["ok"])
            codes = {e["code"] for e in report["errors"]}
            self.assertIn("source_range_error", codes)
            self.assertIn("placeholder_translation", codes)
            self.assertIn("missing_chapter_ids", codes)

            # Mutating glossary after commit-review must also be caught.
            (job_dir / "out" / "glossary.md").write_text("# Glossary changed", encoding="utf-8")
            drift = run_verify_bundle(job_dir)
            self.assertFalse(drift["ok"])
            self.assertIn("glossary_changed_after_commit", {e["code"] for e in drift["errors"]})

    def test_bundle_includes_proofread_prompt_digests_and_anti_translationese_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sub in ("plain", "pr1", "pr2"):
                (root / sub).mkdir()
            _, _, _, job_plain = self._create_bundle(root / "plain", proofread_prompt="   \n")
            _, _, _, job_pr1 = self._create_bundle(root / "pr1", proofread_prompt="Polish target phrasing v1.")
            _, _, _, job_pr2 = self._create_bundle(root / "pr2", proofread_prompt="Polish target phrasing v2.")

            # Whitespace-only proofread_prompt is omitted for backward compatibility.
            self.assertFalse((job_plain / "input" / "prompts" / "proofread_prompt.md").exists())
            plain_manifest = json.loads((job_plain / "job_manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("proofread", plain_manifest["prompt_digests"])

            # Non-empty proofread_prompt is written read-only, hashed into identity and manifest, and integrity-checked.
            pr_file = job_pr1 / "input" / "prompts" / "proofread_prompt.md"
            self.assertTrue(pr_file.is_file())
            self.assertEqual(pr_file.read_text(encoding="utf-8"), "Polish target phrasing v1.")
            m1 = json.loads((job_pr1 / "job_manifest.json").read_text(encoding="utf-8"))
            m2 = json.loads((job_pr2 / "job_manifest.json").read_text(encoding="utf-8"))
            self.assertIn("proofread", m1["prompt_digests"])
            self.assertIn("prompts/proofread_prompt.md", m1["input_digests"])
            self.assertNotEqual(m1["job_identity"], plain_manifest["job_identity"])
            self.assertNotEqual(m1["job_identity"], m2["job_identity"])

            task_md = (job_pr1 / "TASK.md").read_text(encoding="utf-8")
            self.assertIn("Subagent Prompt Forwarding Rule", task_md)
            self.assertIn("`input/prompts/proofread_prompt.md`", task_md)
            self.assertIn("Natural Target-Language Flow (Anti-Translationese)", task_md)
            self.assertIn("Phase 2.5: Standalone Target-Language Read-Through & Polish (Required)", task_md)
            self.assertIn("ignore any legacy source-text editing instructions", task_md)
            self.assertIn("Never modify `source_parts`", task_md)
            self.assertIn("Phase 3: Final Verification Gate", task_md)

            # Tampering with input/prompts/proofread_prompt.md must fail integrity check.
            verify_input_integrity(job_pr1)
            pr_file.write_text("tampered", encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_input_integrity(job_pr1)

    def test_bundle_task_markdown_handles_no_split_and_arbitrary_language_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, _, job_dir = self._create_bundle(
                root,
                split_enabled=False,
                proofread_prompt="Polish French subtitles.",
                source_lang_code="ja",
                target_lang_code="fr",
                source_lang_name="Japanese",
                target_lang_name="French",
            )
            task_md = (job_dir / "TASK.md").read_text(encoding="utf-8")
            self.assertIn("`input/prompts/translate_prompt.md` and `input/prompts/proofread_prompt.md`", task_md)
            self.assertNotIn("`input/prompts/split_prompt.md`", task_md)
            self.assertNotIn("source_parts", task_md)
            self.assertIn("natural, idiomatic French", task_md)
            self.assertIn("Phase 2.5: Standalone Target-Language Read-Through & Polish (Required)", task_md)


if __name__ == "__main__":
    unittest.main()
