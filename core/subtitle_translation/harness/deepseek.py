"""DeepSeek Harness CLI (dsh --profile headless) adapter for semantic workflows."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from ..config import ProjectConfig
from ..process import capture_command, run_command
from ..project_logging import log
from .adapter import (
    HarnessRunResult,
    HarnessRuntimeInfo,
    is_placeholder_api_key,
    normalize_cli_command,
    sanitized_subprocess_env,
)
from .bundle import atomic_write_text
from .display import HarnessStreamDisplay


VALID_DSH_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
VALID_DSH_PERMISSION_MODES = frozenset({"workspace-write", "danger-full-access"})
_DSH_PRESERVED_KEYS = ("DEEPSEEK_API_KEY", "DSH_HOME")
_DEFAULT_HEADLESS_FLAGS = frozenset({"--json", "--session-id", "--permission-mode"})
_FLAG_PATTERN = re.compile(r"--[a-z0-9][a-z0-9-]*")
_APPLY_PATCH_TARGET_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)

_SHELL_TOOL_NAMES = frozenset(
    {"bash", "shell", "sh", "pwsh", "powershell", "cmd", "terminal", "exec", "run_command", "command"}
)
_WRITE_TOOL_NAMES = frozenset(
    {"write", "edit", "write_file", "write_to_file", "edit_file", "fs_write", "create_file", "patch", "apply_patch"}
)
_SEARCH_TOOL_NAMES = frozenset(
    {"web_search", "web_fetch", "search", "search_web", "web-search", "internet_search"}
)
_READ_TOOL_NAMES = frozenset(
    {"read", "read_image", "read_file", "view_file", "fs_read", "ls", "list_dir", "grep", "glob", "find"}
)
_PLAN_TOOL_NAMES = frozenset({"todo", "todo_write", "todos", "plan", "update_steps"})


def resolve_dsh_executable(config: ProjectConfig) -> str:
    env_key = "DSH_PATH_WIN" if os.name == "nt" else "DSH_PATH_LINUX"
    configured = config.get(env_key, "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        resolved = shutil.which(configured)
        if resolved:
            return resolved
        raise ValueError(f"{env_key} does not point to a valid dsh executable: {configured}")

    found = shutil.which("dsh")
    if found:
        return found

    if os.name == "nt":
        search_roots = []
        appdata = config.get("APPDATA", "") or os.environ.get("APPDATA", "")
        local_appdata = config.get("LOCALAPPDATA", "") or os.environ.get("LOCALAPPDATA", "")
        if appdata:
            search_roots.append(Path(appdata) / "npm")
        if local_appdata:
            search_roots.append(Path(local_appdata) / "pnpm")
        for folder in search_roots:
            for name in ("dsh.cmd", "dsh.exe", "dsh.ps1"):
                candidate = folder / name
                if candidate.is_file():
                    return str(candidate.resolve())

    raise ValueError(
        "DeepSeek Harness CLI (dsh) was not found; install @deepseek-ai/dsh or set DSH_PATH_WIN / DSH_PATH_LINUX"
    )


def _has_dsh_credentials(config: ProjectConfig) -> bool:
    for source in (config.values, os.environ):
        api_key = str(source.get("DEEPSEEK_API_KEY", "")).strip()
        if api_key and not is_placeholder_api_key(api_key):
            return True
    dsh_home_raw = config.get("DSH_HOME", "").strip() or os.environ.get("DSH_HOME", "").strip()
    dsh_home = Path(dsh_home_raw).expanduser() if dsh_home_raw else (Path.home() / ".dsh")
    if dsh_home.is_dir():
        try:
            if any(dsh_home.iterdir()):
                return True
        except OSError:
            return False
    return False


def resolve_dsh_permission_mode(config: ProjectConfig) -> str:
    raw = config.get("DSH_PERMISSION_MODE", "").strip().lower()
    if not raw:
        return "workspace-write"
    if raw not in VALID_DSH_PERMISSION_MODES:
        raise ValueError(
            f"DSH_PERMISSION_MODE must be one of {sorted(VALID_DSH_PERMISSION_MODES)}, got {raw!r}"
        )
    return raw


def _resolve_windows_current_principal() -> str:
    """Return `*S-1-...` SID (locale-safe for icacls) or `DOMAIN\\USER` fallback on Windows."""
    res = capture_command(["whoami", "/user", "/fo", "csv", "/nh"], timeout=10)
    if res.returncode == 0 and res.stdout.strip():
        for row in csv.reader(io.StringIO(res.stdout.strip())):
            if len(row) >= 2:
                sid = row[1].strip()
                if sid.startswith("S-1-"):
                    return f"*{sid}"
                account = row[0].strip()
                if account:
                    return account
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if domain and user:
        return f"{domain}\\{user}"
    return user


def ensure_windows_dsh_workspace_acl(job_dir: Path) -> bool:
    """Grant the current user explicit Full Control (including WRITE_OWNER) on `job_dir` on Windows.

    Windows secondary NTFS volumes (e.g. D:\\, G:\\) grant Authenticated Users Modify (M)
    rather than Full Control (F). `@deepseek-ai/dsh-sandbox-windows-acl` needs explicit
    WRITE_OWNER on the workspace root to write the Low Mandatory Integrity Label (SACL)
    in `SetNamedSecurityInfoW`. Because Subtitle-translation created and owns `job_dir`,
    granting the owner `(OI)(CI)F` on this isolated sandbox directory requires no elevation.
    """
    if os.name != "nt":
        return True
    principal = _resolve_windows_current_principal()
    if not principal:
        log("WARNING", "Could not resolve current Windows user principal for dsh workspace ACL setup", stage="harness")
        return False
    res = capture_command(
        ["icacls", str(job_dir), "/grant", f"{principal}:(OI)(CI)F", "/T", "/Q"],
        timeout=20,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        log(
            "WARNING",
            f"Failed to grant Windows Full Control ACL on dsh job workspace {job_dir}: {detail or f'exit={res.returncode}'}. "
            "If this drive does not support NTFS ACLs, set DSH_PERMISSION_MODE=danger-full-access in .env.",
            stage="harness",
        )
        return False
    log("DEBUG", f"Prepared Windows Full Control ACL on dsh job workspace for {principal}", stage="harness")
    return True


def probe_dsh_headless_capabilities(launcher: list[str], env: dict[str, str]) -> tuple[frozenset[str], bool]:
    """Inspect `dsh --profile headless --help` to discover supported flags and stdin support."""
    help_res = capture_command([*launcher, "--profile", "headless", "--help"], env=env, timeout=15)
    combined = f"{help_res.stdout}\n{help_res.stderr}"
    discovered = frozenset(_FLAG_PATTERN.findall(combined))
    if discovered:
        supports_stdin = "stdin" in combined.lower()
        return discovered, supports_stdin
    return _DEFAULT_HEADLESS_FLAGS, True


def probe_dsh_headless_flags(launcher: list[str], env: dict[str, str]) -> frozenset[str]:
    """Inspect `dsh --profile headless --help` to discover options supported by this dsh version."""
    flags, _ = probe_dsh_headless_capabilities(launcher, env)
    return flags


def build_dsh_model_patch_yaml(model: str = "", effort: str = "") -> str:
    """Build a minimal Cordis patch overlay for `agent-default-model` when model/effort is overridden."""
    raw_model = model.strip()
    if "/" in raw_model:
        provider_id, model_id = raw_model.split("/", 1)
        provider_id = provider_id.strip() or "deepseek-official"
        model_id = model_id.strip() or "deepseek-flash"
    else:
        provider_id = "deepseek-official"
        model_id = raw_model or "deepseek-flash"

    lines = [
        "# Temporary Subtitle-translation model override for dsh --profile headless",
        "- id: agent-default-model",
        "  config:",
        f"    provider: {json.dumps(provider_id, ensure_ascii=False)}",
        f"    model: {json.dumps(model_id, ensure_ascii=False)}",
    ]
    clean_effort = effort.strip().lower()
    if clean_effort:
        lines.append(f"    reasoningEffort: {json.dumps(clean_effort, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def _format_error_field(raw_err: Any) -> str:
    if raw_err is None:
        return ""
    if isinstance(raw_err, str):
        return raw_err.strip()
    if isinstance(raw_err, dict):
        name = str(raw_err.get("name") or "").strip()
        code = str(raw_err.get("code") or "").strip()
        msg = str(raw_err.get("message") or "").strip()
        if code and msg:
            return f"{code}: {msg}"
        if name and code:
            return f"{name} ({code})"
        if msg:
            return msg
        if code or name:
            return code or name
        return json.dumps(raw_err, ensure_ascii=False)
    return str(raw_err).strip()


def _normalize_dsh_tool(raw_name: str, raw_args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    lower = raw_name.strip().lower()
    if lower in _SHELL_TOOL_NAMES or lower.endswith("/bash") or lower.endswith("/exec") or lower.endswith("/shell"):
        cmd = str(
            raw_args.get("CommandLine")
            or raw_args.get("command")
            or raw_args.get("cmd")
            or raw_args.get("script")
            or ""
        )
        return "run_command", {"CommandLine": cmd}
    if lower in _WRITE_TOOL_NAMES or lower.endswith("/write") or lower.endswith("/edit"):
        path = str(
            raw_args.get("Path")
            or raw_args.get("path")
            or raw_args.get("file_path")
            or raw_args.get("filePath")
            or raw_args.get("target")
            or ""
        )
        if not path and lower == "apply_patch":
            patch_body = str(raw_args.get("patch") or raw_args.get("input") or "")
            match = _APPLY_PATCH_TARGET_RE.search(patch_body)
            if match:
                path = match.group(1).strip()
        return "write_file", {"Path": path}
    if lower in _SEARCH_TOOL_NAMES or "search_web" in lower or "web_search" in lower or "web_fetch" in lower:
        query = str(raw_args.get("query") or raw_args.get("q") or raw_args.get("url") or "")
        return "search_web", {"query": query}
    if lower in _READ_TOOL_NAMES or lower.endswith("/read"):
        path = str(
            raw_args.get("Path")
            or raw_args.get("path")
            or raw_args.get("file_path")
            or raw_args.get("directory")
            or raw_args.get("pattern")
            or ""
        )
        return "read_file", {"Path": path}
    if lower in _PLAN_TOOL_NAMES:
        raw_steps = raw_args.get("steps") or raw_args.get("todos") or raw_args.get("items")
        steps: list[dict[str, Any]] = []
        if isinstance(raw_steps, list):
            for entry in raw_steps:
                if isinstance(entry, dict):
                    st = str(entry.get("status") or "pending").lower()
                    if st in {"completed", "done"}:
                        norm_st = "done"
                    elif st in {"in_progress", "active", "running"}:
                        norm_st = "in_progress"
                    else:
                        norm_st = "pending"
                    title = str(entry.get("title") or entry.get("content") or entry.get("text") or "").strip()
                    if title:
                        steps.append({"status": norm_st, "title": title})
        return "update_steps", {"steps": steps}
    return raw_name or "tool", dict(raw_args)


class DeepSeekStreamConsumer:
    """Parse `dsh --profile headless --json` events (`json-stream.ts`) plus `dsh: reasoning:` stderr lines."""

    def __init__(
        self,
        display: HarnessStreamDisplay | None = None,
        *,
        session_id: str = "",
        model: str = "",
        resumed: bool = False,
    ) -> None:
        self.display = display
        self.conversation_id = session_id
        self.model = model
        self.resumed = resumed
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
        self._thought_buffer: list[str] = []
        self._text_buffer: list[str] = []
        self._last_emitted_reply = ""
        self._plain_stdout_lines: list[str] = []
        self._pending_tools: dict[str, tuple[str, dict[str, Any], float]] = {}
        self._turn_index = 0
        self._step_index = 0

    def _ensure_started(self) -> None:
        if self.display is not None and not self._started:
            self._started = True
            self.display.on_start(
                model=self.model,
                conversation_id=self.conversation_id,
                resumed=self.resumed,
            )

    def _emit_reply_once(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self.final_response = cleaned
        if self.display is not None and cleaned != self._last_emitted_reply:
            self._ensure_started()
            self._last_emitted_reply = cleaned
            self.display.on_reply(cleaned)

    def _flush_thought(self) -> None:
        if not self._thought_buffer:
            return
        combined = "".join(self._thought_buffer).strip()
        self._thought_buffer.clear()
        if combined and self.display is not None:
            self._ensure_started()
            self.display.on_think(combined)

    def _flush_text(self) -> None:
        if not self._text_buffer:
            return
        combined = "".join(self._text_buffer).strip()
        self._text_buffer.clear()
        if combined:
            self._emit_reply_once(combined)

    def _record_usage(self, raw_usage: dict[str, Any], step_label: int) -> None:
        inp = int(
            raw_usage.get("inputTokens")
            or raw_usage.get("input_tokens")
            or raw_usage.get("prompt_tokens")
            or 0
        )
        out = int(
            raw_usage.get("outputTokens")
            or raw_usage.get("output_tokens")
            or raw_usage.get("completion_tokens")
            or 0
        )
        cached = int(
            raw_usage.get("cacheReadTokens")
            or raw_usage.get("cache_read_tokens")
            or raw_usage.get("prompt_cache_hit_tokens")
            or raw_usage.get("cache_hit_tokens")
            or 0
        )
        think = int(
            raw_usage.get("reasoningTokens")
            or raw_usage.get("thinking_tokens")
            or raw_usage.get("reasoning_tokens")
            or 0
        )
        total = int(
            raw_usage.get("totalTokens")
            or raw_usage.get("total_tokens")
            or (inp + out)
        )
        self.usage["input_tokens"] += inp
        self.usage["output_tokens"] += out
        self.usage["cache_read_tokens"] += cached
        self.usage["thinking_tokens"] += think
        self.usage["total_tokens"] += total
        if self.display is not None:
            self.display.on_step_usage(
                max(1, step_label),
                {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "thinking_tokens": think,
                    "cache_read_tokens": cached,
                },
            )

    def feed_stderr_line(self, raw_line: str) -> None:
        line = (raw_line or "").rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            return
        lower = stripped.lower()
        if lower.startswith("dsh: reasoning:"):
            fragment = stripped[len("dsh: reasoning:") :].strip()
            if fragment:
                self._thought_buffer.append(fragment + " ")
        elif "permission denied" in lower or "approval denied" in lower:
            self.denied_actions.append({"action": "stderr_denial", "message": stripped})

    def feed_line(self, raw_line: str) -> None:
        line = (raw_line or "").strip()
        if not line:
            return
        if not line.startswith("{"):
            self._plain_stdout_lines.append(raw_line)
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self._plain_stdout_lines.append(raw_line)
            return
        if not isinstance(event, dict):
            return

        etype = str(event.get("type") or event.get("event") or "").lower()
        payload = event.get("data") if isinstance(event.get("data"), dict) else event

        sid = payload.get("sessionId") or payload.get("session_id") or event.get("sessionId") or event.get("session_id")
        if isinstance(sid, str) and sid:
            self.conversation_id = sid
        mdl = payload.get("model") or event.get("model")
        if isinstance(mdl, str) and mdl and not self.model:
            self.model = mdl

        self._ensure_started()

        if etype in {"session", "session/start", "session.started", "init", "turn/start", "turn.started"}:
            if "turn" in etype:
                self._turn_index += 1
            return

        if etype == "status":
            phase = str(payload.get("phase") or "").lower()
            if phase == "turn_start":
                self._turn_index += 1
            elif phase == "step_start":
                self._step_index += 1
            elif phase == "step_end":
                self._flush_thought()
                self._flush_text()
                raw_usage = payload.get("usage")
                if isinstance(raw_usage, dict):
                    step_num = int(payload.get("step") or self._step_index or self._turn_index or 1)
                    self._record_usage(raw_usage, step_num)
            elif phase == "turn_end":
                self._flush_thought()
                self._flush_text()
                reason = payload.get("reason")
                if isinstance(reason, dict) and str(reason.get("kind") or "").lower() == "error":
                    err_msg = _format_error_field(reason.get("error")) or "dsh turn failed"
                    if self.display is not None:
                        self.display.on_tool_finished("dsh_error", {}, state="ERROR", error_message=err_msg)
            return

        if etype in {
            "reasoning",
            "thinking",
            "thought",
            "reasoning/delta",
            "thinking/delta",
            "assistant/reasoning",
            "assistant/thinking",
            "text/reasoning",
        }:
            chunk = str(payload.get("delta") or payload.get("text") or payload.get("content") or "")
            if chunk:
                self._thought_buffer.append(chunk)
                if "delta" not in etype and "delta" not in payload:
                    self._flush_thought()
            return

        if etype in {
            "text",
            "text/delta",
            "assistant/text",
            "message/delta",
            "agent_message",
            "assistant_message",
            "message",
            "final",
        }:
            self._flush_thought()
            if etype == "final":
                self._flush_text()
                final_chunk = str(payload.get("text") or payload.get("content") or "")
                if final_chunk.strip():
                    self._emit_reply_once(final_chunk)
                return
            chunk = str(payload.get("delta") or payload.get("text") or payload.get("content") or "")
            if chunk:
                if "delta" not in etype and "delta" not in payload:
                    self._flush_text()
                    self._emit_reply_once(chunk)
                else:
                    self._text_buffer.append(chunk)
            return

        if etype in {"tool/call", "tool.call", "tool_call", "tool.started", "tool/start"}:
            self._flush_thought()
            self._flush_text()
            call_id = str(payload.get("callId") or payload.get("id") or payload.get("toolCallId") or len(self.tool_calls))
            raw_name = str(payload.get("name") or payload.get("tool") or payload.get("toolName") or "tool")
            raw_args = payload.get("args") or payload.get("arguments") or payload.get("input") or payload.get("parameters")
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                    raw_args = parsed_args if isinstance(parsed_args, dict) else {}
                except json.JSONDecodeError:
                    raw_args = {}
            elif not isinstance(raw_args, dict):
                raw_args = {}
            norm_name, norm_params = _normalize_dsh_tool(raw_name, raw_args)
            self._pending_tools[call_id] = (norm_name, norm_params, time.monotonic())
            if self.display is not None:
                if norm_name == "update_steps":
                    self.display.on_plan(norm_params.get("steps", []))
                else:
                    self.display.on_tool_active(norm_name, norm_params)
            return

        if etype in {"tool/result", "tool.result", "tool_result", "tool.completed", "tool/end"}:
            call_id = str(payload.get("callId") or payload.get("id") or payload.get("toolCallId") or "")
            started_at = 0.0
            if call_id in self._pending_tools:
                norm_name, norm_params, started_at = self._pending_tools.pop(call_id)
            else:
                raw_name = str(payload.get("name") or payload.get("tool") or payload.get("toolName") or "tool")
                raw_args = payload.get("args") or payload.get("arguments") or payload.get("parameters")
                norm_name, norm_params = _normalize_dsh_tool(
                    raw_name, raw_args if isinstance(raw_args, dict) else {}
                )
            dur = float(payload.get("duration_seconds") or payload.get("durationMs", 0) / 1000.0 or 0.0)
            if dur <= 0.0 and started_at > 0.0:
                dur = max(0.0, time.monotonic() - started_at)
            output_val = payload.get("output") if payload.get("output") is not None else payload.get("result")
            if output_val is None:
                output_val = payload.get("stdout") or ""
            if isinstance(output_val, (dict, list)):
                output_str = json.dumps(output_val, ensure_ascii=False)
            else:
                output_str = str(output_val)
            status_lower = str(payload.get("status") or "").lower()
            err_msg = _format_error_field(payload.get("error"))
            is_error = bool(payload.get("isError") or err_msg) or status_lower in {
                "error",
                "failed",
                "denied",
            }
            if status_lower == "denied" or "denied" in err_msg.lower():
                self.denied_actions.append({"action": norm_name, "message": err_msg or "denied"})
            if norm_name == "run_command" and "_harness-tool" in str(norm_params.get("CommandLine") or "") and output_str:
                state = "DONE"
            else:
                state = "ERROR" if is_error else "DONE"
            self.tool_calls.append({"name": norm_name, "state": state, "duration_seconds": dur})
            if state == "ERROR":
                clean_out = output_str.strip()
                if err_msg and clean_out and clean_out not in err_msg:
                    display_err = f"{err_msg}: {clean_out}"
                else:
                    display_err = err_msg or clean_out
            else:
                display_err = err_msg
            if self.display is not None and norm_name != "update_steps":
                self.display.on_tool_finished(
                    norm_name,
                    norm_params,
                    state=state,
                    duration_seconds=dur,
                    output=output_str,
                    error_message=display_err,
                )
            return

        if etype in {"approval/denied", "approval/request", "permission_denied", "denied"}:
            if "request" not in etype or str(payload.get("decision") or "deny").lower() == "deny":
                action = str(payload.get("tool") or payload.get("action") or etype)
                self.denied_actions.append({"action": action})
            return

        if etype in {"turn/end", "turn.completed", "result", "session/end", "done"}:
            self._flush_thought()
            self._flush_text()
            resp = payload.get("response") or payload.get("finalText") or payload.get("text")
            if isinstance(resp, str) and resp.strip():
                self._emit_reply_once(resp)
            raw_usage = payload.get("usage")
            if isinstance(raw_usage, dict):
                self._record_usage(raw_usage, max(1, self._turn_index))
            return

        if etype in {"error", "turn/error", "session/error"}:
            self._flush_thought()
            msg = _format_error_field(payload.get("message") or payload.get("error")) or "dsh error"
            if self.display is not None:
                self.display.on_tool_finished("dsh_error", {}, state="ERROR", error_message=msg)

    def finalize(self) -> dict[str, Any]:
        self._flush_thought()
        self._flush_text()
        if not self.final_response and self._plain_stdout_lines:
            plain = "\n".join(self._plain_stdout_lines).strip()
            if plain:
                self._emit_reply_once(plain)
        usage = dict(self.usage) if any(self.usage.values()) else {}
        return {
            "conversation_id": self.conversation_id,
            "final_response": self.final_response,
            "denied_actions": self.denied_actions,
            "tool_calls": self.tool_calls,
            "usage": usage,
        }


def parse_deepseek_stream(
    stdout_text: str,
    stderr_text: str = "",
    *,
    display: HarnessStreamDisplay | None = None,
    session_id: str = "",
    model: str = "",
) -> dict[str, Any]:
    """Parse DeepSeek Harness stdout/stderr streams into structured run telemetry."""
    consumer = DeepSeekStreamConsumer(display=display, session_id=session_id, model=model)
    for err_line in stderr_text.splitlines():
        consumer.feed_stderr_line(err_line)
    for out_line in stdout_text.splitlines():
        consumer.feed_line(out_line)
    return consumer.finalize()


def build_dsh_headless_command(
    launcher: list[str],
    supported_flags: frozenset[str],
    *,
    resume_session_id: str | None = None,
    model: str = "",
    patch_path: Path | None = None,
    permission_mode: str = "workspace-write",
    prompt: str = "",
    supports_stdin: bool = True,
) -> tuple[list[str], bool]:
    """Construct a version-safe `dsh --profile headless` argv from discovered flags.

    Note:
    - Launcher flags (`--profile`, `--patch`) MUST precede inner headless app flags.
    - `--session-id` in `dsh-headless` ONLY adopts an existing persisted session
      (passing a non-existent ID on the initial run is a fatal error), so it is
      emitted strictly when `resume_session_id` is provided.
    - Older `dsh` versions (e.g. 0.1.0-rc.7) require the task as a positional arg
      rather than reading non-TTY stdin.
    """
    command: list[str] = [*launcher, "--profile", "headless"]
    if patch_path is not None:
        command.extend(["--patch", str(patch_path)])

    if "--json" in supported_flags:
        command.append("--json")
    elif "--jsonl" in supported_flags:
        command.append("--jsonl")

    if "--permission-mode" in supported_flags:
        command.extend(["--permission-mode", permission_mode])

    supports_session = "--session-id" in supported_flags
    if supports_session and resume_session_id:
        command.extend(["--session-id", resume_session_id])

    if model and "--model" in supported_flags:
        command.extend(["--model", model])

    if not supports_stdin and prompt:
        command.append(prompt)

    return command, supports_session


class DeepSeekHarnessAdapter:
    provider = "deepseek"

    def preflight(self, config: ProjectConfig) -> HarnessRuntimeInfo:
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        if effort and effort not in VALID_DSH_EFFORTS:
            raise ValueError(f"HARNESS_EFFORT for deepseek must be one of {sorted(VALID_DSH_EFFORTS)}, got {effort!r}")
        resolve_dsh_permission_mode(config)

        executable = resolve_dsh_executable(config)
        launcher = normalize_cli_command(executable)
        env = sanitized_subprocess_env(config.values, preserve_keys=_DSH_PRESERVED_KEYS)

        version_res = capture_command([*launcher, "--version"], env=env, timeout=20)
        if version_res.returncode != 0:
            raise ValueError(
                f"DeepSeek Harness (dsh) version check failed (exit={version_res.returncode}): "
                f"{(version_res.stderr or version_res.stdout).strip()}"
            )
        raw_ver = (version_res.stdout or version_res.stderr).strip()
        version = raw_ver.splitlines()[-1].strip() if raw_ver else "unknown"

        if not _has_dsh_credentials(config):
            raise ValueError(
                "DeepSeek Harness is not configured; set a valid DEEPSEEK_API_KEY in .env "
                "or initialize dsh (~/.dsh)"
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
        executable = resolve_dsh_executable(config)
        launcher = normalize_cli_command(executable)
        permission_mode = resolve_dsh_permission_mode(config)
        env = sanitized_subprocess_env(config.values, preserve_keys=_DSH_PRESERVED_KEYS)
        env["DSH_PERMISSION_MODE"] = permission_mode

        if permission_mode == "workspace-write":
            ensure_windows_dsh_workspace_acl(job_dir)

        supported_flags, supports_stdin = probe_dsh_headless_capabilities(launcher, env)
        attempt_tag = f"resume_{int(time.time() * 1000)}" if resume_conversation_id else "initial"
        stream_path = job_dir / f"dsh_stream_{attempt_tag}.jsonl"
        stderr_path = job_dir / f"dsh_stderr_{attempt_tag}.log"
        trace_filename = f"trace_{attempt_tag}.md"

        model = config.get("HARNESS_MODEL", "").strip()
        effort = config.get("HARNESS_EFFORT", "").strip().lower()
        patch_path: Path | None = None
        if (model and "--model" not in supported_flags) or effort:
            patch_path = job_dir / "dsh_model_patch.yml"
            atomic_write_text(patch_path, build_dsh_model_patch_yaml(model=model, effort=effort))

        command, supports_session = build_dsh_headless_command(
            launcher,
            supported_flags,
            resume_session_id=resume_conversation_id,
            model=model,
            patch_path=patch_path,
            permission_mode=permission_mode,
            prompt=prompt,
            supports_stdin=supports_stdin,
        )

        display = HarnessStreamDisplay(self.provider, job_dir, trace_filename=trace_filename)
        consumer = DeepSeekStreamConsumer(
            display=display,
            session_id=resume_conversation_id if (resume_conversation_id and supports_session) else "",
            model=model,
            resumed=bool(resume_conversation_id and supports_session),
        )

        started = time.monotonic()
        result = run_command(
            command,
            cwd=job_dir,
            env=env,
            label="harness(deepseek)",
            timeout=timeout_seconds,
            stdout_path=stream_path,
            stderr_path=stderr_path,
            on_stdout_line=consumer.feed_line,
            on_stderr_line=consumer.feed_stderr_line,
            stdin_text=(prompt if supports_stdin else None),
        )
        elapsed = time.monotonic() - started
        if admission_guard:
            admission_guard()

        parsed = consumer.finalize()
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        if not parsed["tool_calls"] and not parsed["final_response"] and stream_path.is_file():
            stream_text = stream_path.read_text(encoding="utf-8", errors="replace")
            if stream_text.strip() or stderr_text.strip():
                parsed = parse_deepseek_stream(
                    stream_text,
                    stderr_text,
                    display=display,
                    session_id=resume_conversation_id if (resume_conversation_id and supports_session) else "",
                    model=model,
                )

        stderr_tail = "\n".join(stderr_text.splitlines()[-20:]).strip()
        display.on_finish(
            exit_code=result.returncode,
            duration_seconds=elapsed,
            tool_count=len(parsed["tool_calls"]),
            denied_actions=parsed["denied_actions"],
            usage=parsed["usage"],
        )

        if supports_session:
            effective_session_id = parsed["conversation_id"] or (resume_conversation_id or "")
        else:
            effective_session_id = parsed["conversation_id"] or "stateless-repair"

        return HarnessRunResult(
            exit_code=result.returncode,
            conversation_id=effective_session_id,
            final_response=parsed["final_response"],
            denied_actions=parsed["denied_actions"],
            tool_calls=parsed["tool_calls"],
            usage=parsed["usage"],
            duration_seconds=elapsed,
            stderr_tail=stderr_tail,
            timed_out=(result.returncode == 124),
        )
