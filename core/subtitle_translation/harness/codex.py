"""OpenAI Codex CLI (codex exec) adapter for headless semantic workflows."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from ..config import ProjectConfig
from ..process import capture_command, run_command
from .adapter import (
    HarnessRunResult,
    HarnessRuntimeInfo,
    is_placeholder_api_key,
    normalize_cli_command,
    sanitized_subprocess_env,
)
from .display import HarnessStreamDisplay


VALID_CODEX_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
VALID_CODEX_SANDBOX_MODES = frozenset({"workspace-write", "danger-full-access"})
_CODEX_PRESERVED_KEYS = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
_UNAUTH_HINTS = (
    "not logged in",
    "not authenticated",
    "login required",
    "unauthorized",
    "missing api key",
)


def resolve_codex_executable(config: ProjectConfig) -> str:
    configured = config.get("CODEX_PATH", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        raise ValueError(f"CODEX_PATH does not point to a valid codex executable: {configured}")

    found = shutil.which("codex")
    if found:
        return found

    if os.name == "nt":
        appdata = config.get("APPDATA", "") or os.environ.get("APPDATA", "")
        if appdata:
            for name in ("codex.cmd", "codex.exe", "codex.ps1"):
                candidate = Path(appdata) / "npm" / name
                if candidate.is_file():
                    return str(candidate.resolve())

    raise ValueError(
        "OpenAI Codex CLI (codex) was not found; install @openai/codex or set CODEX_PATH"
    )


def _has_direct_codex_token(config: ProjectConfig) -> bool:
    for key in _CODEX_PRESERVED_KEYS:
        val = config.get(key, "").strip() or os.environ.get(key, "").strip()
        if val and not is_placeholder_api_key(val):
            return True
    return False


def resolve_codex_sandbox_mode(config: ProjectConfig) -> str:
    raw = config.get("CODEX_SANDBOX_MODE", "").strip().lower()
    if not raw:
        return "workspace-write"
    if raw not in VALID_CODEX_SANDBOX_MODES:
        raise ValueError(
            f"CODEX_SANDBOX_MODE must be one of {sorted(VALID_CODEX_SANDBOX_MODES)}, got {raw!r}"
        )
    return raw


def _format_codex_error_message(raw: Any) -> str:
    if isinstance(raw, dict):
        inner = raw.get("error")
        if isinstance(inner, dict):
            msg = str(inner.get("message") or "").strip()
            code = str(inner.get("code") or inner.get("type") or "").strip()
            status = raw.get("status")
            if msg:
                prefix = f"HTTP {status}" if status is not None else ""
                if code:
                    prefix = f"{prefix} ({code})".strip()
                return f"{prefix}: {msg}" if prefix else msg
        msg = str(raw.get("message") or "").strip()
        if msg:
            return _format_codex_error_message(msg)
        return str(raw)

    text = str(raw or "").strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, dict):
            return _format_codex_error_message(parsed)
    return text


def _extract_reasoning_text(item: dict[str, Any]) -> str:
    direct = item.get("text")
    if isinstance(direct, str) and direct.strip():
        return direct
    summary = item.get("summary")
    if isinstance(summary, str):
        return summary
    if isinstance(summary, list):
        parts: list[str] = []
        for entry in summary:
            if isinstance(entry, str) and entry.strip():
                parts.append(entry.strip())
            elif isinstance(entry, dict):
                piece = str(entry.get("text") or entry.get("summary_text") or "").strip()
                if piece:
                    parts.append(piece)
        return "\n".join(parts)
    return ""


def _extract_web_search_query(item: dict[str, Any]) -> str:
    query = str(item.get("query") or "").strip()
    if query:
        return query
    action = item.get("action")
    if isinstance(action, dict):
        for key in ("query", "url", "pattern"):
            val = str(action.get(key) or "").strip()
            if val:
                return val
    return ""


def _todo_items_to_plan(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    steps: list[dict[str, Any]] = []
    found_active = False
    for entry in items:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("text") or entry.get("title") or "").strip()
        if not title:
            continue
        completed = bool(entry.get("completed")) or entry.get("status") in {"completed", "done"}
        raw_status = str(entry.get("status") or "").lower()
        if completed:
            status = "done"
        elif raw_status == "in_progress" or not found_active:
            status = "in_progress"
            found_active = True
        else:
            status = "pending"
        steps.append({"status": status, "title": title})
    return steps


class CodexStreamConsumer:
    """Incrementally parse `codex exec --json` JSONL lines and emit live display events."""

    def __init__(
        self,
        display: HarnessStreamDisplay | None = None,
        *,
        model: str = "",
        resumed: bool = False,
    ) -> None:
        self.display = display
        self.model = model
        self.resumed = resumed
        self.conversation_id = ""
        self.final_response = ""
        self.denied_actions: list[dict[str, Any]] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.usage: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
        }
        self._started = False
        self._turn_index = 0
        self._item_started_at: dict[str, float] = {}
        self._last_error_message = ""

    def _record_item_start(self, item: dict[str, Any]) -> None:
        item_id = str(item.get("id") or "").strip()
        if item_id:
            self._item_started_at[item_id] = time.monotonic()

    def _pop_item_duration(self, item: dict[str, Any]) -> float:
        item_id = str(item.get("id") or "").strip()
        started_at = self._item_started_at.pop(item_id, None) if item_id else None
        if started_at is None:
            return 0.0
        return max(0.0, time.monotonic() - started_at)

    def _ensure_started(self) -> None:
        if self.display is not None and not self._started:
            self._started = True
            self.display.on_start(
                model=self.model,
                conversation_id=self.conversation_id,
                resumed=self.resumed,
            )

    def feed_stderr_line(self, raw_line: str) -> None:
        line = (raw_line or "").rstrip("\r\n").strip()
        if not line:
            return
        lower = line.lower()
        is_policy_denial = "blocked by policy" in lower or ("sandbox" in lower and "failed" in lower)
        if is_policy_denial:
            self.denied_actions.append({"action": "codex_stderr", "message": line})
            if self.display is not None:
                self._ensure_started()
                self.display.on_tool_finished("codex_policy", {}, state="ERROR", error_message=line)
        elif "rejected(" in lower:
            if self.display is not None:
                self._ensure_started()
                self.display.on_tool_finished("codex_exec", {}, state="ERROR", error_message=line)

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

        etype = str(event.get("type") or "")

        if etype == "thread.started":
            tid = event.get("thread_id")
            if isinstance(tid, str) and tid:
                self.conversation_id = tid
            self._ensure_started()
            return

        if etype == "turn.started":
            self._turn_index += 1
            self._ensure_started()
            return

        if etype == "turn.completed":
            raw_usage = event.get("usage")
            if isinstance(raw_usage, dict):
                inp = int(raw_usage.get("input_tokens") or 0)
                out = int(raw_usage.get("output_tokens") or 0)
                cached = int(
                    raw_usage.get("cached_input_tokens")
                    or raw_usage.get("cache_read_tokens")
                    or 0
                )
                think = int(
                    raw_usage.get("reasoning_output_tokens")
                    or raw_usage.get("thinking_tokens")
                    or 0
                )
                self.usage["input_tokens"] += inp
                self.usage["output_tokens"] += out
                self.usage["cache_read_tokens"] += cached
                self.usage["thinking_tokens"] += think
                self.usage["total_tokens"] += inp + out
                if self.display is not None:
                    self.display.on_step_usage(
                        self._turn_index,
                        {
                            "input_tokens": inp,
                            "output_tokens": out,
                            "thinking_tokens": think,
                            "cache_read_tokens": cached,
                        },
                    )
            return

        if etype in {"error", "turn.failed"}:
            err_obj = event.get("error")
            msg = _format_codex_error_message(
                err_obj if err_obj is not None else (event.get("message") or etype)
            ) or etype
            if "approval" in msg.lower() or "denied" in msg.lower() or "sandbox" in msg.lower():
                self.denied_actions.append({"action": etype, "message": msg})
            if etype == "turn.failed" and msg == self._last_error_message:
                return
            self._last_error_message = msg
            if self.display is not None:
                self._ensure_started()
                self.display.on_tool_finished(etype, {}, state="ERROR", error_message=msg)
            return

        if etype in {"item.started", "item.updated", "item.completed"} and isinstance(event.get("item"), dict):
            self._ensure_started()
            item = event["item"]
            itype = str(item.get("type") or "")

            if itype == "todo_list":
                if self.display is not None:
                    self.display.on_plan(_todo_items_to_plan(item.get("items")))
                return

            if itype == "reasoning":
                if etype == "item.started":
                    self._record_item_start(item)
                elif etype == "item.completed":
                    duration = self._pop_item_duration(item)
                    text = _extract_reasoning_text(item)
                    if self.display is not None and text.strip():
                        self.display.on_think(text, duration_seconds=duration)
                return

            if itype == "agent_message" and etype == "item.completed":
                text = str(item.get("text") or "")
                if text.strip():
                    self.final_response = text
                    if self.display is not None:
                        self.display.on_reply(text)
                return

            if itype == "web_search":
                query = _extract_web_search_query(item)
                if etype == "item.started":
                    self._record_item_start(item)
                    if self.display is not None:
                        self.display.on_tool_active("search_web", {"query": query})
                elif etype == "item.completed":
                    duration = self._pop_item_duration(item)
                    self.tool_calls.append({"name": "web_search", "state": "DONE", "duration_seconds": duration})
                    if self.display is not None:
                        self.display.on_tool_finished(
                            "search_web",
                            {"query": query},
                            state="DONE",
                            duration_seconds=duration,
                        )
                return

            if itype == "file_change":
                if etype == "item.started":
                    self._record_item_start(item)
                    return
                if etype != "item.completed":
                    return
                duration = self._pop_item_duration(item)
                changes = item.get("changes")
                paths: list[str] = []
                if isinstance(changes, list):
                    for ch in changes:
                        if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                            paths.append(ch["path"])
                elif isinstance(item.get("path"), str):
                    paths.append(item["path"])
                status_ok = str(item.get("status") or "completed").lower() not in {"failed", "declined", "denied"}
                if not status_ok:
                    self.denied_actions.append({"action": "file_change", "paths": paths})
                for file_path in paths or ["<file>"]:
                    state = "DONE" if status_ok else "ERROR"
                    self.tool_calls.append({"name": "file_change", "state": state, "duration_seconds": duration})
                    if self.display is not None:
                        self.display.on_tool_finished(
                            "write_file",
                            {"Path": file_path},
                            state=state,
                            duration_seconds=duration,
                            error_message="" if status_ok else "file change failed or denied",
                        )
                return

            if itype == "command_execution":
                cmd = str(item.get("command") or "")
                if etype == "item.started":
                    self._record_item_start(item)
                    if self.display is not None:
                        self.display.on_tool_active("run_command", {"CommandLine": cmd})
                elif etype == "item.completed":
                    duration = self._pop_item_duration(item)
                    exit_code = item.get("exit_code")
                    status = str(item.get("status") or "").lower()
                    output_parts = [
                        str(part)
                        for part in (
                            item.get("aggregated_output"),
                            item.get("stdout"),
                            item.get("stderr"),
                        )
                        if isinstance(part, str) and part.strip()
                    ]
                    combined_out = "\n".join(output_parts)
                    if status in {"declined", "denied"}:
                        self.denied_actions.append({"action": "command_execution", "command": cmd})
                        state = "ERROR"
                        err_msg = "command execution denied by sandbox or policy"
                    elif "_harness-tool" in cmd:
                        state = "DONE"
                        err_msg = ""
                    elif exit_code not in (0, None) or status == "failed":
                        state = "ERROR"
                        err_msg = combined_out or f"command exited with code {exit_code}"
                    else:
                        state = "DONE"
                        err_msg = ""
                    self.tool_calls.append({"name": "command_execution", "state": state, "duration_seconds": duration})
                    if self.display is not None:
                        self.display.on_tool_finished(
                            "run_command",
                            {"CommandLine": cmd},
                            state=state,
                            duration_seconds=duration,
                            output=combined_out,
                            error_message=err_msg,
                        )
                return

            if itype == "mcp_tool_call":
                tname = str(item.get("tool") or item.get("name") or "mcp_tool")
                if etype == "item.started":
                    self._record_item_start(item)
                elif etype == "item.completed":
                    duration = self._pop_item_duration(item)
                    failed = bool(item.get("error")) or str(item.get("status") or "").lower() == "failed"
                    state = "ERROR" if failed else "DONE"
                    self.tool_calls.append({"name": tname, "state": state, "duration_seconds": duration})
                    if self.display is not None:
                        self.display.on_tool_finished(
                            tname,
                            item.get("arguments") if isinstance(item.get("arguments"), dict) else {},
                            state=state,
                            duration_seconds=duration,
                            error_message=str(item.get("error") or ""),
                        )
                return

            if itype == "error" and etype == "item.completed":
                msg = _format_codex_error_message(item.get("message") or "codex item error")
                if self.display is not None:
                    self.display.on_tool_finished("codex_error", {}, state="ERROR", error_message=msg)

    def to_dict(self) -> dict[str, Any]:
        usage = dict(self.usage) if any(self.usage.values()) else {}
        return {
            "conversation_id": self.conversation_id,
            "final_response": self.final_response,
            "denied_actions": self.denied_actions,
            "tool_calls": self.tool_calls,
            "usage": usage,
        }


def parse_codex_jsonl(
    text: str,
    *,
    display: HarnessStreamDisplay | None = None,
    model: str = "",
) -> dict[str, Any]:
    """Parse `codex exec --json` JSONL output into structured run telemetry."""
    consumer = CodexStreamConsumer(display=display, model=model)
    for raw_line in text.splitlines():
        consumer.feed_line(raw_line)
    return consumer.to_dict()


class CodexAdapter:
    provider = "codex"

    def preflight(self, config: ProjectConfig) -> HarnessRuntimeInfo:
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        if effort and effort not in VALID_CODEX_EFFORTS:
            raise ValueError(f"HARNESS_EFFORT for codex must be one of {sorted(VALID_CODEX_EFFORTS)}, got {effort!r}")
        resolve_codex_sandbox_mode(config)

        executable = resolve_codex_executable(config)
        launcher = normalize_cli_command(executable)
        env = sanitized_subprocess_env(config.values, preserve_keys=_CODEX_PRESERVED_KEYS)

        version_res = capture_command([*launcher, "--version"], env=env, timeout=15)
        if version_res.returncode != 0:
            raise ValueError(
                f"Codex CLI version check failed (exit={version_res.returncode}): "
                f"{(version_res.stderr or version_res.stdout).strip()}"
            )
        raw_ver = (version_res.stdout or version_res.stderr).strip()
        version = raw_ver.splitlines()[-1].strip() if raw_ver else "unknown"

        status_res = capture_command([*launcher, "login", "status"], env=env, timeout=15)
        combined = f"{status_res.stdout}\n{status_res.stderr}".lower()
        logged_in = status_res.returncode == 0 and not any(hint in combined for hint in _UNAUTH_HINTS)
        if not logged_in and not _has_direct_codex_token(config):
            detail = (status_res.stderr or status_res.stdout).strip()
            raise ValueError(
                "Codex CLI is not authenticated; run 'codex login' or set a valid OPENAI_API_KEY"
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
        executable = resolve_codex_executable(config)
        launcher = normalize_cli_command(executable)

        attempt_tag = f"resume_{int(time.time() * 1000)}" if resume_conversation_id else "initial"
        stream_path = job_dir / f"codex_stream_{attempt_tag}.jsonl"
        stderr_path = job_dir / f"codex_stderr_{attempt_tag}.log"
        last_msg_path = job_dir / f"codex_last_message_{attempt_tag}.txt"
        trace_filename = f"trace_{attempt_tag}.md"

        model = config.get("HARNESS_MODEL", "").strip()
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        sandbox_mode = resolve_codex_sandbox_mode(config)

        common_overrides = [
            "--skip-git-repo-check",
            "--ignore-rules",
            "-c",
            'approval_policy="never"',
            "-c",
            f'sandbox_mode="{sandbox_mode}"',
        ]
        if sandbox_mode == "workspace-write":
            common_overrides.extend(["-c", "sandbox_workspace_write.network_access=true"])
        common_overrides.extend(["-c", 'web_search="live"'])
        if model:
            common_overrides.extend(["-m", model])
        if effort:
            common_overrides.extend(["-c", f'model_reasoning_effort="{effort}"'])

        if resume_conversation_id:
            command = [
                *launcher,
                "exec",
                "resume",
                *common_overrides,
                "--json",
                "-o",
                str(last_msg_path),
                resume_conversation_id,
                "-",
            ]
        else:
            command = [
                *launcher,
                "exec",
                "-C",
                str(job_dir),
                "--sandbox",
                sandbox_mode,
                *common_overrides,
                "--json",
                "-o",
                str(last_msg_path),
                "-",
            ]

        display = HarnessStreamDisplay(self.provider, job_dir, trace_filename=trace_filename)
        consumer = CodexStreamConsumer(
            display=display,
            model=model,
            resumed=bool(resume_conversation_id),
        )
        env = sanitized_subprocess_env(config.values, preserve_keys=_CODEX_PRESERVED_KEYS)

        started = time.monotonic()
        result = run_command(
            command,
            cwd=job_dir,
            env=env,
            label="harness(codex)",
            timeout=timeout_seconds,
            stdout_path=stream_path,
            stderr_path=stderr_path,
            on_stdout_line=consumer.feed_line,
            on_stderr_line=consumer.feed_stderr_line,
            stdin_text=prompt,
        )
        elapsed = time.monotonic() - started
        if admission_guard:
            admission_guard()

        parsed = consumer.to_dict()
        if not parsed["conversation_id"] and not parsed["tool_calls"] and stream_path.is_file():
            stream_text = stream_path.read_text(encoding="utf-8", errors="replace")
            if stream_text.strip():
                parsed = parse_codex_jsonl(stream_text, display=display, model=model)

        final_response = parsed["final_response"]
        if not final_response and last_msg_path.is_file():
            final_response = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()

        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        stderr_tail = "\n".join(stderr_text.splitlines()[-20:]).strip()

        display.on_finish(
            exit_code=result.returncode,
            duration_seconds=elapsed,
            tool_count=len(parsed["tool_calls"]),
            denied_actions=parsed["denied_actions"],
            usage=parsed["usage"],
        )

        return HarnessRunResult(
            exit_code=result.returncode,
            conversation_id=parsed["conversation_id"],
            final_response=final_response,
            denied_actions=parsed["denied_actions"],
            tool_calls=parsed["tool_calls"],
            usage=parsed["usage"],
            duration_seconds=elapsed,
            stderr_tail=stderr_tail,
            timed_out=(result.returncode == 124),
        )
