"""Unified ASR provider registry, settings, runtime management, and lazy backend dispatch."""

from __future__ import annotations

from typing import Any

from .audio import crop_wav_window, plan_audio_windows, read_wav_metadata
from .normalize import aggregate_subword_tokens_to_words, normalize_source_results_to_transcript
from .runtime import (
    MANAGED_ASR_PROVIDERS,
    ManagedAsrRuntime,
    install_provider_runtime,
    load_managed_provider_runtime,
    preflight_asr,
)
from .schema import (
    ASR_PROVIDERS,
    AsrCapabilities,
    AsrSettings,
    AudioWindow,
    DEFAULT_PARAKEET_MODEL,
    DEFAULT_QWEN_ASR_MODEL,
    DEFAULT_WHISPER_MODEL,
    SegmentTiming,
    SourceResult,
    WordTiming,
    detect_asr_device,
    iso_to_qwen_language,
    normalize_asr_provider,
    normalize_parakeet_model,
    qwen_language_to_iso,
    sanitize_endpoint_for_identity,
)


def create_asr_backend(settings: AsrSettings, *, alignment_language: str = "") -> Any:
    """Lazily instantiate the configured ASR backend without eager-importing unselected engines."""
    if settings.provider == "parakeet":
        from .backends.parakeet import ParakeetBackend

        return ParakeetBackend(settings, alignment_language=alignment_language)
    if settings.provider == "qwen_asr":
        from .backends.qwen_asr import QwenAsrBackend

        return QwenAsrBackend(settings, alignment_language=alignment_language)
    raise ValueError(f"create_asr_backend does not handle provider={settings.provider!r}; use WhisperX backend")


def transcribe_wav_with_provider(
    wav_path: str,
    settings: AsrSettings,
    *,
    source_language: str = "",
) -> dict[str, Any]:
    """One-shot transcription helper for single-video CLI / pipeline execution."""
    backend = create_asr_backend(settings)
    try:
        return backend.transcribe(wav_path, source_language)
    finally:
        backend.unload()


__all__ = [
    "ASR_PROVIDERS",
    "AsrCapabilities",
    "AsrSettings",
    "AudioWindow",
    "DEFAULT_PARAKEET_MODEL",
    "DEFAULT_QWEN_ASR_MODEL",
    "DEFAULT_WHISPER_MODEL",
    "MANAGED_ASR_PROVIDERS",
    "ManagedAsrRuntime",
    "SegmentTiming",
    "SourceResult",
    "WordTiming",
    "aggregate_subword_tokens_to_words",
    "create_asr_backend",
    "crop_wav_window",
    "detect_asr_device",
    "install_provider_runtime",
    "iso_to_qwen_language",
    "load_managed_provider_runtime",
    "normalize_asr_provider",
    "normalize_parakeet_model",
    "normalize_source_results_to_transcript",
    "plan_audio_windows",
    "preflight_asr",
    "qwen_language_to_iso",
    "read_wav_metadata",
    "sanitize_endpoint_for_identity",
    "transcribe_wav_with_provider",
]
