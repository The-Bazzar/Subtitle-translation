"""Parakeet TDT ASR backend powered by lightweight cross-platform `onnx-asr`."""

from __future__ import annotations

import gc
import importlib.metadata
import tempfile
from pathlib import Path
from typing import Any

from ..audio import crop_wav_window, plan_audio_windows
from ..normalize import aggregate_subword_tokens_to_words, normalize_source_results_to_transcript
from ..runtime import load_managed_provider_runtime
from ..schema import AsrCapabilities, AsrSettings, AudioWindow, SourceResult
from . import SubprocessAsrClient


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
        if raw_ends:
            if not isinstance(raw_ends, list):
                raise TypeError("onnx-asr end_timestamps must be a list")
            end_timestamps = raw_ends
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
        if raw_ends:
            end_timestamps = list(raw_ends)
    else:
        raise TypeError(f"unsupported onnx-asr recognize() return type: {type(payload).__name__}")

    cleaned = text.strip()
    if not cleaned:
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
            text="",
            native_segments=(),
            native_words=(),
            timing_basis="input_window",
            status="empty",
        )

    words = tuple(
        aggregate_subword_tokens_to_words(
            tokens,
            timestamps,
            end_timestamps=end_timestamps,
            window_start=window.start,
            window_end=window.end,
        )
    ) if tokens and timestamps else ()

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


class ParakeetBackend:
    """Parakeet TDT adapter using `onnx-asr` (in-process or managed isolated venv)."""

    capabilities = PARAKEET_CAPABILITIES

    def __init__(self, settings: AsrSettings, *, alignment_language: str = "") -> None:
        self._settings = settings
        self._alignment_only = bool(alignment_language)
        self._model: Any = None
        self._client: SubprocessAsrClient | None = None
        self._runtime_version = ""
        if not self._alignment_only:
            self._load()

    def _load(self) -> None:
        managed = load_managed_provider_runtime(self._settings.project_dir or None, "parakeet")
        if managed is not None:
            client = SubprocessAsrClient(managed.python_command)
            client.start()
            try:
                response = client.request(
                    {
                        "op": "load",
                        "provider": "parakeet",
                        "config": {
                            "model": self._settings.model,
                            "device": self._settings.device,
                            "quantization": self._settings.parakeet_quantization,
                            "hf_token": self._settings.hf_token,
                        },
                    }
                )
            except Exception:
                client.close()
                raise
            self._client = client
            self._runtime_version = str(response.get("runtime_version") or managed.package_version)
            return

        try:
            import onnx_asr
        except ImportError as exc:
            raise RuntimeError(
                "Parakeet requires `onnx-asr`. Run `subtitle-translation setup-asr parakeet` "
                "or install `onnx-asr[hub,cpu]` / `onnx-asr[hub,gpu]`."
            ) from exc

        providers: list[str] | None = None
        try:
            import onnxruntime as ort

            if self._settings.device.startswith("cuda") and hasattr(ort, "preload_dlls"):
                try:
                    ort.preload_dlls()
                except Exception:
                    pass
            available = list(ort.get_available_providers())
            if self._settings.device.startswith("cuda") and "CUDAExecutionProvider" in available:
                providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            elif self._settings.device == "cpu":
                providers = ["CPUExecutionProvider"]
        except ImportError:
            providers = ["CPUExecutionProvider"] if self._settings.device == "cpu" else None

        kwargs: dict[str, Any] = {}
        if self._settings.parakeet_quantization:
            kwargs["quantization"] = self._settings.parakeet_quantization
        if providers:
            kwargs["providers"] = providers

        import inspect
        import re
        import shutil
        from ..runtime import default_runtime_root

        accepts_path = "path" in inspect.signature(onnx_asr.load_model).parameters
        is_local_path = self._settings.model.startswith("./") or Path(self._settings.model).is_dir()
        if accepts_path and is_local_path and not self._settings.model.startswith("./"):
            self._model = onnx_asr.load_model(None, path=self._settings.model, **kwargs).with_timestamps()
        elif accepts_path and not is_local_path:
            safe = re.sub(
                r"[^A-Za-z0-9._-]+",
                "_",
                f"{self._settings.model}__{self._settings.parakeet_quantization or 'default'}",
            ).strip("._") or "parakeet"
            local_dir = default_runtime_root() / "models" / "parakeet" / safe
            local_dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._model = onnx_asr.load_model(self._settings.model, path=local_dir, **kwargs).with_timestamps()
            except FileNotFoundError:
                if local_dir.exists():
                    shutil.rmtree(local_dir, ignore_errors=True)
                    self._model = onnx_asr.load_model(self._settings.model, path=local_dir, **kwargs).with_timestamps()
                else:
                    raise
        else:
            self._model = onnx_asr.load_model(self._settings.model, **kwargs).with_timestamps()
        try:
            self._runtime_version = importlib.metadata.version("onnx-asr")
        except importlib.metadata.PackageNotFoundError:
            self._runtime_version = ""

    def _recognize_window(self, window_wav: Path) -> Any:
        if self._client is not None:
            response = self._client.request(
                {
                    "op": "transcribe_window",
                    "audio_path": str(window_wav),
                }
            )
            return response["data"]
        if self._model is None:
            raise RuntimeError("Parakeet model is not loaded")
        return self._model.recognize(str(window_wav))

    def transcribe(self, wav_path: str, source_language: str) -> dict[str, Any]:
        language = (source_language or self._settings.source_language or "en").strip().lower()
        windows = plan_audio_windows(
            wav_path,
            target_seconds=self._settings.window_target_seconds,
            max_seconds=self._settings.window_max_seconds,
        )
        results: list[SourceResult] = []
        if windows:
            with tempfile.TemporaryDirectory(prefix="parakeet-win-") as tmp_dir:
                tmp_root = Path(tmp_dir)
                for window in windows:
                    clip_path = crop_wav_window(
                        wav_path,
                        tmp_root / f"{window.input_id}.wav",
                        window.start_sample,
                        window.end_sample,
                    )
                    raw = self._recognize_window(clip_path)
                    results.append(
                        parse_onnx_asr_window_payload(
                            raw,
                            window,
                            model=self._settings.model,
                            requested_language=language,
                            runtime_version=self._runtime_version,
                        )
                    )
        return normalize_source_results_to_transcript(
            results,
            language=language,
            provider="parakeet",
            backend="onnx_asr",
            model=self._settings.model,
            runtime_version=self._runtime_version,
        )

    def align(self, wav_path: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
        """Pass-through alignment preserving Parakeet native word timestamps."""
        del wav_path
        normalized_segments: list[dict[str, Any]] = []
        for seg in segments:
            item = dict(seg)
            if not isinstance(item.get("words"), list):
                item["words"] = []
            normalized_segments.append(item)
        return {"segments": normalized_segments}

    def unload(self) -> None:
        if self._client is not None:
            try:
                self._client.request({"op": "unload"})
            except Exception:
                pass
            self._client.close()
            self._client = None
        if self._model is not None:
            self._model = None
            gc.collect()
