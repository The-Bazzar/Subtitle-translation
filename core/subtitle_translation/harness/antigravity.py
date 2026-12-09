"""Google Antigravity CLI (agy) adapter for headless semantic workflows."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from ..artifacts import atomic_write_json
from ..config import ProjectConfig
from ..process import capture_command, run_command
from .adapter import HarnessRunResult, HarnessRuntimeInfo, sanitized_subprocess_env
from .display import HarnessStreamDisplay


VALID_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
_UNAUTH_HINTS = (
    "not logged in",
    "not authenticated",
    "sign in",
    "login required",
    "authentication required",
    "run `agy`",
)
_THOUGHT_KEYS = ("thought_delta", "thinking_delta", "reasoning_delta", "thought", "thinking", "reasoning")


def resolve_agy_executable(config: ProjectConfig) -> str:
    env_key = "AGY_PATH_WIN" if os.name == "nt" else "AGY_PATH_LINUX"
    configured = config.get(env_key, "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        raise ValueError(f"{env_key} does not point to a valid agy executable: {configured}")

    found = shutil.which("agy")
    if found:
        return found

    if os.name == "nt":
        local_app_data = config.get("LOCALAPPDATA", "") or os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            default_win = Path(local_app_data) / "agy" / "bin" / "agy.exe"
            if default_win.is_file():
                return str(default_win.resolve())

    raise ValueError(
        "Antigravity CLI (agy) was not found; install agy or set AGY_PATH_WIN / AGY_PATH_LINUX"
    )


def build_session_settings(job_dir: Path) -> dict[str, Any]:
    """Build a session-scoped settings.json restricting writes to out/** and verification gates."""
    resolved = job_dir.resolve()
    out_glob = (resolved / "out").as_posix() + "/**"
    run_token = resolved.name
    return {
        "permissions": {
            "allow": [
                f"write_file({out_glob})",
                f"edit_file({out_glob})",
                f"run_command(*_harness-tool commit-review --job-dir *{run_token}*)",
                f"run_command(*_harness-tool verify-bundle --job-dir *{run_token}*)",
            ]
        }
    }


class AntigravityStreamConsumer:
    """Incrementally parse agy stream-json lines and forward events to HarnessStreamDisplay."""

    def __init__(self, display: HarnessStreamDisplay | None = None, *, resumed: bool = False) -> None:
        self.display = display
        self.resumed = resumed
        self.conversation_id = ""
        self.final_response = ""
        self.denied_actions: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.usage: dict[str, Any] = {}
        self.duration_seconds = 0.0
        self.model = ""
        self._started = False
        self._reply_buffers: dict[int, str] = {}
        self._thought_buffers: dict[int, str] = {}

    def feed_line(self, raw_line: str) -> None:
        line = (raw_line or "").strip()
        if not line or not line.startswith("{"):
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return

        kind = event.get("event")
        if not self.conversation_id and isinstance(event.get("conversation_id"), str):
            self.conversation_id = event["conversation_id"]

        if kind == "init" and isinstance(event.get("init"), dict):
            init_data = event["init"]
            if isinstance(init_data.get("model"), str):
                self.model = init_data["model"]
            if self.display is not None and not self._started:
                self._started = True
                self.display.on_start(
                    model=self.model,
                    conversation_id=self.conversation_id,
                    resumed=self.resumed,
                )
            return

        if kind == "step_update" and isinstance(event.get("step_update"), dict):
            step = event["step_update"]
            if not self.conversation_id and isinstance(step.get("conversation_id"), str):
                self.conversation_id = step["conversation_id"]
            step_index = int(step.get("step_index") or 0)
            step_type = step.get("step_type")
            state = str(step.get("state") or "")

            if step_type == "agent_response":
                for tkey in _THOUGHT_KEYS:
                    chunk = step.get(tkey)
                    if isinstance(chunk, str) and chunk:
                        self._thought_buffers[step_index] = self._thought_buffers.get(step_index, "") + chunk
                text_delta = step.get("text_delta")
                if isinstance(text_delta, str) and text_delta:
                    self._reply_buffers[step_index] = self._reply_buffers.get(step_index, "") + text_delta

                if state == "DONE":
                    thought_text = self._thought_buffers.pop(step_index, "")
                    reply_text = self._reply_buffers.pop(step_index, "")
                    step_usage = step.get("usage") if isinstance(step.get("usage"), dict) else {}
                    thinking_tokens = int(step_usage.get("thinking_tokens") or 0)
                    dur = float(step.get("duration_seconds") or 0.0)
                    if self.display is not None:
                        self.display.on_think(
                            thought_text,
                            duration_seconds=dur,
                            thinking_tokens=thinking_tokens,
                            planning_only=(not reply_text.strip()),
                        )
                        if reply_text.strip():
                            self.display.on_reply(reply_text, duration_seconds=dur)
                        self.display.on_step_usage(step_index, step_usage)
                return

            if step_type == "tool":
                tool_name = str(step.get("tool_name") or "")
                tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
                if state == "ACTIVE":
                    if self.display is not None:
                        self.display.on_tool_active(tool_name, params)
                elif state in {"DONE", "ERROR"}:
                    dur = float(step.get("duration_seconds") or 0.0)
                    self.tool_calls.append({"name": tool_name, "state": state, "duration_seconds": dur})
                    if self.display is not None:
                        output = str(tool_info.get("output") or "")
                        err_obj = tool_info.get("error") if isinstance(tool_info.get("error"), dict) else {}
                        err_msg = str(err_obj.get("message") or "")
                        self.display.on_tool_finished(
                            tool_name,
                            params,
                            state=state,
                            duration_seconds=dur,
                            output=output,
                            error_message=err_msg,
                        )
                return

        if kind == "result" and isinstance(event.get("result"), dict):
            result = event["result"]
            if isinstance(result.get("conversation_id"), str) and result["conversation_id"]:
                self.conversation_id = result["conversation_id"]
            if isinstance(result.get("response"), str):
                self.final_response = result["response"]
            if isinstance(result.get("denied_actions"), list):
                self.denied_actions = [item for item in result["denied_actions"] if isinstance(item, dict)]
            if isinstance(result.get("usage"), dict):
                self.usage = dict(result["usage"])
            if isinstance(result.get("duration_seconds"), (int, float)):
                self.duration_seconds = float(result["duration_seconds"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "final_response": self.final_response,
            "denied_actions": self.denied_actions,
            "tool_calls": self.tool_calls,
            "usage": self.usage,
            "duration_seconds": self.duration_seconds,
            "model": self.model,
        }


def parse_stream_jsonl(text: str, *, display: HarnessStreamDisplay | None = None) -> dict[str, Any]:
    """Parse agy --output-format stream-json output into structured run telemetry."""
    consumer = AntigravityStreamConsumer(display=display)
    for raw_line in text.splitlines():
        consumer.feed_line(raw_line)
    return consumer.to_dict()


class AntigravityAdapter:
    provider = "antigravity"

    def preflight(self, config: ProjectConfig) -> HarnessRuntimeInfo:
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        if effort and effort not in VALID_EFFORTS:
            raise ValueError(f"HARNESS_EFFORT must be one of {sorted(VALID_EFFORTS)}, got {effort!r}")
        executable = resolve_agy_executable(config)
        env = sanitized_subprocess_env(config.values)

        version_res = capture_command([executable, "--version"], env=env, timeout=15)
        if version_res.returncode != 0:
            raise ValueError(
                f"Antigravity CLI version check failed (exit={version_res.returncode}): "
                f"{(version_res.stderr or version_res.stdout).strip()}"
            )
        version = (version_res.stdout or version_res.stderr).strip().splitlines()[-1].strip() if (
            version_res.stdout or version_res.stderr
        ).strip() else "unknown"

        usage_res = capture_command([executable, "usage"], env=env, timeout=20)
        combined = f"{usage_res.stdout}\n{usage_res.stderr}".lower()
        if usage_res.returncode != 0 or any(hint in combined for hint in _UNAUTH_HINTS):
            detail = (usage_res.stderr or usage_res.stdout).strip()
            raise ValueError(
                "Antigravity CLI is not authenticated; run 'agy' interactively to sign in"
                + (f" ({detail})" if detail else "")
            )

        return HarnessRuntimeInfo(
            provider=self.provider,
            executable=executable,
            version=version,
            model=config.get("HARNESS_MODEL", "").strip(),
            effort=effort,
        )

    def identity(self, config: ProjectConfig, runtime: HarnessRuntimeInfo | None = None) -> dict[str, Any]:
        return {
            "backend": "harness",
            "provider": self.provider,
            "model": (runtime.model if runtime is not None else config.get("HARNESS_MODEL", "").strip()) or "default",
            "effort": (runtime.effort if runtime is not None else config.get("HARNESS_EFFORT", "").strip().lower()),
            "cli_version": runtime.version if runtime is not None else "",
        }

    def run_job(
        self,
        job_dir: Path,
        prompt: str,
        config: ProjectConfig,
        *,
        resume_conversation_id: str | None = None,
        timeout_seconds: float = 1800.0,
        admission_guard: Callable[[], None] | None = None,
    ) -> HarnessRunResult:
        if admission_guard:
            admission_guard()
        executable = resolve_agy_executable(config)
        settings_path = job_dir / "agy_settings.json"
        atomic_write_json(settings_path, build_session_settings(job_dir))

        attempt_tag = f"resume_{int(time.time() * 1000)}" if resume_conversation_id else "initial"
        stream_path = job_dir / f"agy_stream_{attempt_tag}.jsonl"
        stderr_path = job_dir / f"agy_stderr_{attempt_tag}.log"
        internal_log_path = job_dir / f"agy_internal_{attempt_tag}.log"
        trace_filename = f"trace_{attempt_tag}.md"

        command: list[str] = [executable]
        if resume_conversation_id:
            command.extend(["--resume", resume_conversation_id])
        command.extend(["-p", prompt])
        model = config.get("HARNESS_MODEL", "").strip()
        if model:
            command.extend(["--model", model])
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        if effort:
            command.extend(["--effort", effort])
        command.extend(
            [
                "--settings",
                str(settings_path),
                "--disable-slash-commands",
                "--output-format",
                "stream-json",
                "--print-timeout",
                f"{max(1, int(timeout_seconds))}s",
                "--log-file",
                str(internal_log_path),
            ]
        )

        display = HarnessStreamDisplay(self.provider, job_dir, trace_filename=trace_filename)
        consumer = AntigravityStreamConsumer(display=display, resumed=bool(resume_conversation_id))
        env = sanitized_subprocess_env(config.values)
        started = time.monotonic()
        result = run_command(
            command,
            cwd=job_dir,
            env=env,
            label="harness(antigravity)",
            timeout=timeout_seconds,
            stdout_path=stream_path,
            stderr_path=stderr_path,
            on_stdout_line=consumer.feed_line,
        )
        elapsed = time.monotonic() - started
        if admission_guard:
            admission_guard()

        parsed = consumer.to_dict()
        # Fallback if a mock/test wrote directly to stream_path without triggering pipe callbacks.
        if not parsed["conversation_id"] and not parsed["tool_calls"] and stream_path.is_file():
            stream_text = stream_path.read_text(encoding="utf-8", errors="replace")
            if stream_text.strip():
                parsed = parse_stream_jsonl(stream_text, display=display)

        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        stderr_tail = "\n".join(stderr_text.splitlines()[-20:]).strip()
        total_duration = parsed["duration_seconds"] or elapsed

        display.on_finish(
            exit_code=result.returncode,
            duration_seconds=total_duration,
            tool_count=len(parsed["tool_calls"]),
            denied_actions=parsed["denied_actions"],
            usage=parsed["usage"],
        )

        return HarnessRunResult(
            exit_code=result.returncode,
            conversation_id=parsed["conversation_id"],
            final_response=parsed["final_response"],
            denied_actions=parsed["denied_actions"],
            tool_calls=parsed["tool_calls"],
            usage=parsed["usage"],
            duration_seconds=total_duration,
            stderr_tail=stderr_tail,
            timed_out=(result.returncode == 124),
        )
