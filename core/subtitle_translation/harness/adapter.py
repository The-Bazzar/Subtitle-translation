"""Vendor-neutral AI Harness adapter protocol and environment sanitization."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..config import ProjectConfig


HARNESS_WHOLE_VERSION = "harness-whole-v1"
HARNESS_SPLIT_VERSION = "harness-split-v1"
HARNESS_REVIEW_POLICY = "harness-source-review-v1"

SENSITIVE_ENV_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "OLLAMA_API_KEY",
        "TAVILY_API_KEY",
        "EXA_API_KEY",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
    }
)


def sanitized_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    preserve_keys: Sequence[str] = (),
) -> dict[str, str]:
    """Return a subprocess environment with unrelated API keys stripped."""
    source = os.environ if base_env is None else base_env
    preserved = {key.upper() for key in preserve_keys}
    cleaned: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper not in preserved and (upper in SENSITIVE_ENV_KEYS or upper.endswith("_API_KEY")):
            continue
        cleaned[key] = value
    return cleaned


@dataclass(frozen=True)
class HarnessRuntimeInfo:
    provider: str
    executable: str
    version: str
    model: str = ""
    effort: str = ""


@dataclass(frozen=True)
class HarnessRunResult:
    exit_code: int
    conversation_id: str = ""
    final_response: str = ""
    denied_actions: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0
    stderr_tail: str = ""
    timed_out: bool = False


class HarnessAdapter(Protocol):
    provider: str

    def preflight(self, config: ProjectConfig) -> HarnessRuntimeInfo:
        """Verify executable and authentication before starting semantic work."""

    def identity(self, config: ProjectConfig, runtime: HarnessRuntimeInfo | None = None) -> dict[str, Any]:
        """Return a stable, secret-free cache identity for this harness configuration."""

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
        """Execute a headless harness session inside job_dir."""
