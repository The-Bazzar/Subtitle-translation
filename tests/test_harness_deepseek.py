import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subtitle_translation.config import ProjectConfig
from subtitle_translation.harness.deepseek import (
    DeepSeekHarnessAdapter,
    DeepSeekStreamConsumer,
    build_dsh_headless_command,
    build_dsh_model_patch_yaml,
    ensure_windows_dsh_workspace_acl,
    parse_deepseek_stream,
    probe_dsh_headless_flags,
    resolve_dsh_permission_mode,
)
from subtitle_translation.harness.display import HarnessStreamDisplay
from subtitle_translation.process import CommandResult


class DeepSeekHarnessAdapterTests(unittest.TestCase):
    def test_probe_and_build_headless_command_follows_dsh_headless_contract(self):
        help_output = (
            "Usage: dsh --profile headless [options] [task...]\n"
            "Options:\n"
            "  --json                        write newline-delimited run events to stdout\n"
            "  --session-id <id>             adopt the persisted Session with this id\n"
            "  --permission-mode <preset>    select a configured permission preset\n"
            "  --approval-policy <policy>    set approval behavior\n"
            "  --add-dir <path>              allow an additional directory\n"
            "  -h, --help                    show this help\n"
        )
        with patch(
            "subtitle_translation.harness.deepseek.capture_command",
            return_value=CommandResult((), 0, help_output, ""),
        ):
            flags = probe_dsh_headless_flags(["dsh"], {})
        self.assertIn("--json", flags)
        self.assertIn("--session-id", flags)
        self.assertIn("--permission-mode", flags)
        self.assertNotIn("--mode", flags)
        self.assertNotIn("--model", flags)

        # Initial run MUST omit --session-id (dsh-headless rejects unknown session IDs)
        initial_cmd, supports_session = build_dsh_headless_command(
            ["dsh"], flags, resume_session_id=None, model="deepseek-reasoner", patch_path=Path("/tmp/model.yml")
        )
        self.assertTrue(supports_session)
        self.assertEqual(
            initial_cmd,
            [
                "dsh",
                "--profile",
                "headless",
                "--patch",
                str(Path("/tmp/model.yml")),
                "--json",
                "--permission-mode",
                "workspace-write",
            ],
        )
        self.assertNotIn("--mode", initial_cmd)
        self.assertNotIn("--model", initial_cmd)
        self.assertNotIn("--session-id", initial_cmd)

        # Resume run passes --session-id with the persisted session ID
        resume_cmd, _ = build_dsh_headless_command(
            ["dsh"], flags, resume_session_id="session-a1b2c3d4-9999"
        )
        self.assertEqual(
            resume_cmd,
            [
                "dsh",
                "--profile",
                "headless",
                "--json",
                "--permission-mode",
                "workspace-write",
                "--session-id",
                "session-a1b2c3d4-9999",
            ],
        )

    def test_build_dsh_model_patch_yaml_targets_agent_default_model(self):
        patch_text = build_dsh_model_patch_yaml(model="deepseek-reasoner", effort="high")
        self.assertIn("- id: agent-default-model", patch_text)
        self.assertIn('provider: "deepseek-official"', patch_text)
        self.assertIn('model: "deepseek-reasoner"', patch_text)
        self.assertIn('reasoningEffort: "high"', patch_text)

        routed_patch = build_dsh_model_patch_yaml(model="custom-route/deepseek-v4", effort="")
        self.assertIn('provider: "custom-route"', routed_patch)
        self.assertIn('model: "deepseek-v4"', routed_patch)
        self.assertNotIn("reasoningEffort", routed_patch)

    def test_stream_consumer_maps_official_dsh_json_stream_without_duplicate_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "dsh_live"
            (job_dir / "out").mkdir(parents=True)
            display = HarnessStreamDisplay("deepseek", job_dir)
            consumer = DeepSeekStreamConsumer(display=display, model="deepseek-reasoner")
            long_thought = "Analyzing domain jargon and checking source edit budget carefully. " * 6

            events = [
                {"type": "session", "sessionId": "session-a1b2c3d4-e5f6-7890", "cwd": str(job_dir)},
                {"type": "status", "phase": "turn_start", "turn": 1},
                {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
                {"type": "thinking", "text": long_thought},
                {
                    "type": "tool_call",
                    "callId": "c1",
                    "tool": "todo_write",
                    "input": {"todos": [{"status": "in_progress", "content": "Research & glossary"}]},
                },
                {"type": "tool_result", "callId": "c1", "status": "completed", "result": "ok"},
                {
                    "type": "tool_call",
                    "callId": "c2",
                    "tool": "web_search",
                    "input": {"query": "PEP 8 Guido 2001"},
                },
                {"type": "tool_result", "callId": "c2", "status": "completed", "result": "found"},
                {
                    "type": "tool_call",
                    "callId": "c3",
                    "tool": "write",
                    "input": {"file_path": str(job_dir / "out" / "glossary.md")},
                },
                {"type": "tool_result", "callId": "c3", "status": "completed", "result": "written"},
                {
                    "type": "tool_call",
                    "callId": "c4",
                    "tool": "pwsh",
                    "input": {"command": 'python -m subtitle_translation _harness-tool verify-bundle --job-dir "x"'},
                },
                {
                    "type": "tool_result",
                    "callId": "c4",
                    "status": "completed",
                    "result": '{"ok": true, "stage": "verify-bundle", "sentence_count": 2, "event_count": 4}\n[exit code: 0]',
                },
                {"type": "text", "text": "Workflow verified and complete."},
                {
                    "type": "status",
                    "phase": "step_end",
                    "turn": 1,
                    "step": 1,
                    "usage": {
                        "inputTokens": 3000,
                        "outputTokens": 400,
                        "cacheReadTokens": 2200,
                        "reasoningTokens": 180,
                        "totalTokens": 3400,
                    },
                },
                {"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}},
                {
                    "type": "final",
                    "sessionId": "session-a1b2c3d4-e5f6-7890",
                    "reason": {"kind": "completed"},
                    "text": "Workflow verified and complete.",
                },
            ]

            emitted: list[tuple[str, str]] = []
            with patch(
                "subtitle_translation.harness.display.log",
                side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg)),
            ):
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

            self.assertEqual(parsed["conversation_id"], "session-a1b2c3d4-e5f6-7890")
            self.assertEqual(parsed["final_response"], "Workflow verified and complete.")
            self.assertEqual(parsed["usage"]["input_tokens"], 3000)
            self.assertEqual(parsed["usage"]["output_tokens"], 400)
            self.assertEqual(parsed["usage"]["cache_read_tokens"], 2200)
            self.assertEqual(parsed["usage"]["thinking_tokens"], 180)

            info_msgs = [msg for lvl, msg in emitted if lvl == "INFO"]
            self.assertTrue(
                any("[Start] provider=deepseek model=deepseek-reasoner session=session-a1b2c3d4" in m for m in info_msgs)
            )
            self.assertTrue(any("[Plan] (1/1) Research & glossary" in m for m in info_msgs))
            self.assertTrue(any(m.startswith("[Think]") and "chars)" in m for m in info_msgs))
            self.assertTrue(any("[Search] completed" in m and "PEP 8 Guido 2001" in m for m in info_msgs))
            self.assertTrue(any("[Write] out/glossary.md" in m for m in info_msgs))
            self.assertTrue(any("[Gate] verify-bundle -> OK (sentences=2, events=4," in m for m in info_msgs))
            reply_msgs = [m for m in info_msgs if m.startswith("[Reply]")]
            self.assertEqual(reply_msgs, ["[Reply] Workflow verified and complete."])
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

    def test_run_job_initial_omits_session_id_and_resume_passes_captured_session_id(self):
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
                    "HARNESS_MODEL": "deepseek-reasoner",
                    "HARNESS_EFFORT": "high",
                },
            )

            calls: list[dict] = []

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
                calls.append({"cmd": list(cmd), "env": dict(env), "stdin": stdin_text})
                if on_stdout_line is not None:
                    on_stdout_line(json.dumps({"type": "session", "sessionId": "session-11223344-5566"}))
                    on_stdout_line(
                        json.dumps({"type": "final", "sessionId": "session-11223344-5566", "text": "done"})
                    )
                return CommandResult(tuple(cmd), 0)

            help_text = (
                "Arguments:\n  task  the task text; `-` reads stdin\n"
                "Options:\n  --json\n  --session-id <id>\n  --permission-mode <preset>\n"
            )
            with patch(
                "subtitle_translation.harness.deepseek.capture_command",
                return_value=CommandResult((), 0, help_text, ""),
            ), patch(
                "subtitle_translation.harness.deepseek.ensure_windows_dsh_workspace_acl",
                return_value=True,
            ) as mock_acl, patch("subtitle_translation.harness.deepseek.run_command", side_effect=fake_run):
                initial_res = adapter.run_job(job_dir, "initial task", cfg)
                resume_res = adapter.run_job(
                    job_dir,
                    "repair task",
                    cfg,
                    resume_conversation_id=initial_res.conversation_id,
                )

            self.assertEqual(mock_acl.call_count, 2)
            self.assertEqual(initial_res.conversation_id, "session-11223344-5566")
            self.assertNotIn("--session-id", calls[0]["cmd"])
            self.assertNotIn("--mode", calls[0]["cmd"])
            self.assertNotIn("-", calls[0]["cmd"])
            self.assertIn("--patch", calls[0]["cmd"])
            self.assertLess(calls[0]["cmd"].index("--patch"), calls[0]["cmd"].index("--json"))
            self.assertIn("--permission-mode", calls[0]["cmd"])
            self.assertTrue((job_dir / "dsh_model_patch.yml").is_file())
            self.assertEqual(calls[0]["stdin"], "initial task")
            self.assertEqual(calls[0]["env"]["DEEPSEEK_API_KEY"], "sk-real-ds")
            self.assertEqual(calls[0]["env"]["DSH_PERMISSION_MODE"], "workspace-write")
            self.assertNotIn("OPENAI_API_KEY", calls[0]["env"])

            self.assertEqual(resume_res.conversation_id, "session-11223344-5566")
            self.assertIn("--session-id", calls[1]["cmd"])
            self.assertIn("session-11223344-5566", calls[1]["cmd"])

    def test_older_dsh_without_stdin_passes_prompt_as_positional_arg(self):
        adapter = DeepSeekHarnessAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "dsh"
            fake_exe.write_text("", encoding="utf-8")
            job_dir = root / "job_old_dsh"
            (job_dir / "out").mkdir(parents=True)
            cfg = ProjectConfig(
                root,
                {
                    "DSH_PATH_WIN": str(fake_exe),
                    "DSH_PATH_LINUX": str(fake_exe),
                    "DEEPSEEK_API_KEY": "sk-real-ds",
                },
            )
            legacy_help = (
                "Usage: dsh --profile headless [options] [task...]\n"
                "Arguments:\n  task        the task text; multiple words are joined by spaces\n"
                "Options:\n  -h, --help  show this help\n"
            )
            captured = {}

            def fake_run(cmd, *, stdin_text=None, on_stdout_line=None, **kwargs):
                captured["cmd"] = list(cmd)
                captured["stdin"] = stdin_text
                if on_stdout_line is not None:
                    on_stdout_line("legacy plain output")
                return CommandResult(tuple(cmd), 0)

            with patch(
                "subtitle_translation.harness.deepseek.capture_command",
                return_value=CommandResult((), 0, legacy_help, ""),
            ), patch(
                "subtitle_translation.harness.deepseek.ensure_windows_dsh_workspace_acl",
                return_value=True,
            ), patch("subtitle_translation.harness.deepseek.run_command", side_effect=fake_run):
                res = adapter.run_job(job_dir, "Read TASK.md and run.", cfg)

            self.assertEqual(res.final_response, "legacy plain output")
            self.assertEqual(captured["cmd"][-1], "Read TASK.md and run.")
            self.assertIsNone(captured["stdin"])
            self.assertNotIn("--json", captured["cmd"])
            self.assertNotIn("--permission-mode", captured["cmd"])
            self.assertNotIn("--session-id", captured["cmd"])

    def test_ensure_windows_dsh_workspace_acl_grants_current_user_sid_full_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "job_acl"
            job_dir.mkdir()
            recorded_cmds: list[list[str]] = []

            def fake_capture(cmd, **kwargs):
                recorded_cmds.append(list(cmd))
                if cmd[0] == "whoami":
                    return CommandResult(tuple(cmd), 0, '"HOST\\alice","S-1-5-21-100-200-300-1001"\n', "")
                return CommandResult(tuple(cmd), 0, "", "")

            with patch("subtitle_translation.harness.deepseek.os.name", "nt"), patch(
                "subtitle_translation.harness.deepseek.capture_command", side_effect=fake_capture
            ):
                self.assertTrue(ensure_windows_dsh_workspace_acl(job_dir))

            self.assertEqual(recorded_cmds[0], ["whoami", "/user", "/fo", "csv", "/nh"])
            self.assertEqual(
                recorded_cmds[1],
                ["icacls", str(job_dir), "/grant", "*S-1-5-21-100-200-300-1001:(OI)(CI)F", "/T", "/Q"],
            )

    def test_dsh_permission_mode_override_and_structured_tool_error_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(resolve_dsh_permission_mode(ProjectConfig(root, {})), "workspace-write")
            self.assertEqual(
                resolve_dsh_permission_mode(ProjectConfig(root, {"DSH_PERMISSION_MODE": "danger-full-access"})),
                "danger-full-access",
            )
            with self.assertRaises(ValueError):
                resolve_dsh_permission_mode(ProjectConfig(root, {"DSH_PERMISSION_MODE": "invalid-mode"}))

            job_dir = root / "job_err"
            job_dir.mkdir()
            display = HarnessStreamDisplay("deepseek", job_dir)
            consumer = DeepSeekStreamConsumer(display=display)
            emitted: list[tuple[str, str]] = []
            with patch(
                "subtitle_translation.harness.display.log",
                side_effect=lambda lvl, msg, **kw: emitted.append((lvl, msg)),
            ):
                consumer.feed_line(json.dumps({"type": "tool_call", "callId": "c1", "tool": "pwsh", "input": {"command": "echo hi"}}))
                consumer.feed_line(
                    json.dumps(
                        {
                            "type": "tool_result",
                            "callId": "c1",
                            "status": "error",
                            "result": "Error: sandbox-local: SetNamedSecurityInfoW failed (Win32 5)",
                            "error": {"name": "SandboxPreparationError", "code": "SANDBOX_PREPARATION_FAILED"},
                        }
                    )
                )
            warn_msgs = [msg for lvl, msg in emitted if lvl == "WARNING"]
            self.assertTrue(
                any(
                    "SandboxPreparationError (SANDBOX_PREPARATION_FAILED)" in m
                    and "SetNamedSecurityInfoW failed (Win32 5)" in m
                    for m in warn_msgs
                )
            )


if __name__ == "__main__":
    unittest.main()
