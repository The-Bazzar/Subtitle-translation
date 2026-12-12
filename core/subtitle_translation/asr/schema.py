"""Shared ASR provider types, settings, capabilities, and SourceResult v1."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import langcodes


ASR_PROVIDERS = ("whisperx", "parakeet", "qwen_asr")
ASR_PROVIDER_ALIASES = {
    "whisperx": "whisperx",
    "whisper": "whisperx",
    "parakeet": "parakeet",
    "parakeet-tdt": "parakeet",
    "parakeet_tdt": "parakeet",
    "onnx-asr": "parakeet",
    "onnx_asr": "parakeet",
    "qwen_asr": "qwen_asr",
    "qwen-asr": "qwen_asr",
    "qwen3-asr": "qwen_asr",
    "qwen3_asr": "qwen_asr",
    "qwen": "qwen_asr",
}

DEFAULT_WHISPER_MODEL = "large-v3-turbo"
DEFAULT_PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v3"
DEFAULT_QWEN_ASR_MODEL = "Qwen/Qwen3-ASR-1.7B"

PARAKEET_MODEL_ALIASES = {
    "nvidia/parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3",
    "parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3",
    "nvidia/parakeet-tdt-0.6b-v2": "nemo-parakeet-tdt-0.6b-v2",
    "parakeet-tdt-0.6b-v2": "nemo-parakeet-tdt-0.6b-v2",
}

DEFAULT_WINDOW_TARGET_SECONDS = 25.0
DEFAULT_WINDOW_MAX_SECONDS = 45.0
HARD_WINDOW_MAX_SECONDS = 55.0
DEFAULT_QWEN_TIMEOUT_SECONDS = 300.0

# Qwen3-ASR official SDK language names (qwen_asr.inference.utils.SUPPORTED_LANGUAGES).
ISO_TO_QWEN_LANGUAGE = {
    "zh": "Chinese",
    "en": "English",
    "yue": "Cantonese",
    "ar": "Arabic",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "pt": "Portuguese",
    "id": "Indonesian",
    "it": "Italian",
    "ko": "Korean",
    "ru": "Russian",
    "th": "Thai",
    "vi": "Vietnamese",
    "ja": "Japanese",
    "tr": "Turkish",
    "hi": "Hindi",
    "ms": "Malay",
    "nl": "Dutch",
    "sv": "Swedish",
    "da": "Danish",
    "fi": "Finnish",
    "pl": "Polish",
    "cs": "Czech",
    "fil": "Filipino",
    "tl": "Filipino",
    "fa": "Persian",
    "el": "Greek",
    "ro": "Romanian",
    "hu": "Hungarian",
    "mk": "Macedonian",
}
QWEN_LANGUAGE_TO_ISO = {name.lower(): code for code, name in ISO_TO_QWEN_LANGUAGE.items() if code != "tl"}


def normalize_asr_provider(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return "whisperx"
    provider = ASR_PROVIDER_ALIASES.get(value)
    if provider is None:
        supported = ", ".join(ASR_PROVIDERS)
        raise ValueError(f"ASR_PROVIDER must be one of: {supported} (got: {raw!r})")
    return provider


def normalize_parakeet_model(raw: str | None) -> str:
    value = str(raw or "").strip()
    if not value:
        return DEFAULT_PARAKEET_MODEL
    return PARAKEET_MODEL_ALIASES.get(value.lower(), value)


def iso_to_qwen_language(language: str | None) -> str | None:
    raw = str(language or "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    if lowered in QWEN_LANGUAGE_TO_ISO:
        return ISO_TO_QWEN_LANGUAGE[QWEN_LANGUAGE_TO_ISO[lowered]]
    try:
        parsed = langcodes.Language.get(raw.replace("_", "-"), normalize=True)
        if parsed.is_valid() and parsed.language and parsed.language != "und":
            code = parsed.language.lower()
            if code in ISO_TO_QWEN_LANGUAGE:
                return ISO_TO_QWEN_LANGUAGE[code]
    except ValueError:
        pass
    try:
        found = langcodes.find(raw)
        if found.language and found.language.lower() in ISO_TO_QWEN_LANGUAGE:
            return ISO_TO_QWEN_LANGUAGE[found.language.lower()]
    except LookupError:
        pass
    return None


def qwen_language_to_iso(native_language: str | None, *, fallback: str = "") -> str:
    raw = str(native_language or "").strip()
    if raw:
        # Never silently coerce mixed languages (e.g. "English, Chinese") to a single code.
        if any(sep in raw for sep in (",", "/", ";", "+")):
            raw = ""
    if raw:
        lowered = raw.lower()
        if lowered in QWEN_LANGUAGE_TO_ISO:
            return QWEN_LANGUAGE_TO_ISO[lowered]
        try:
            parsed = langcodes.Language.get(raw.replace("_", "-"), normalize=True)
            if parsed.is_valid() and parsed.language and parsed.language != "und":
                return parsed.language.lower()
        except ValueError:
            pass
        try:
            found = langcodes.find(raw)
            if found.language and found.language != "und":
                return found.language.lower()
        except LookupError:
            pass
    if fallback:
        try:
            parsed = langcodes.Language.get(fallback.strip().replace("_", "-"), normalize=True)
            if parsed.is_valid() and parsed.language and parsed.language != "und":
                return parsed.language.lower()
        except ValueError:
            pass
    return "en"


def sanitize_endpoint_for_identity(base_url: str) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    hostname = (parts.hostname or "").lower()
    netloc = f"{hostname}:{parts.port}" if parts.port else hostname
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))


def _parse_positive_float(values: Mapping[str, str], key: str, default: float, *, max_value: float | None = None) -> float:
    raw = str(values.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError as error:
        raise ValueError(f"{key} must be a positive number") from error
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{key} must be a positive number")
    if max_value is not None and parsed > max_value:
        raise ValueError(f"{key} must be <= {max_value:g}")
    return parsed


def detect_asr_device(values: Mapping[str, str]) -> str:
    configured = str(values.get("ASR_DEVICE", "") or values.get("WHISPER_DEVICE", "") or "").strip().lower()
    if configured:
        return configured
    torch_backend = str(values.get("TORCH_BACKEND", "auto") or "auto").strip().lower()
    if torch_backend == "cpu":
        return "cpu"
    if torch_backend == "cuda128":
        return "cuda"
    if shutil.which("nvidia-smi"):
        completed = subprocess.run(
            ["nvidia-smi"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if completed.returncode == 0:
            return "cuda"
    return "cpu"


@dataclass(frozen=True)
class AsrCapabilities:
    provider: str
    backend: str
    profile: str
    supports_word_timestamps: bool
    supports_language_hint: bool
    requires_windowing: bool


@dataclass(frozen=True)
class AudioWindow:
    input_id: str
    start_sample: int
    end_sample: int
    sample_rate: int = 16000

    @property
    def start(self) -> float:
        return self.start_sample / self.sample_rate

    @property
    def end(self) -> float:
        return self.end_sample / self.sample_rate

    @property
    def duration(self) -> float:
        return (self.end_sample - self.start_sample) / self.sample_rate

    def to_range_dict(self) -> dict[str, Any]:
        return {
            "start": round(self.start, 6),
            "end": round(self.end, 6),
            "start_sample": self.start_sample,
            "end_sample": self.end_sample,
        }


@dataclass(frozen=True)
class WordTiming:
    word: str
    start: float
    end: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "word": self.word,
            "start": round(float(self.start), 4),
            "end": round(float(self.end), 4),
        }


@dataclass(frozen=True)
class SegmentTiming:
    text: str
    start: float
    end: float
    words: tuple[WordTiming, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": round(float(self.start), 4),
            "end": round(float(self.end), 4),
            "text": self.text,
            "words": [word.to_dict() for word in self.words],
        }


@dataclass(frozen=True)
class SourceResult:
    """Provider-neutral ASR candidate result (SourceResult v1)."""

    source_id: str
    provider: str
    backend: str
    model: str
    runtime_version: str
    input_id: str
    input_range: dict[str, Any]
    requested_language: str
    native_language: str
    text: str
    native_segments: tuple[SegmentTiming, ...] = ()
    native_words: tuple[WordTiming, ...] = ()
    timing_basis: str = "input_window"
    status: str = "ok"
    error: str = ""
    schema_version: int = 1

    def summary_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_id": self.source_id,
            "provider": self.provider,
            "backend": self.backend,
            "model": self.model,
            "runtime_version": self.runtime_version,
            "input_id": self.input_id,
            "input_range": dict(self.input_range),
            "requested_language": self.requested_language,
            "native_language": self.native_language,
            "timing_basis": self.timing_basis,
            "status": self.status,
            **({"error": self.error} if self.error else {}),
        }


@dataclass(frozen=True)
class AsrSettings:
    provider: str = "whisperx"
    model: str = DEFAULT_WHISPER_MODEL
    device: str = "cpu"
    compute_type: str = "float32"
    align_model: str = ""
    source_language: str = ""
    project_dir: str = ""
    parakeet_quantization: str = ""
    qwen_base_url: str = ""
    qwen_aligner_model: str = ""
    qwen_timeout: float = DEFAULT_QWEN_TIMEOUT_SECONDS
    window_target_seconds: float = DEFAULT_WINDOW_TARGET_SECONDS
    window_max_seconds: float = DEFAULT_WINDOW_MAX_SECONDS
    hf_token: str = field(default="", repr=False)
    qwen_api_key: str = field(default="", repr=False)

    @property
    def backend_name(self) -> str:
        if self.provider == "whisperx":
            return "whisperx"
        if self.provider == "parakeet":
            return "onnx_asr"
        if self.provider == "qwen_asr":
            return "qwen_asr_http" if self.qwen_base_url else "qwen_asr_local"
        raise ValueError(f"unsupported ASR provider: {self.provider}")

    def cache_options(self) -> dict[str, Any]:
        """Return cache/fingerprint options without secrets or API keys."""
        if self.provider == "whisperx":
            return {"batch_size": 8}
        if self.provider == "parakeet":
            options: dict[str, Any] = {
                "provider": "parakeet",
                "backend": "onnx_asr",
                "window_target_seconds": self.window_target_seconds,
                "window_max_seconds": self.window_max_seconds,
            }
            if self.parakeet_quantization:
                options["quantization"] = self.parakeet_quantization
            return options
        options = {
            "provider": "qwen_asr",
            "backend": self.backend_name,
            "window_target_seconds": self.window_target_seconds,
            "window_max_seconds": self.window_max_seconds,
        }
        if self.qwen_base_url:
            options["endpoint"] = sanitize_endpoint_for_identity(self.qwen_base_url)
        elif self.qwen_aligner_model:
            options["aligner_model"] = self.qwen_aligner_model
        return options

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        project_dir: str | Path | None = None,
        provider_override: str = "",
        model_override: str = "",
        device_override: str = "",
        align_model_override: str = "",
    ) -> "AsrSettings":
        values = os.environ if environ is None else environ
        provider = normalize_asr_provider(provider_override or values.get("ASR_PROVIDER", ""))
        device = (device_override or detect_asr_device(values)).strip().lower() or "cpu"
        compute_type = "float16" if device.startswith("cuda") else "float32"
        unified_model = str(model_override or values.get("ASR_MODEL", "") or "").strip()
        if provider == "whisperx":
            model = unified_model or str(values.get("WHISPER_MODEL", "") or "").strip() or DEFAULT_WHISPER_MODEL
        elif provider == "parakeet":
            model = normalize_parakeet_model(
                unified_model or str(values.get("PARAKEET_MODEL", "") or "").strip()
            )
        else:
            model = (
                unified_model
                or str(values.get("QWEN_ASR_MODEL", "") or "").strip()
                or DEFAULT_QWEN_ASR_MODEL
            )

        target_seconds = _parse_positive_float(
            values,
            "ASR_WINDOW_TARGET_SECONDS",
            DEFAULT_WINDOW_TARGET_SECONDS,
            max_value=HARD_WINDOW_MAX_SECONDS,
        )
        max_seconds = _parse_positive_float(
            values,
            "ASR_WINDOW_MAX_SECONDS",
            DEFAULT_WINDOW_MAX_SECONDS,
            max_value=HARD_WINDOW_MAX_SECONDS,
        )
        if target_seconds > max_seconds:
            raise ValueError("ASR_WINDOW_TARGET_SECONDS must be <= ASR_WINDOW_MAX_SECONDS")
        qwen_timeout = _parse_positive_float(
            values,
            "QWEN_ASR_TIMEOUT",
            DEFAULT_QWEN_TIMEOUT_SECONDS,
        )
        root = str(Path(project_dir).expanduser().resolve()) if project_dir else str(
            values.get("SUBTITLE_TRANSLATION_PROJECT_DIR", "") or ""
        ).strip()
        return cls(
            provider=provider,
            model=model,
            device=device,
            compute_type=compute_type,
            align_model=(align_model_override or str(values.get("WHISPER_ALIGN_MODEL", "") or "").strip()),
            source_language=str(values.get("SOURCE_LANG", "") or "").strip(),
            project_dir=root,
            parakeet_quantization=str(values.get("PARAKEET_QUANTIZATION", "") or "").strip(),
            qwen_base_url=str(values.get("QWEN_ASR_BASE_URL", "") or "").strip(),
            qwen_aligner_model=str(values.get("QWEN_ASR_ALIGNER_MODEL", "") or "").strip(),
            qwen_timeout=qwen_timeout,
            window_target_seconds=target_seconds,
            window_max_seconds=max_seconds,
            hf_token=(
                str(values.get("HF_TOKEN", "") or "").strip()
                or str(values.get("HUGGING_FACE_HUB_TOKEN", "") or "").strip()
            ),
            qwen_api_key=str(values.get("QWEN_ASR_API_KEY", "") or "").strip(),
        )
