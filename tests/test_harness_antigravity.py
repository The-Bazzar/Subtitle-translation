import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subtitle_translation.config import ProjectConfig
from subtitle_translation.harness.adapter import sanitized_subprocess_env
from subtitle_translation.harness.antigravity import (
    AntigravityAdapter,
    AntigravityStreamConsumer,
    build_session_settings,
    parse_stream_jsonl,
)
from subtitle_translation.harness.display import HarnessStreamDisplay, summarize_thought
from subtitle_translation.process import CommandResult, run_command


class AntigravityAdapterTests(unittest.TestCase):
    def test_sanitized_env_strips_unrelated_api_keys(self):
        env = sanitized_subprocess_env(
            {
                "PATH": "/usr/bin",
                "OPENAI_API_KEY": "sk-openai",
                "DEEPSEEK_API_KEY": "sk-ds",
                "TAVILY_API_KEY": "tvly-1",
                "CUSTOM_VENDOR_API_KEY": "secret",
                "HF_TOKEN": "hf_123",
                "HOME": "/home/user",
            }
        )
        self.assertIn("PATH", env)
        self.assertIn("HOME", env)
        for secret in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "TAVILY_API_KEY", "CUSTOM_VENDOR_API_KEY", "HF_TOKEN"):
            self.assertNotIn(secret, env)

    def test_parse_stream_jsonl_extracts_conversation_tools_usage_and_denials(self):
        stream = "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": "conv-1", "init": {"model": "gemini-4-neon-high"}}),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "search_web",
                            "duration_seconds": 1.8,
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-1",
                            "status": "SUCCESS",
                            "response": "Done.",
                            "duration_seconds": 12.5,
                            "usage": {"total_tokens": 5000, "cache_read_tokens": 3000},
                            "denied_actions": [{"action": "write_file"}],
                        },
                    }
                ),
            ]
        )
        parsed = parse_stream_jsonl(stream)
        self.assertEqual(parsed["conversation_id"], "conv-1")
        self.assertEqual(parsed["final_response"], "Done.")
        self.assertEqual(len(parsed["tool_calls"]), 1)
        self.assertEqual(parsed["tool_calls"][0]["name"], "search_web")
        self.assertEqual(parsed["usage"]["cache_read_tokens"], 3000)
        self.assertEqual(parsed["denied_actions"], [{"action": "write_file"}])

    def test_session_settings_restricts_writes_to_out_and_job_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "run_abc123"
            job_dir.mkdir()
            settings = build_session_settings(job_dir)
            allow = settings["permissions"]["allow"]
            self.assertTrue(any(rule.startswith("write_file(") and rule.endswith("/out/**)") for rule in allow))
            self.assertTrue(any(rule.startswith("edit_file(") and rule.endswith("/out/**)") for rule in allow))
            self.assertTrue(any("commit-review --job-dir *run_abc123*" in rule for rule in allow))
            self.assertTrue(any("verify-bundle --job-dir *run_abc123*" in rule for rule in allow))

    def test_preflight_checks_version_usage_and_effort(self):
        adapter = AntigravityAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "agy.exe"
            fake_exe.write_text("", encoding="utf-8")
            config = ProjectConfig(
                Path(tmp),
                {
                    "AGY_PATH_WIN": str(fake_exe),
                    "AGY_PATH_LINUX": str(fake_exe),
                    "HARNESS_MODEL": "gemini-4-neon-high",
                    "HARNESS_EFFORT": "high",
                    "OPENAI_API_KEY": "sk-secret",
                },
            )
            with patch(
                "subtitle_translation.harness.antigravity.capture_command",
                side_effect=[
                    CommandResult((), 0, "1.5.27\n", ""),
                    CommandResult((), 0, "Gemini Models\tWeekly Limit Remaining\t96%\n", ""),
                ],
            ) as capture:
                info = adapter.preflight(config)
            self.assertEqual(info.version, "1.5.27")
            self.assertEqual(info.model, "gemini-4-neon-high")
            self.assertNotIn("OPENAI_API_KEY", capture.call_args.kwargs["env"])

            ident = adapter.identity(config, info)
            self.assertEqual(ident["provider"], "antigravity")
            self.assertNotIn("sk-secret", json.dumps(ident))

            # Unauthenticated agy fails fast
            with patch(
                "subtitle_translation.harness.antigravity.capture_command",
                side_effect=[
                    CommandResult((), 0, "1.5.27\n", ""),
                    CommandResult((), 1, "", "Not logged in; run `agy`"),
                ],
            ), self.assertRaises(ValueError):
                adapter.preflight(config)

            # Invalid effort fails fast
            bad_effort = ProjectConfig(Path(tmp), {"HARNESS_EFFORT": "turbo"})
            with self.assertRaises(ValueError):
                adapter.preflight(bad_effort)

    def test_run_job_passes_resume_settings_and_handles_timeout(self):
        adapter = AntigravityAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "agy.exe"
            fake_exe.write_text("", encoding="utf-8")
            job_dir = root / "job1"
            (job_dir / "out").mkdir(parents=True)
            config = ProjectConfig(
                root,
                {
                    "AGY_PATH_WIN": str(fake_exe),
                    "AGY_PATH_LINUX": str(fake_exe),
                    "HARNESS_MODEL": "gemini-4-carbon-low",
                    "HARNESS_EFFORT": "low",
                },
            )

            def fake_run(cmd, *, cwd, env, label, timeout, stdout_path, stderr_path, on_stdout_line=None):
                line = json.dumps({"event": "result", "result": {"conversation_id": "conv-9", "response": "ok"}})
                Path(stdout_path).write_text(line, encoding="utf-8")
                if on_stdout_line is not None:
                    on_stdout_line(line)
                return CommandResult(tuple(cmd), 0)

            with patch("subtitle_translation.harness.antigravity.run_command", side_effect=fake_run) as mocked:
                res = adapter.run_job(job_dir, "hello", config, resume_conversation_id="conv-8", timeout_seconds=90)
            self.assertEqual(res.conversation_id, "conv-9")
            self.assertFalse(res.timed_out)
            argv = mocked.call_args.args[0]
            self.assertIn("--resume", argv)
            self.assertIn("conv-8", argv)
            self.assertIn("--settings", argv)
            self.assertIn("--disable-slash-commands", argv)
            self.assertIn("--output-format", argv)
            self.assertIn("stream-json", argv)
            self.assertTrue((job_dir / "agy_settings.json").is_file())

    def test_live_stream_display_summarizes_long_thoughts_and_logs_gates_and_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "job_live"
            (job_dir / "out").mkdir(parents=True)
            display = HarnessStreamDisplay("antigravity", job_dir)
            consumer = AntigravityStreamConsumer(display=display)
            long_thought = "Checking PEP 8 author list carefully. " * 12  # > 400 chars

            events = [
                {"event": "init", "conversation_id": "12345678-aaaa", "init": {"model": "gemini-4-neon-high"}},
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "update_steps",
                        "tool_info": {
                            "parameters": {
                                "steps": [
                                    {"status": "in_progress", "title": "Research terminology"},
                                    {"status": "pending", "title": "Translate subtitles"},
                                ]
                            }
                        },
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 2,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "read_file",
                        "duration_seconds": 0.4,
                        "tool_info": {"parameters": {"Path": str(job_dir / "input" / "raw_asr.json")}, "output": "10 lines"},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "step_type": "agent_response",
                        "state": "ACTIVE",
                        "thinking_delta": long_thought,
                        "text_delta": "Verified authors; ",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 3,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "writing glossary now.",
                        "duration_seconds": 5.2,
                        "usage": {"input_tokens": 1000, "output_tokens": 80, "thinking_tokens": 310, "cache_read_tokens": 500},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 4,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "write_file",
                        "duration_seconds": 1.1,
                        "tool_info": {"parameters": {"Path": str(job_dir / "out" / "glossary.md")}},
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 5,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "run_command",
                        "duration_seconds": 3.4,
                        "tool_info": {
                            "parameters": {
                                "CommandLine": 'python -m subtitle_translation _harness-tool commit-review --job-dir "x"'
                            },
                            "output": '[ERROR] - starship warning\n{"ok": true, "stage": "commit-review", "sentence_count": 2, "parts": ["work/sentences_part_001.json"]}\n',
                        },
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 6,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "run_command",
                        "duration_seconds": 1.2,
                        "tool_info": {
                            "parameters": {
                                "CommandLine": 'python -m subtitle_translation _harness-tool verify-bundle --job-dir "x"'
                            },
                            "output": '{"ok": false, "stage": "verify-bundle", "error_count": 1, "errors": [{"message": "missing sentence ids: [2]"}]}\n',
                        },
                    },
                },
            ]

            emitted: list[tuple[str, str]] = []
            with patch("subtitle_translation.harness.display.log", side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg))):
                for item in events:
                    consumer.feed_line(json.dumps(item))
                display.on_finish(
                    exit_code=0,
                    duration_seconds=12.0,
                    tool_count=len(consumer.tool_calls),
                    denied_actions=[],
                    usage={"total_tokens": 1390, "cache_read_tokens": 500},
                )

            info_msgs = [msg for lvl, msg in emitted if lvl == "INFO"]
            warn_msgs = [msg for lvl, msg in emitted if lvl == "WARNING"]
            debug_msgs = [msg for lvl, msg in emitted if lvl == "DEBUG"]

            self.assertTrue(any("[Start] provider=antigravity model=gemini-4-neon-high session=12345678" in m for m in info_msgs))
            self.assertTrue(any("[Plan] (1/2) Research terminology" in m for m in info_msgs))
            # Long thought is summarized to a single digest line on INFO
            think_lines = [m for m in info_msgs if m.startswith("[Think]")]
            self.assertEqual(len(think_lines), 1)
            self.assertIn("thinking_tokens=310", think_lines[0])
            self.assertIn("chars)", think_lines[0])
            self.assertLess(len(think_lines[0]), 230)
            # Full reply is preserved
            self.assertTrue(any("[Reply] (5.2s) Verified authors; writing glossary now." in m for m in info_msgs))
            # Write uses clean job-relative path
            self.assertTrue(any("[Write] out/glossary.md (1.1s)" in m for m in info_msgs))
            # Gate OK on INFO, Gate FAILED on WARNING
            self.assertTrue(any("[Gate] commit-review -> OK (sentences=2, parts=1, 3.4s)" in m for m in info_msgs))
            self.assertTrue(any("[Gate] verify-bundle -> FAILED (1 error(s), 1.2s): missing sentence ids: [2]" in m for m in warn_msgs))
            # Low-level read_file stays on DEBUG only
            self.assertFalse(any("raw_asr.json" in m for m in info_msgs))
            self.assertTrue(any("[Read] read_file input/raw_asr.json" in m for m in debug_msgs))

            # Full untruncated thought is archived in trace.md
            trace_content = (job_dir / "trace.md").read_text(encoding="utf-8")
            self.assertIn(long_thought.strip(), trace_content)
            self.assertEqual(summarize_thought("short thought"), "short thought")

    def test_managed_process_streams_stdout_lines_and_archives_raw_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "out.jsonl"
            seen: list[str] = []
            res = run_command(
                [sys.executable, "-c", "import sys; print('line-1', flush=True); print('line-2', flush=True)"],
                stdout_path=archive,
                on_stdout_line=seen.append,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(seen, ["line-1", "line-2"])
            self.assertEqual(archive.read_text(encoding="utf-8").splitlines(), ["line-1", "line-2"])


if __name__ == "__main__":
    unittest.main()
