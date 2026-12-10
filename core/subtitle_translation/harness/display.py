"""Vendor-neutral live observability for AI Harness CLI execution."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..artifacts import atomic_write_text
from ..project_logging import log


THINK_SUMMARY_MAX_CHARS = 160
MIN_SILENT_THINK_SECONDS = 2.0
_WRITE_TOOLS = frozenset(
    {"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"}
)
_READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name"})


def summarize_thought(text: str, *, max_chars: int = THINK_SUMMARY_MAX_CHARS) -> str:
    """Collapse a potentially long reasoning block into a concise single-line digest."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    total = len(cleaned)
    if total <= max_chars:
        return cleaned
    clipped = cleaned[: max_chars - 1].rstrip()
    return f"{clipped}… ({total} chars)"


def _relative_to_job(job_dir: Path, raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return "<unknown>"
    try:
        candidate = Path(raw_path).resolve()
        root = job_dir.resolve()
        if candidate.is_relative_to(root):
            return candidate.relative_to(root).as_posix()
        return candidate.name
    except OSError:
        return str(raw_path)


def _extract_gate_name(command_line: str) -> str | None:
    if "_harness-tool" not in command_line:
        return None
    if "commit-review" in command_line:
        return "commit-review"
    if "verify-bundle" in command_line:
        return "verify-bundle"
    return None


def _extract_gate_json(output_text: str) -> dict[str, Any] | None:
    if not output_text:
        return None
    for raw_line in reversed(output_text.splitlines()):
        line = raw_line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and "ok" in parsed and "stage" in parsed:
                return parsed
    return None


class HarnessStreamDisplay:
    """Emit human-readable live logs and persist a full Markdown trace inside job_dir."""

    def __init__(self, provider: str, job_dir: Path, *, trace_filename: str = "trace.md") -> None:
        self.provider = provider
        self.job_dir = job_dir.resolve()
        self.trace_path = self.job_dir / trace_filename
        self._last_plan_key: tuple[int, int, str] | None = None
        self._trace_lines: list[str] = [f"# Harness Execution Trace ({provider})\n"]

    def _emit(self, level: str, message: str) -> None:
        log(level, message, stage="harness")

    def on_start(self, *, model: str = "", conversation_id: str = "", resumed: bool = False) -> None:
        mode = "Resume" if resumed else "Start"
        if conversation_id.startswith("session-") and len(conversation_id) > 8:
            short_id = conversation_id[:16]
        else:
            short_id = conversation_id[:8] if conversation_id else "-"
        model_label = model or "default"
        self._emit("INFO", f"[{mode}] provider={self.provider} model={model_label} session={short_id}")
        self._trace_lines.append(
            f"## {mode} (`model={model_label}`, `conversation_id={conversation_id or '-'}`)\n"
        )

    def on_plan(self, steps: list[dict[str, Any]]) -> None:
        if not steps:
            return
        total = len(steps)
        active_idx = None
        active_title = ""
        for index, item in enumerate(steps, start=1):
            if isinstance(item, dict) and item.get("status") == "in_progress":
                active_idx = index
                active_title = str(item.get("title") or "").strip()
                break
        if active_idx is None or not active_title:
            return
        key = (active_idx, total, active_title)
        if key == self._last_plan_key:
            return
        self._last_plan_key = key
        self._emit("INFO", f"[Plan] ({active_idx}/{total}) {active_title}")
        self._trace_lines.append(f"- **Plan ({active_idx}/{total})**: {active_title}\n")

    def on_think(
        self,
        thought_text: str = "",
        *,
        duration_seconds: float = 0.0,
        thinking_tokens: int = 0,
        planning_only: bool = False,
    ) -> None:
        meta_parts: list[str] = []
        if duration_seconds > 0:
            meta_parts.append(f"{duration_seconds:.1f}s")
        if thinking_tokens > 0:
            meta_parts.append(f"thinking_tokens={thinking_tokens}")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""

        if thought_text and thought_text.strip():
            summary = summarize_thought(thought_text)
            self._emit("INFO", f"[Think]{meta} {summary}")
            self._trace_lines.append(f"### Thinking{meta}\n\n{thought_text.strip()}\n")
            return

        if thinking_tokens > 0 or (planning_only and duration_seconds >= MIN_SILENT_THINK_SECONDS):
            label = "reasoning & tool planning" if planning_only else "internal reasoning"
            self._emit("INFO", f"[Think]{meta} {label}")
            self._trace_lines.append(f"- **Think{meta}**: {label}\n")

    def on_reply(self, text: str, *, duration_seconds: float = 0.0) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
        for idx, line in enumerate(lines):
            prefix = f"[Reply] ({duration_seconds:.1f}s) " if (idx == 0 and duration_seconds > 0) else "[Reply] "
            self._emit("INFO", f"{prefix}{line}")
        self._trace_lines.append(f"### Reply ({duration_seconds:.1f}s)\n\n{cleaned}\n")

    def on_tool_active(self, tool_name: str, parameters: dict[str, Any]) -> None:
        if tool_name == "run_command":
            gate = _extract_gate_name(str(parameters.get("CommandLine") or ""))
            if gate:
                self._emit("INFO", f"[Gate] running {gate}...")
        elif tool_name == "search_web":
            query = str(parameters.get("query") or "").strip()
            if query:
                self._emit("INFO", f"[Search] querying: {query}")
        elif tool_name == "invoke_subagent":
            role = str(parameters.get("Role") or parameters.get("TypeName") or "subagent").strip()
            self._emit("INFO", f"[Subagent] invoking {role}")

    def on_tool_finished(
        self,
        tool_name: str,
        parameters: dict[str, Any],
        *,
        state: str,
        duration_seconds: float = 0.0,
        output: str = "",
        error_message: str = "",
    ) -> None:
        if state == "ERROR":
            short_err = summarize_thought(error_message or "tool execution failed", max_chars=200)
            self._emit("WARNING", f"[ToolError] {tool_name} ({duration_seconds:.1f}s): {short_err}")
            self._trace_lines.append(f"- **Tool Error (`{tool_name}`, {duration_seconds:.1f}s)**: {short_err}\n")
            return

        if tool_name == "update_steps":
            steps = parameters.get("steps")
            if isinstance(steps, list):
                self.on_plan(steps)
            return

        if tool_name == "search_web":
            query = str(parameters.get("query") or "").strip()
            self._emit("INFO", f"[Search] completed ({duration_seconds:.1f}s): {query}")
            self._trace_lines.append(f"- **Search ({duration_seconds:.1f}s)**: `{query}`\n")
            return

        if tool_name in _WRITE_TOOLS:
            rel = _relative_to_job(self.job_dir, parameters.get("Path") or parameters.get("TargetFile"))
            self._emit("INFO", f"[Write] {rel} ({duration_seconds:.1f}s)")
            self._trace_lines.append(f"- **Write ({duration_seconds:.1f}s)**: `{rel}`\n")
            return

        if tool_name == "run_command":
            cmd = str(parameters.get("CommandLine") or "")
            gate = _extract_gate_name(cmd)
            if gate:
                gate_report = _extract_gate_json(output)
                if gate_report is not None and gate_report.get("ok"):
                    if gate == "commit-review":
                        detail = (
                            f"sentences={gate_report.get('sentence_count', 0)}, "
                            f"parts={len(gate_report.get('parts', []))}"
                        )
                    else:
                        detail = (
                            f"sentences={gate_report.get('sentence_count', 0)}, "
                            f"events={gate_report.get('event_count', 0)}"
                        )
                    self._emit("INFO", f"[Gate] {gate} -> OK ({detail}, {duration_seconds:.1f}s)")
                    self._trace_lines.append(f"- **Gate `{gate}`**: OK ({detail}, {duration_seconds:.1f}s)\n")
                elif gate_report is not None:
                    err_count = gate_report.get("error_count", len(gate_report.get("errors", [])))
                    sample = "; ".join(
                        str(e.get("message") or e) for e in (gate_report.get("errors") or [])[:3]
                    )
                    self._emit(
                        "WARNING",
                        f"[Gate] {gate} -> FAILED ({err_count} error(s), {duration_seconds:.1f}s): {sample}",
                    )
                    self._trace_lines.append(
                        f"- **Gate `{gate}`**: FAILED ({err_count} error(s), {duration_seconds:.1f}s) — {sample}\n"
                    )
                else:
                    self._emit("WARNING", f"[Gate] {gate} exited without valid JSON report ({duration_seconds:.1f}s)")
                    self._trace_lines.append(f"- **Gate `{gate}`**: invalid output ({duration_seconds:.1f}s)\n")
                return
            self._emit("DEBUG", f"[Command] finished ({duration_seconds:.1f}s)")
            return

        if tool_name in _READ_TOOLS:
            target = parameters.get("Path") or parameters.get("DirectoryPath") or parameters.get("Query") or ""
            rel = _relative_to_job(self.job_dir, target) if target else tool_name
            out_hint = f" [{summarize_thought(output, max_chars=60)}]" if output else ""
            self._emit("DEBUG", f"[Read] {tool_name} {rel} ({duration_seconds:.1f}s){out_hint}")
            return

        self._emit("DEBUG", f"[Tool] {tool_name} ({duration_seconds:.1f}s)")

    def on_step_usage(self, step_index: int, usage: dict[str, Any]) -> None:
        if not usage:
            return
        self._emit(
            "DEBUG",
            f"[Tokens] step={step_index} in={usage.get('input_tokens', 0)} "
            f"out={usage.get('output_tokens', 0)} think={usage.get('thinking_tokens', 0)} "
            f"cache_read={usage.get('cache_read_tokens', 0)}",
        )

    def on_finish(
        self,
        *,
        exit_code: int,
        duration_seconds: float,
        tool_count: int,
        denied_actions: list[dict[str, Any]],
        usage: dict[str, Any],
    ) -> None:
        self._emit(
            "INFO",
            f"[Done] exit={exit_code} duration={duration_seconds:.1f}s tools={tool_count} "
            f"denied={len(denied_actions)} tokens={usage.get('total_tokens', 0)} "
            f"cache_read={usage.get('cache_read_tokens', 0)}",
        )
        if denied_actions:
            actions = ", ".join(str(item.get("action") or item) for item in denied_actions)
            self._emit("WARNING", f"[Denied] {self.provider} blocked unapproved tool actions: {actions}")
        self._trace_lines.append(
            f"\n## Summary\n- Exit: `{exit_code}`\n- Duration: `{duration_seconds:.1f}s`\n"
            f"- Tools: `{tool_count}`\n- Denied: `{len(denied_actions)}`\n"
            f"- Tokens: `{usage.get('total_tokens', 0)}` (cache_read=`{usage.get('cache_read_tokens', 0)}`)\n"
        )
        try:
            atomic_write_text(self.trace_path, "\n".join(self._trace_lines).strip() + "\n")
        except OSError as error:
            log("DEBUG", f"Failed to write harness trace archive: {type(error).__name__}", stage="harness")
