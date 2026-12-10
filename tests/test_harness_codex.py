import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subtitle_translation.config import ProjectConfig
from subtitle_translation.harness.adapter import is_placeholder_api_key, normalize_cli_command, sanitized_subprocess_env
from subtitle_translation.harness.codex import CodexAdapter, CodexStreamConsumer, parse_codex_jsonl
from subtitle_translation.harness.display import HarnessStreamDisplay
from subtitle_translation.process import CommandResult, run_command


class CodexAdapterTests(unittest.TestCase):
    def test_placeholder_keys_are_filtered_while_real_preserved_key_is_kept(self):
        self.assertTrue(is_placeholder_api_key("sk-xxx"))
        self.assertTrue(is_placeholder_api_key("sk-or-v1-xxx"))
        self.assertFalse(is_placeholder_api_key("sk-proj-realSecret123"))

        with patch.dict("os.environ", {}, clear=True):
            env_placeholder = sanitized_subprocess_env(
                {"OPENAI_API_KEY": "sk-xxx", "DEEPSEEK_API_KEY": "sk-real-ds"},
                preserve_keys=("OPENAI_API_KEY",),
            )
            self.assertNotIn("OPENAI_API_KEY", env_placeholder)
            self.assertNotIn("DEEPSEEK_API_KEY", env_placeholder)

            env_real = sanitized_subprocess_env(
                {"OPENAI_API_KEY": "sk-proj-realSecret123", "DEEPSEEK_API_KEY": "sk-real-ds"},
                preserve_keys=("OPENAI_API_KEY",),
            )
            self.assertEqual(env_real["OPENAI_API_KEY"], "sk-proj-realSecret123")
            self.assertNotIn("DEEPSEEK_API_KEY", env_real)

    def test_normalize_cli_command_prefers_sibling_cmd_for_ps1_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            ps1 = Path(tmp) / "tool.ps1"
            cmd = Path(tmp) / "tool.cmd"
            ps1.write_text("", encoding="utf-8")
            cmd.write_text("", encoding="utf-8")
            with patch("subtitle_translation.harness.adapter.os.name", "nt"):
                resolved = normalize_cli_command(str(ps1))
            self.assertEqual(Path(resolved[0]).suffix.lower(), ".cmd")

    def test_parse_codex_jsonl_maps_plan_thought_search_write_gate_reply_and_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "codex_job"
            (job_dir / "out").mkdir(parents=True)
            display = HarnessStreamDisplay("codex", job_dir)
            consumer = CodexStreamConsumer(display=display, model="gpt-5-codex")
            long_reasoning = "Verifying terminology and ASR homophones across the entire transcript. " * 6

            events = [
                {"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
                {"type": "turn.started"},
                {
                    "type": "item.updated",
                    "item": {
                        "id": "todo_1",
                        "type": "todo_list",
                        "items": [
                            {"text": "Build glossary", "completed": False},
                            {"text": "Translate parts", "completed": False},
                        ],
                    },
                },
                {"type": "item.completed", "item": {"id": "r_1", "type": "reasoning", "text": long_reasoning}},
                {"type": "item.started", "item": {"id": "ws_1", "type": "web_search", "query": "PEP 8 authors"}},
                {"type": "item.completed", "item": {"id": "ws_1", "type": "web_search", "query": "PEP 8 authors"}},
                {
                    "type": "item.completed",
                    "item": {
                        "id": "fc_1",
                        "type": "file_change",
                        "status": "completed",
                        "changes": [{"kind": "add", "path": str(job_dir / "out" / "glossary.md")}],
                    },
                },
                {
                    "type": "item.started",
                    "item": {
                        "id": "cmd_1",
                        "type": "command_execution",
                        "command": 'python -m subtitle_translation _harness-tool commit-review --job-dir "x"',
                    },
                },
                {
                    "type": "item.completed",
                    "item": {
                        "id": "cmd_1",
                        "type": "command_execution",
                        "command": 'python -m subtitle_translation _harness-tool commit-review --job-dir "x"',
                        "exit_code": 0,
                        "aggregated_output": '{"ok": true, "stage": "commit-review", "sentence_count": 3, "parts": ["work/sentences_part_001.json"]}\n',
                    },
                },
                {
                    "type": "item.completed",
                    "item": {"id": "msg_1", "type": "agent_message", "text": "All gates passed."},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 4000, "output_tokens": 500, "cached_input_tokens": 2500},
                },
            ]

            emitted: list[tuple[str, str]] = []
            with patch("subtitle_translation.harness.display.log", side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg))):
                for ev in events:
                    consumer.feed_line(json.dumps(ev))
                parsed = consumer.to_dict()
                display.on_finish(
                    exit_code=0,
                    duration_seconds=15.0,
                    tool_count=len(parsed["tool_calls"]),
                    denied_actions=parsed["denied_actions"],
                    usage=parsed["usage"],
                )

            self.assertEqual(parsed["conversation_id"], "0199a213-81c0-7800-8aa1-bbab2a035a53")
            direct = parse_codex_jsonl("\n".join(json.dumps(ev) for ev in events), model="gpt-5-codex")
            self.assertEqual(direct["conversation_id"], parsed["conversation_id"])
            self.assertEqual(parsed["final_response"], "All gates passed.")
            self.assertEqual(parsed["usage"]["cache_read_tokens"], 2500)
            self.assertEqual(parsed["usage"]["total_tokens"], 4500)

            info_msgs = [msg for lvl, msg in emitted if lvl == "INFO"]
            self.assertTrue(any("[Start] provider=codex model=gpt-5-codex session=0199a213" in m for m in info_msgs))
            self.assertTrue(any("[Plan] (1/2) Build glossary" in m for m in info_msgs))
            self.assertTrue(any(m.startswith("[Think]") and "chars)" in m for m in info_msgs))
            self.assertTrue(any("[Search] completed" in m and "PEP 8 authors" in m for m in info_msgs))
            self.assertTrue(any("[Write] out/glossary.md" in m for m in info_msgs))
            self.assertTrue(any("[Gate] commit-review -> OK (sentences=3, parts=1" in m for m in info_msgs))
            self.assertTrue(any("[Reply] All gates passed." in m for m in info_msgs))
            self.assertIn(long_reasoning.strip(), (job_dir / "trace.md").read_text(encoding="utf-8"))

    def test_preflight_supports_oauth_or_real_api_key_and_rejects_placeholder(self):
        adapter = CodexAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "codex.cmd"
            fake_exe.write_text("", encoding="utf-8")
            base_cfg = {"CODEX_PATH": str(fake_exe)}

            # OAuth login passes
            with patch(
                "subtitle_translation.harness.codex.capture_command",
                side_effect=[
                    CommandResult((), 0, "codex-cli 0.155.1\n", ""),
                    CommandResult((), 0, "Logged in using ChatGPT\n", ""),
                ],
            ):
                info = adapter.preflight(ProjectConfig(Path(tmp), {**base_cfg, "OPENAI_API_KEY": "sk-xxx"}))
            self.assertEqual(info.version, "codex-cli 0.155.1")

            # Not logged in + placeholder key fails
            with patch.dict("os.environ", {}, clear=True), patch(
                "subtitle_translation.harness.codex.capture_command",
                side_effect=[
                    CommandResult((), 0, "codex-cli 0.155.1\n", ""),
                    CommandResult((), 1, "Not logged in\n", ""),
                ],
            ), self.assertRaises(ValueError):
                adapter.preflight(ProjectConfig(Path(tmp), {**base_cfg, "OPENAI_API_KEY": "sk-xxx"}))

            # Not logged in + real OPENAI_API_KEY succeeds
            with patch(
                "subtitle_translation.harness.codex.capture_command",
                side_effect=[
                    CommandResult((), 0, "codex-cli 0.155.1\n", ""),
                    CommandResult((), 1, "Not logged in\n", ""),
                ],
            ):
                info2 = adapter.preflight(ProjectConfig(Path(tmp), {**base_cfg, "OPENAI_API_KEY": "sk-proj-valid"}))
            self.assertEqual(info2.provider, "codex")

    def test_run_job_builds_exec_and_resume_commands_with_stdin(self):
        adapter = CodexAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "codex.cmd"
            fake_exe.write_text("", encoding="utf-8")
            job_dir = root / "job_c"
            (job_dir / "out").mkdir(parents=True)
            cfg = ProjectConfig(
                root,
                {
                    "CODEX_PATH": str(fake_exe),
                    "HARNESS_MODEL": "gpt-5-codex",
                    "HARNESS_EFFORT": "high",
                },
            )

            seen_calls = []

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
                seen_calls.append((list(cmd), stdin_text))
                if on_stdout_line is not None:
                    on_stdout_line(json.dumps({"type": "thread.started", "thread_id": "tid-42"}))
                return CommandResult(tuple(cmd), 0)

            with patch("subtitle_translation.harness.codex.run_command", side_effect=fake_run):
                res1 = adapter.run_job(job_dir, "initial prompt", cfg)
                res2 = adapter.run_job(job_dir, "repair prompt", cfg, resume_conversation_id="tid-42")

            self.assertEqual(res1.conversation_id, "tid-42")
            self.assertEqual(res2.conversation_id, "tid-42")
            initial_argv, initial_stdin = seen_calls[0]
            resume_argv, resume_stdin = seen_calls[1]
            self.assertEqual(initial_stdin, "initial prompt")
            self.assertEqual(resume_stdin, "repair prompt")
            self.assertNotIn("--ignore-user-config", initial_argv)
            self.assertNotIn("--ignore-user-config", resume_argv)
            self.assertIn("-C", initial_argv)
            self.assertIn("workspace-write", initial_argv)
            self.assertIn("sandbox_workspace_write.network_access=true", initial_argv)
            self.assertEqual(initial_argv[-1], "-")
            self.assertEqual(resume_argv[1:3], ["exec", "resume"])
            self.assertNotIn("-C", resume_argv)
            self.assertEqual(resume_argv[-2:], ["tid-42", "-"])

    def test_codex_sandbox_mode_override_and_validation(self):
        adapter = CodexAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "codex.cmd"
            fake_exe.write_text("", encoding="utf-8")
            job_dir = root / "job_sb"
            (job_dir / "out").mkdir(parents=True)

            with self.assertRaises(ValueError):
                adapter.preflight(ProjectConfig(root, {"CODEX_PATH": str(fake_exe), "CODEX_SANDBOX_MODE": "invalid"}))

            cfg = ProjectConfig(
                root,
                {
                    "CODEX_PATH": str(fake_exe),
                    "CODEX_SANDBOX_MODE": "danger-full-access",
                },
            )
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                captured_cmds.append(list(cmd))
                return CommandResult(tuple(cmd), 0)

            with patch("subtitle_translation.harness.codex.run_command", side_effect=fake_run):
                adapter.run_job(job_dir, "prompt", cfg)
                adapter.run_job(job_dir, "resume", cfg, resume_conversation_id="tid-9")

            init_cmd, resume_cmd = captured_cmds
            self.assertIn("--sandbox", init_cmd)
            self.assertEqual(init_cmd[init_cmd.index("--sandbox") + 1], "danger-full-access")
            self.assertIn('sandbox_mode="danger-full-access"', init_cmd)
            self.assertNotIn("sandbox_workspace_write.network_access=true", init_cmd)
            self.assertIn('sandbox_mode="danger-full-access"', resume_cmd)
            self.assertNotIn("--sandbox", resume_cmd)

    def test_consumer_parses_v0155_web_search_reasoning_errors_and_stderr_denials(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "codex_err"
            (job_dir / "out").mkdir(parents=True)
            display = HarnessStreamDisplay("codex", job_dir)
            consumer = CodexStreamConsumer(display=display, model="gpt-5.6-luna")

            emitted: list[tuple[str, str]] = []
            with patch("subtitle_translation.harness.display.log", side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg))):
                consumer.feed_line(json.dumps({"type": "thread.started", "thread_id": "01a26032-a793-7f01-807d-03defcf33a3b"}))
                consumer.feed_line(json.dumps({
                    "type": "item.started",
                    "item": {"id": "exec-1", "type": "web_search", "query": "", "action": {"type": "other"}},
                }))
                consumer.feed_line(json.dumps({
                    "type": "item.completed",
                    "item": {
                        "id": "exec-1",
                        "type": "web_search",
                        "query": "",
                        "action": {"type": "search", "query": "Dune official Chinese title"},
                    },
                }))
                consumer.feed_line(json.dumps({
                    "type": "item.completed",
                    "item": {
                        "id": "r_2",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Checking term consistency."}],
                    },
                }))
                nested_err = json.dumps({
                    "type": "error",
                    "status": 400,
                    "error": {
                        "type": "invalid_request_error",
                        "message": "The 'gpt-6-astra' model is not supported.",
                        "code": "model_not_found",
                    },
                })
                consumer.feed_line(json.dumps({"type": "error", "message": nested_err}))
                consumer.feed_line(json.dumps({"type": "turn.failed", "error": {"message": nested_err}}))
                consumer.feed_stderr_line('CreateProcess { message: "Rejected(pwsh.exe blocked by policy)" }')

            parsed = consumer.to_dict()
            info_msgs = [msg for lvl, msg in emitted if lvl == "INFO"]
            warn_msgs = [msg for lvl, msg in emitted if lvl == "WARNING"]

            self.assertFalse(any("[Search] querying:" in m for m in info_msgs))
            self.assertTrue(any("[Search] completed" in m and "Dune official Chinese title" in m for m in info_msgs))
            self.assertTrue(any("[Think] Checking term consistency." in m for m in info_msgs))

            # Nested JSON unpacked cleanly and deduplicated across error + turn.failed
            model_errs = [m for m in warn_msgs if "HTTP 400 (model_not_found): The 'gpt-6-astra' model is not supported." in m]
            self.assertEqual(len(model_errs), 1)

            # Stderr policy rejection captured in denied_actions and warnings
            self.assertEqual(len(parsed["denied_actions"]), 1)
            self.assertEqual(parsed["denied_actions"][0]["action"], "codex_stderr")
            self.assertTrue(any("[ToolError] codex_policy" in m for m in warn_msgs))

    def test_managed_process_feeds_multiline_utf8_stdin(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "echo.txt"
            captured: list[str] = []
            payload = "第一行\n{\"key\": \"value\"}"
            res = run_command(
                [sys.executable, "-c", "import sys; print(len(sys.stdin.read().splitlines()), flush=True)"],
                stdout_path=out_file,
                on_stdout_line=captured.append,
                stdin_text=payload,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(captured, ["2"])


if __name__ == "__main__":
    unittest.main()
