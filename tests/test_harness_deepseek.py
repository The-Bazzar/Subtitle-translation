import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subtitle_translation.config import ProjectConfig
from subtitle_translation.harness.deepseek import (
    DeepSeekHarnessAdapter,
    DeepSeekStreamConsumer,
    build_dsh_patch_yaml,
    parse_deepseek_stream,
)
from subtitle_translation.harness.display import HarnessStreamDisplay
from subtitle_translation.process import CommandResult


class DeepSeekHarnessAdapterTests(unittest.TestCase):
    def test_build_dsh_patch_yaml_locks_workspace_write_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "dsh_job"
            job_dir.mkdir()
            patch_yaml = build_dsh_patch_yaml(job_dir)
            self.assertIn("id: sandbox-policy", patch_yaml)
            self.assertIn("mode: workspace-write", patch_yaml)
            self.assertIn(job_dir.resolve().as_posix(), patch_yaml)

    def test_stream_consumer_maps_json_events_and_summarizes_long_thoughts(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "dsh_live"
            (job_dir / "out").mkdir(parents=True)
            display = HarnessStreamDisplay("deepseek", job_dir)
            consumer = DeepSeekStreamConsumer(display=display, session_id="sess-dsh-1", model="deepseek-v4-pro")
            long_thought = "Analyzing domain jargon and checking source edit budget carefully. " * 6

            events = [
                {"type": "session/start", "data": {"sessionId": "sess-dsh-1", "model": "deepseek-v4-pro"}},
                {"type": "reasoning/delta", "data": {"delta": long_thought}},
                {
                    "type": "tool/call",
                    "data": {
                        "callId": "c1",
                        "name": "todo_write",
                        "args": {"todos": [{"status": "in_progress", "content": "Research & glossary"}]},
                    },
                },
                {"type": "tool/result", "data": {"callId": "c1", "output": "ok"}},
                {
                    "type": "tool/call",
                    "data": {"callId": "c2", "name": "web_search", "args": {"query": "PEP 8 Guido 2001"}},
                },
                {"type": "tool/result", "data": {"callId": "c2", "durationMs": 1400, "output": "found"}},
                {
                    "type": "tool/call",
                    "data": {"callId": "c3", "name": "fs_write", "args": {"path": str(job_dir / "out" / "glossary.md")}},
                },
                {"type": "tool/result", "data": {"callId": "c3", "durationMs": 500, "output": "written"}},
                {
                    "type": "tool/call",
                    "data": {
                        "callId": "c4",
                        "name": "bash",
                        "args": {"command": 'python -m subtitle_translation _harness-tool verify-bundle --job-dir "x"'},
                    },
                },
                {
                    "type": "tool/result",
                    "data": {
                        "callId": "c4",
                        "durationMs": 900,
                        "output": '{"ok": true, "stage": "verify-bundle", "sentence_count": 2, "event_count": 4}',
                    },
                },
                {"type": "assistant/text", "data": {"delta": "Workflow verified and complete."}},
                {
                    "type": "turn/end",
                    "data": {
                        "usage": {
                            "prompt_tokens": 3000,
                            "completion_tokens": 400,
                            "prompt_cache_hit_tokens": 2200,
                            "reasoning_tokens": 180,
                        }
                    },
                },
            ]

            emitted: list[tuple[str, str]] = []
            with patch("subtitle_translation.harness.display.log", side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg))):
                for ev in events:
                    consumer.feed_line(json.dumps(ev))
                parsed = consumer.finalize()
                display.on_finish(
                    exit_code=0,
                    duration_seconds=9.5,
                    tool_count=len(parsed["tool_calls"]),
                    denied_actions=parsed["denied_actions"],
                    usage=parsed["usage"],
                )

            self.assertEqual(parsed["conversation_id"], "sess-dsh-1")
            self.assertEqual(parsed["final_response"], "Workflow verified and complete.")
            self.assertEqual(parsed["usage"]["cache_read_tokens"], 2200)
            self.assertEqual(parsed["usage"]["thinking_tokens"], 180)

            info_msgs = [msg for lvl, msg in emitted if lvl == "INFO"]
            self.assertTrue(any("[Start] provider=deepseek model=deepseek-v4-pro session=sess-dsh" in m for m in info_msgs))
            self.assertTrue(any("[Plan] (1/1) Research & glossary" in m for m in info_msgs))
            self.assertTrue(any(m.startswith("[Think]") and "chars)" in m for m in info_msgs))
            self.assertTrue(any("[Search] completed (1.4s): PEP 8 Guido 2001" in m for m in info_msgs))
            self.assertTrue(any("[Write] out/glossary.md (0.5s)" in m for m in info_msgs))
            self.assertTrue(any("[Gate] verify-bundle -> OK (sentences=2, events=4, 0.9s)" in m for m in info_msgs))
            self.assertTrue(any("[Reply] Workflow verified and complete." in m for m in info_msgs))
            self.assertIn(long_thought.strip(), (job_dir / "trace.md").read_text(encoding="utf-8"))

    def test_plain_stdout_and_stderr_reasoning_fallback(self):
        parsed = parse_deepseek_stream(
            "Final translated summary.",
            "dsh: reasoning: checking terminology first\ndsh: reasoning: running gate\n",
            session_id="s-plain",
        )
        self.assertEqual(parsed["conversation_id"], "s-plain")
        self.assertEqual(parsed["final_response"], "Final translated summary.")

    def test_preflight_requires_valid_key_or_dsh_home(self):
        adapter = DeepSeekHarnessAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "dsh.cmd"
            fake_exe.write_text("", encoding="utf-8")
            empty_dsh_home = root / "empty_dsh"
            empty_dsh_home.mkdir()

            with patch.dict("os.environ", {}, clear=True), patch(
                "subtitle_translation.harness.deepseek.capture_command",
                return_value=CommandResult((), 0, "0.4.2\n", ""),
            ):
                # Placeholder key + empty DSH_HOME fails
                with self.assertRaises(ValueError):
                    adapter.preflight(
                        ProjectConfig(
                            root,
                            {
                                "DSH_PATH_WIN": str(fake_exe),
                                "DSH_PATH_LINUX": str(fake_exe),
                                "DEEPSEEK_API_KEY": "sk-xxx",
                                "DSH_HOME": str(empty_dsh_home),
                            },
                        )
                    )

                # Real key succeeds
                info = adapter.preflight(
                    ProjectConfig(
                        root,
                        {
                            "DSH_PATH_WIN": str(fake_exe),
                            "DSH_PATH_LINUX": str(fake_exe),
                            "DEEPSEEK_API_KEY": "sk-real-deepseek-key",
                            "DSH_HOME": str(empty_dsh_home),
                        },
                    )
                )
                self.assertEqual(info.version, "0.4.2")

    def test_run_job_passes_headless_patch_session_and_stdin(self):
        adapter = DeepSeekHarnessAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "dsh.cmd"
            fake_exe.write_text("", encoding="utf-8")
            job_dir = root / "job_dsh"
            (job_dir / "out").mkdir(parents=True)
            cfg = ProjectConfig(
                root,
                {
                    "DSH_PATH_WIN": str(fake_exe),
                    "DSH_PATH_LINUX": str(fake_exe),
                    "DEEPSEEK_API_KEY": "sk-real-ds",
                    "OPENAI_API_KEY": "sk-should-be-stripped",
                    "HARNESS_MODEL": "deepseek-v4-pro",
                },
            )

            captured = {}

            def fake_run(
                cmd,
                *,
                cwd,
                env,
                label,
                timeout,
                stdout_path,
                stderr_path,
                on_stdout_line=None,
                on_stderr_line=None,
                stdin_text=None,
            ):
                captured["cmd"] = list(cmd)
                captured["env"] = dict(env)
                captured["stdin"] = stdin_text
                if on_stdout_line is not None:
                    on_stdout_line(json.dumps({"type": "final", "data": {"text": "done"}}))
                return CommandResult(tuple(cmd), 0)

            with patch("subtitle_translation.harness.deepseek.run_command", side_effect=fake_run):
                res = adapter.run_job(job_dir, "task instructions", cfg, resume_conversation_id="sess-keep-9")

            self.assertEqual(res.conversation_id, "sess-keep-9")
            self.assertEqual(res.final_response, "done")
            self.assertTrue((job_dir / "dsh_patch.yaml").is_file())
            self.assertIn("--profile", captured["cmd"])
            self.assertIn("headless", captured["cmd"])
            self.assertIn("--patch", captured["cmd"])
            self.assertIn("--session-id", captured["cmd"])
            self.assertIn("sess-keep-9", captured["cmd"])
            self.assertEqual(captured["cmd"][-1], "-")
            self.assertEqual(captured["stdin"], "task instructions")
            self.assertEqual(captured["env"]["DEEPSEEK_API_KEY"], "sk-real-ds")
            self.assertEqual(captured["env"]["DSH_PERMISSION_MODE"], "workspace-write")
            self.assertNotIn("OPENAI_API_KEY", captured["env"])


if __name__ == "__main__":
    unittest.main()
