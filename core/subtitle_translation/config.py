from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


def resolve_mfa_enabled(cli_value: bool | None, values: Mapping[str, str]) -> bool:
    if cli_value is not None:
        return bool(cli_value)
    value = str(values.get("MFA_ENABLED", "0")).strip().lower()
    if value in {"", "0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    raise ValueError("MFA_ENABLED must be 0/1 or a boolean value")


def resolve_semantic_backend(values: Mapping[str, str]) -> str:
    value = str(values.get("SEMANTIC_BACKEND", "api")).strip().lower()
    if value in {"", "api"}:
        return "api"
    if value == "harness":
        return "harness"
    raise ValueError("SEMANTIC_BACKEND must be 'api' or 'harness'")


def resolve_harness_provider(values: Mapping[str, str]) -> str:
    value = str(values.get("HARNESS_PROVIDER", "antigravity")).strip().lower()
    return value or "antigravity"


def resolve_asr_provider(values: Mapping[str, str]) -> str:
    from .asr.schema import normalize_asr_provider

    return normalize_asr_provider(values.get("ASR_PROVIDER", ""))


def resolve_positive_int(values: Mapping[str, str], key: str, default: int) -> int:
    raw = str(values.get(key, "")).strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError as error:
        raise ValueError(f"{key} must be a positive integer") from error
    if parsed <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return parsed


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = _strip_matching_quotes(value.strip())
        if key and key not in values:
            values[key] = value
    return values


_read_env_file = read_env_file


@dataclass(frozen=True)
class ProjectConfig:
    project_dir: Path
    values: dict[str, str]
    invocation_dir: Path | None = None

    @classmethod
    def load(
        cls,
        project_dir: str | Path | None = None,
        invocation_dir: str | Path | None = None,
    ) -> "ProjectConfig":
        invocation_root = Path(invocation_dir or os.getcwd()).expanduser().resolve()
        configured_root = os.environ.get("SUBTITLE_TRANSLATION_PROJECT_DIR", "").strip()
        root = Path(project_dir or configured_root or invocation_root).expanduser().resolve()
        values = _read_env_file(root / ".env")
        values.update({key: value for key, value in os.environ.items()})
        return cls(root, values, invocation_root)

    @property
    def output_dir(self) -> Path:
        return self.invocation_dir or self.project_dir

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def flag(self, key: str, default: bool = False) -> bool:
        value = self.get(key, "").strip().lower()
        if not value:
            return default
        if value in {"1", "true", "yes", "on"}:
            return True
        if value in {"0", "false", "no", "off"}:
            return False
        return default

    def path(self, key: str, default: str = "") -> Path | None:
        value = self.get(key, default).strip()
        if not value:
            return None
        return Path(value).expanduser()

    def resolve_tool(self, env_key: str, default: str) -> str | None:
        configured = self.get(env_key, "").strip()
        candidate = configured or default
        expanded = Path(candidate).expanduser()
        if expanded.is_file():
            return str(expanded.resolve())
        return shutil.which(candidate)
