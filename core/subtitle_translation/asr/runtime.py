"""Managed isolated ASR provider runtimes (`setup-asr` and `asr_runtime.json`)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from ..artifacts import atomic_write_json, read_json_object
from ..config import ProjectConfig
from ..mfa import isolated_python_environment
from ..process import capture_command, run_command
from .schema import AsrSettings, normalize_asr_provider


MANAGED_ASR_PROVIDERS = ("parakeet", "qwen_asr")
ASR_RUNTIME_SCHEMA_VERSION = 1

PROVIDER_PROFILES = {
    "parakeet": "parakeet-onnx-asr-v1",
    "qwen_asr": "qwen3-asr-transformers-v1",
}

PROVIDER_PACKAGES = {
    "parakeet": "onnx_asr",
    "qwen_asr": "qwen_asr",
}


@dataclass(frozen=True)
class ManagedAsrRuntime:
    provider: str
    profile: str
    python_command: tuple[str, ...]
    package_version: str
    venv_dir: Path


def default_runtime_root() -> Path:
    if platform.system() == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return base / "subtitle-translation"
    return Path.home() / ".local" / "share" / "subtitle-translation"


def _validate_command(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or any(not isinstance(arg, str) or not arg for arg in value):
        raise ValueError(f"invalid {label} command array")
    exe = Path(value[0])
    if not exe.is_absolute() or not exe.is_file():
        raise ValueError(f"{label} executable does not exist: {value[0]}")
    return tuple(value)


def _parse_provider_runtime_from_payload(payload: dict[str, Any], normalized: str) -> ManagedAsrRuntime | None:
    if payload.get("schema_version") != ASR_RUNTIME_SCHEMA_VERSION:
        raise ValueError("unsupported asr_runtime.json schema_version")
    providers = payload.get("providers")
    if not isinstance(providers, dict) or normalized not in providers:
        return None
    entry = providers[normalized]
    if not isinstance(entry, dict):
        raise ValueError(f"invalid providers.{normalized} entry in asr_runtime.json")
    expected_profile = PROVIDER_PROFILES[normalized]
    if entry.get("profile") != expected_profile:
        raise ValueError(
            f"unsupported ASR runtime profile for {normalized}: "
            f"expected {expected_profile}, got {entry.get('profile')!r}"
        )
    python_command = _validate_command(entry.get("python_command"), f"{normalized} Python")
    version = str(entry.get("package_version") or "").strip()
    venv_raw = entry.get("venv_dir")
    if not isinstance(venv_raw, str) or not Path(venv_raw).is_absolute():
        raise ValueError(f"invalid venv_dir for {normalized} in asr_runtime.json")
    return ManagedAsrRuntime(
        provider=normalized,
        profile=expected_profile,
        python_command=python_command,
        package_version=version,
        venv_dir=Path(venv_raw),
    )


def load_managed_provider_runtime(project_dir: Path | str | None, provider: str) -> ManagedAsrRuntime | None:
    """Return the registered managed runtime for `provider` from `asr_runtime.json`, if present."""
    normalized = normalize_asr_provider(provider)
    if normalized not in MANAGED_ASR_PROVIDERS or not project_dir:
        return None
    manifest_path = Path(project_dir) / "asr_runtime.json"
    if not manifest_path.is_file():
        return None
    return _parse_provider_runtime_from_payload(read_json_object(manifest_path), normalized)


def in_process_package_available(provider: str) -> bool:
    pkg = PROVIDER_PACKAGES.get(provider)
    if not pkg:
        return False
    return importlib.util.find_spec(pkg) is not None


def preflight_asr(settings: AsrSettings) -> None:
    """Verify the selected ASR provider has a usable runtime or endpoint before media work."""
    if settings.provider == "whisperx":
        return
    if settings.provider == "parakeet":
        managed = load_managed_provider_runtime(settings.project_dir or None, "parakeet")
        if managed is not None or in_process_package_available("parakeet"):
            return
        raise ValueError(
            "Parakeet (onnx-asr) runtime is not installed. "
            "Run `subtitle-translation setup-asr parakeet` or install `onnx-asr[hub,cpu]` / `onnx-asr[hub,gpu]`."
        )
    if settings.provider == "qwen_asr":
        if settings.qwen_base_url:
            lowered = settings.qwen_base_url.lower()
            if not lowered.startswith(("http://", "https://")):
                raise ValueError("QWEN_ASR_BASE_URL must start with http:// or https://")
            return
        managed = load_managed_provider_runtime(settings.project_dir or None, "qwen_asr")
        if managed is not None or in_process_package_available("qwen_asr"):
            return
        raise ValueError(
            "Qwen3-ASR runtime is not installed and QWEN_ASR_BASE_URL is empty. "
            "Run `subtitle-translation setup-asr qwen_asr` for an isolated local runtime, "
            "or set QWEN_ASR_BASE_URL to a vLLM / OpenAI-compatible transcription endpoint."
        )
    raise ValueError(f"unsupported ASR provider: {settings.provider}")


def _resolve_torch_backend(requested: str) -> str:
    value = (requested or "auto").strip().lower()
    if value in {"cpu", "cuda128"}:
        return value
    if value == "cuda":
        return "cuda128"
    if value != "auto":
        raise ValueError(f"device/backend must be auto, cuda, cuda128, or cpu (got: {requested!r})")
    nvidia = shutil.which("nvidia-smi")
    if nvidia and capture_command([nvidia, "-L"], timeout=15).returncode == 0:
        return "cuda128"
    return "cpu"


def _probe_package_version(python_exe: Path, package_name: str) -> str:
    code = (
        "import importlib.metadata as m, importlib, json, sys; "
        "importlib.import_module(sys.argv[1]); "
        "dist = sys.argv[2]; "
        "print(json.dumps({'version': m.version(dist)}))"
    )
    dist_name = package_name.replace("_", "-")
    env = isolated_python_environment(dict(os.environ))
    result = capture_command([str(python_exe), "-c", code, package_name, dist_name], env=env, timeout=60)
    if result.returncode != 0:
        raise ValueError(
            f"failed to verify {dist_name} in {python_exe}: {result.stderr.strip() or result.stdout.strip()}"
        )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    return str(payload.get("version") or "")


def install_provider_runtime(
    project_dir: Path,
    provider: str,
    *,
    device: str = "auto",
    python_version: str = "",
) -> Path:
    """Create an isolated `uv` venv for `parakeet` or `qwen_asr` and register it in `asr_runtime.json`."""
    normalized = normalize_asr_provider(provider)
    if normalized not in MANAGED_ASR_PROVIDERS:
        raise ValueError(f"setup-asr supports only: {', '.join(MANAGED_ASR_PROVIDERS)} (got: {provider!r})")
    if not project_dir.is_dir():
        raise ValueError(f"project directory does not exist: {project_dir}")

    uv = shutil.which("uv")
    if not uv:
        raise ValueError("`uv` command not found; run setup script or install uv first")

    torch_backend = _resolve_torch_backend(device)
    root = default_runtime_root()
    venv_dir = root / f"asr-{normalized.replace('_', '-')}"
    python_exe = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    target_python = python_version.strip() or ("3.12" if normalized == "qwen_asr" else "3.13")

    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    create_result = run_command(
        [uv, "venv", str(venv_dir), "--clear", "--python", target_python],
        label=f"create {normalized} venv",
        timeout=300,
    )
    if create_result.returncode != 0:
        raise ValueError(f"uv venv failed for {normalized} (exit code {create_result.returncode})")

    if normalized == "parakeet":
        packages = [
            "onnx-asr[hub]",
            "onnxruntime-gpu[cuda,cudnn]" if torch_backend == "cuda128" else "onnxruntime",
        ]
        install_result = run_command(
            [uv, "pip", "install", "--python", str(python_exe), *packages],
            label="install parakeet (onnx-asr)",
            timeout=1800,
        )
        if install_result.returncode != 0:
            raise ValueError(f"uv pip install failed for parakeet (exit code {install_result.returncode})")
    else:
        # qwen-asr requires transformers 4.57.x; isolating it avoids colliding with WhisperX's transformers 5.x.
        torch_index = (
            "https://download.pytorch.org/whl/cu128"
            if torch_backend == "cuda128"
            else "https://download.pytorch.org/whl/cpu"
        )
        torch_pkgs = (
            ["torch==2.8.0+cu128", "torchaudio==2.8.0+cu128"]
            if torch_backend == "cuda128"
            else ["torch==2.8.0", "torchaudio==2.8.0"]
        )
        torch_result = run_command(
            [uv, "pip", "install", "--python", str(python_exe), *torch_pkgs, "--index-url", torch_index],
            label=f"install qwen_asr PyTorch ({torch_backend})",
            timeout=1800,
        )
        if torch_result.returncode != 0:
            raise ValueError(f"PyTorch install failed for qwen_asr (exit code {torch_result.returncode})")
        qwen_result = run_command(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(python_exe),
                "qwen-asr",
                "transformers==4.57.6",
                "accelerate>=1.0.0",
            ],
            label="install qwen-asr",
            timeout=1800,
        )
        if qwen_result.returncode != 0:
            raise ValueError(f"uv pip install failed for qwen_asr (exit code {qwen_result.returncode})")

    package_version = _probe_package_version(python_exe, PROVIDER_PACKAGES[normalized])

    destination = project_dir / "asr_runtime.json"
    manifest = read_json_object(destination) if destination.exists() else {"schema_version": ASR_RUNTIME_SCHEMA_VERSION}
    if manifest.get("schema_version") != ASR_RUNTIME_SCHEMA_VERSION:
        raise ValueError("cannot overwrite an unsupported asr_runtime.json manifest")
    raw_providers = manifest.get("providers")
    if raw_providers is not None and not isinstance(raw_providers, dict):
        raise ValueError("invalid providers section in asr_runtime.json")
    providers_section = dict(raw_providers or {})
    providers_section[normalized] = {
        "profile": PROVIDER_PROFILES[normalized],
        "python_command": [str(python_exe.resolve())],
        "venv_dir": str(venv_dir.resolve()),
        "package_version": package_version,
        "torch_backend": torch_backend,
    }
    manifest["providers"] = providers_section

    candidate = project_dir / f".asr_runtime.{uuid.uuid4().hex}.candidate.json"
    try:
        atomic_write_json(candidate, manifest)
        # Fully validate the written candidate before atomically promoting it.
        if _parse_provider_runtime_from_payload(read_json_object(candidate), normalized) is None:
            raise ValueError("manifest verification failed")
        os.replace(candidate, destination)
    finally:
        candidate.unlink(missing_ok=True)
    return destination


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="subtitle-translation setup-asr",
        description="Install an isolated managed Python runtime for Parakeet (onnx-asr) or Qwen3-ASR",
    )
    parser.add_argument(
        "provider",
        choices=["parakeet", "qwen_asr", "qwen-asr"],
        help="ASR provider runtime to install",
    )
    parser.add_argument(
        "--device",
        default="auto",
        choices=["auto", "cuda", "cuda128", "cpu"],
        help="Target accelerator backend (default: auto)",
    )
    parser.add_argument(
        "--python",
        dest="python_version",
        default="",
        help="Override Python version passed to uv venv",
    )
    parser.add_argument("--project-dir", default=None, help="Project configuration directory")
    args = parser.parse_args(argv)
    config = ProjectConfig.load(args.project_dir)
    try:
        path = install_provider_runtime(
            config.project_dir,
            args.provider,
            device=args.device,
            python_version=args.python_version,
        )
    except (OSError, ValueError) as error:
        print(f"Error: ASR setup failed: {error}", file=sys.stderr)
        return 1
    print(f"ASR runtime ready ({normalize_asr_provider(args.provider)}): {path}")
    return 0
