"""Parakeet TDT ASR backend powered by lightweight cross-platform `onnx-asr`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import subprocess_worker
from ..normalize import aggregate_subword_tokens_to_words, normalize_source_results_to_transcript
from ..runtime import load_managed_provider_runtime
from ..schema import AsrCapabilities, AsrSettings, AudioWindow, SourceResult
from . import ManagedAsrBackend


PARAKEET_CAPABILITIES = AsrCapabilities(
    provider="parakeet",
    backend="onnx_asr",
    profile="parakeet-onnx-asr-v1",
    supports_word_timestamps=True,
    supports_language_hint=False,
    requires_windowing=True,
)


def parse_onnx_asr_window_payload(
    payload: Any,
    window: AudioWindow,
    *,
    model: str,
    requested_language: str,
    runtime_version: str = "",
) -> SourceResult:
    """Validate an `onnx-asr` result (object, dict, or str) into SourceResult v1."""
    tokens: list[str] = []
    timestamps: list[float] = []
    end_timestamps: list[float] | None = None
    native_language = ""

    if isinstance(payload, str):
        text = payload
    elif isinstance(payload, dict):
        raw_text = payload.get("text")
        if not isinstance(raw_text, str):
            raise TypeError("onnx-asr payload dict must contain a string 'text' field")
        text = raw_text
        raw_tokens = payload.get("tokens") or []
        raw_timestamps = payload.get("timestamps") or []
        if not isinstance(raw_tokens, list) or not isinstance(raw_timestamps, list):
            raise TypeError("onnx-asr tokens and timestamps must be lists")
        tokens = raw_tokens
        timestamps = raw_timestamps
        raw_ends = payload.get("end_timestamps")
        if raw_ends is not None:
            if not isinstance(raw_ends, list):
                raise TypeError("onnx-asr end_timestamps must be a list")
            end_timestamps = raw_ends or None
        native_language = str(payload.get("native_language") or "")
        if payload.get("runtime_version"):
            runtime_version = str(payload["runtime_version"])
    elif hasattr(payload, "text"):
        raw_text = getattr(payload, "text")
        if not isinstance(raw_text, str):
            raise TypeError(f"onnx-asr result.text must be a string, got {type(raw_text).__name__}")
        text = raw_text
        raw_tokens = getattr(payload, "tokens", None)
        raw_timestamps = getattr(payload, "timestamps", None)
        raw_ends = getattr(payload, "end_timestamps", None)
        if raw_tokens is not None:
            tokens = list(raw_tokens)
        if raw_timestamps is not None:
            timestamps = list(raw_timestamps)
        if raw_ends is not None:
            end_timestamps = list(raw_ends) or None
    else:
        raise TypeError(f"unsupported onnx-asr recognize() return type: {type(payload).__name__}")

    cleaned = text.strip()
    if not cleaned:
        return SourceResult.empty(
            provider="parakeet",
            backend="onnx_asr",
            model=model,
            runtime_version=runtime_version,
            window=window,
            requested_language=requested_language,
            native_language=native_language,
        )

    words = (
        tuple(
            aggregate_subword_tokens_to_words(
                tokens,
                timestamps,
                end_timestamps=end_timestamps,
                window_start=window.start,
                window_end=window.end,
            )
        )
        if (tokens or timestamps)
        else ()
    )

    return SourceResult(
        source_id=f"parakeet:{window.input_id}",
        provider="parakeet",
        backend="onnx_asr",
        model=model,
        runtime_version=runtime_version,
        input_id=window.input_id,
        input_range=window.to_range_dict(),
        requested_language=requested_language,
        native_language=native_language,
        text=cleaned,
        native_segments=(),
        native_words=words,
        timing_basis="native_words" if words else "input_window",
        status="ok",
    )


class ParakeetBackend(ManagedAsrBackend):
    """Parakeet TDT adapter using `onnx-asr` (in-process or managed isolated venv)."""

    capabilities = PARAKEET_CAPABILITIES

    def __init__(self, settings: AsrSettings, *, alignment_language: str = "") -> None:
        super().__init__(settings, alignment_language=alignment_language)
        if not self._alignment_only:
            self._load()

    def _load(self) -> None:
        worker_config = {
            "model": self._settings.model,
            "device": self._settings.device,
            "quantization": self._settings.parakeet_quantization,
            "hf_token": self._settings.hf_token,
        }
        managed = load_managed_provider_runtime(self._settings.project_dir or None, "parakeet")
        if managed is not None:
            self._start_managed_worker(
                managed.python_command,
                provider="parakeet",
                config=worker_config,
                fallback_version=managed.package_version,
            )
            return

        try:
            state = subprocess_worker._load_parakeet(worker_config)
        except ImportError as exc:
            raise RuntimeError(
                "Parakeet requires `onnx-asr`. Run `subtitle-translation setup-asr parakeet` "
                "or install `onnx-asr[hub,cpu]` / `onnx-asr[hub,gpu]`."
            ) from exc
        self._model = state["model"]
        self._runtime_version = str(state.get("runtime_version") or "")

    def _recognize_window(self, window_wav: Path) -> Any:
        if self._client is not None:
            return self._client.request(
                {"op": "transcribe_window", "audio_path": str(window_wav)}
            )["data"]
        if self._model is None:
            raise RuntimeError("Parakeet model is not loaded")
        return self._model.recognize(str(window_wav))

    def transcribe(self, wav_path: str, source_language: str) -> dict[str, Any]:
        language = (source_language or self._settings.source_language or "en").strip().lower()
        results = self._run_windowed(
            wav_path,
            temp_prefix="parakeet-win-",
            transcribe_window=lambda clip, win: parse_onnx_asr_window_payload(
                self._recognize_window(clip),
                win,
                model=self._settings.model,
                requested_language=language,
                runtime_version=self._runtime_version,
            ),
        )
        return normalize_source_results_to_transcript(
            results,
            language=language,
            provider="parakeet",
            backend="onnx_asr",
            model=self._settings.model,
            runtime_version=self._runtime_version,
        )
