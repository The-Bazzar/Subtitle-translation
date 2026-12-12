"""Qwen3-ASR backend supporting local `qwen_asr` (with optional ForcedAligner) and HTTP/vLLM endpoints."""

from __future__ import annotations

import gc
import importlib.metadata
import json
import math
import tempfile
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..audio import crop_wav_window, plan_audio_windows
from ..normalize import normalize_source_results_to_transcript
from ..runtime import load_managed_provider_runtime
from ..schema import (
    AsrCapabilities,
    AsrSettings,
    AudioWindow,
    SegmentTiming,
    SourceResult,
    WordTiming,
    iso_to_qwen_language,
    qwen_language_to_iso,
)
from . import SubprocessAsrClient


QWEN_LOCAL_CAPABILITIES = AsrCapabilities(
    provider="qwen_asr",
    backend="qwen_asr_local",
    profile="qwen3-asr-transformers-v1",
    supports_word_timestamps=True,  # when QWEN_ASR_ALIGNER_MODEL is configured
    supports_language_hint=True,
    requires_windowing=True,
)

QWEN_HTTP_CAPABILITIES = AsrCapabilities(
    provider="qwen_asr",
    backend="qwen_asr_http",
    profile="qwen3-asr-openai-http-v1",
    supports_word_timestamps=True,  # when server returns verbose_json words/segments
    supports_language_hint=True,
    requires_windowing=True,
)


def _finite_nonneg(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or result < -0.001:
        raise ValueError(f"{label} must be finite and non-negative (got {result})")
    return max(0.0, result)


def _parse_word_items(raw_words: Sequence[Any], window: AudioWindow) -> tuple[WordTiming, ...]:
    words: list[WordTiming] = []
    for idx, entry in enumerate(raw_words):
        if isinstance(entry, dict):
            word_text = entry.get("word", entry.get("text"))
            rel_start = entry.get("start", entry.get("start_time"))
            rel_end = entry.get("end", entry.get("end_time"))
        else:
            word_text = getattr(entry, "text", getattr(entry, "word", None))
            rel_start = getattr(entry, "start_time", getattr(entry, "start", None))
            rel_end = getattr(entry, "end_time", getattr(entry, "end", None))
        if not isinstance(word_text, str):
            raise TypeError(f"Qwen timestamp item #{idx} is missing string text")
        cleaned = word_text.strip()
        if not cleaned:
            continue
        start = _finite_nonneg(rel_start, f"word #{idx}.start") + window.start
        end = _finite_nonneg(rel_end, f"word #{idx}.end") + window.start
        if end < start:
            raise ValueError(f"Qwen timestamp item #{idx} has end < start ({end} < {start})")
        start = min(start, window.end)
        end = min(max(start, end), window.end)
        words.append(WordTiming(word=cleaned, start=start, end=end))
    return tuple(words)


def parse_qwen_local_window_payload(
    payload: Any,
    window: AudioWindow,
    *,
    model: str,
    requested_language: str,
    has_aligner: bool = False,
    runtime_version: str = "",
) -> SourceResult:
    """Validate local `qwen_asr` transcription payload into SourceResult v1."""
    if isinstance(payload, dict):
        text = payload.get("text")
        native_language = payload.get("native_language", payload.get("language", ""))
        raw_words = payload.get("words") or []
        if payload.get("runtime_version"):
            runtime_version = str(payload["runtime_version"])
    elif hasattr(payload, "text"):
        text = getattr(payload, "text")
        native_language = getattr(payload, "language", "") or ""
        raw_stamps = getattr(payload, "time_stamps", None)
        if raw_stamps is None:
            raw_words = []
        else:
            items = getattr(raw_stamps, "items", raw_stamps)
            raw_words = list(raw_stamps if callable(items) else items)
    else:
        raise TypeError(f"unsupported qwen_asr result type: {type(payload).__name__}")

    if not isinstance(text, str):
        raise TypeError(f"qwen_asr result.text must be a string, got {type(text).__name__}")
    if native_language is None:
        native_language = ""
    if not isinstance(native_language, str):
        raise TypeError(f"qwen_asr result.language must be a string, got {type(native_language).__name__}")

    cleaned = text.strip()
    if not cleaned:
        return SourceResult(
            source_id=f"qwen_asr:{window.input_id}",
            provider="qwen_asr",
            backend="qwen_asr_local",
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

    words = _parse_word_items(raw_words, window) if (has_aligner and raw_words) else ()
    return SourceResult(
        source_id=f"qwen_asr:{window.input_id}",
        provider="qwen_asr",
        backend="qwen_asr_local",
        model=model,
        runtime_version=runtime_version,
        input_id=window.input_id,
        input_range=window.to_range_dict(),
        requested_language=requested_language,
        native_language=native_language,
        text=cleaned,
        native_segments=(),
        native_words=words,
        timing_basis="forced_aligner" if words else "input_window",
        status="ok",
    )


def parse_qwen_http_window_payload(
    payload: Any,
    window: AudioWindow,
    *,
    model: str,
    requested_language: str,
) -> SourceResult:
    """Validate an OpenAI-compatible / vLLM `/audio/transcriptions` response into SourceResult v1."""
    if not isinstance(payload, dict):
        raise TypeError(f"HTTP ASR endpoint returned non-object JSON: {type(payload).__name__}")
    raw_text = payload.get("text")
    if not isinstance(raw_text, str):
        raise TypeError("HTTP ASR response is missing a string 'text' field")
    native_language = payload.get("language") or ""
    if not isinstance(native_language, str):
        native_language = ""
    cleaned = raw_text.strip()
    if not cleaned:
        return SourceResult(
            source_id=f"qwen_asr:{window.input_id}",
            provider="qwen_asr",
            backend="qwen_asr_http",
            model=model,
            runtime_version="http",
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

    native_words: tuple[WordTiming, ...] = ()
    raw_words = payload.get("words")
    if isinstance(raw_words, list) and raw_words:
        native_words = _parse_word_items(raw_words, window)

    native_segments: list[SegmentTiming] = []
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list) and raw_segments:
        for idx, seg in enumerate(raw_segments):
            if not isinstance(seg, dict) or not isinstance(seg.get("text"), str):
                raise TypeError(f"HTTP ASR segment #{idx} must be an object with string 'text'")
            seg_text = seg["text"].strip()
            if not seg_text:
                continue
            seg_start = _finite_nonneg(seg.get("start"), f"segment #{idx}.start") + window.start
            seg_end = _finite_nonneg(seg.get("end"), f"segment #{idx}.end") + window.start
            if seg_end < seg_start:
                raise ValueError(f"HTTP ASR segment #{idx} has end < start")
            seg_start = min(seg_start, window.end)
            seg_end = min(max(seg_start, seg_end), window.end)
            seg_words: tuple[WordTiming, ...] = ()
            if isinstance(seg.get("words"), list) and seg["words"]:
                seg_words = _parse_word_items(seg["words"], window)
            native_segments.append(
                SegmentTiming(text=seg_text, start=seg_start, end=seg_end, words=seg_words)
            )

    if native_words or any(seg.words for seg in native_segments):
        basis = "native_words"
    elif native_segments:
        basis = "native_segments"
    else:
        basis = "input_window"

    return SourceResult(
        source_id=f"qwen_asr:{window.input_id}",
        provider="qwen_asr",
        backend="qwen_asr_http",
        model=model,
        runtime_version="http",
        input_id=window.input_id,
        input_range=window.to_range_dict(),
        requested_language=requested_language,
        native_language=native_language,
        text=cleaned,
        native_segments=tuple(native_segments),
        native_words=native_words,
        timing_basis=basis,
        status="ok",
    )


def build_transcriptions_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("QWEN_ASR_BASE_URL is empty")
    if cleaned.endswith("/audio/transcriptions"):
        return cleaned
    return f"{cleaned}/audio/transcriptions"


def _encode_multipart_form(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/wav",
) -> tuple[bytes, str]:
    boundary = f"----SubtitleTranslation{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _post_audio_transcription(
    url: str,
    *,
    wav_path: Path,
    model: str,
    language: str,
    api_key: str,
    timeout: float,
    response_format: str = "verbose_json",
) -> dict[str, Any]:
    fields: list[tuple[str, str]] = [
        ("model", model),
        ("response_format", response_format),
    ]
    if language:
        fields.append(("language", language))
    body, content_type = _encode_multipart_form(
        fields,
        file_field="file",
        filename=wav_path.name,
        file_bytes=wav_path.read_bytes(),
    )
    headers = {
        "Content-Type": content_type,
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        if response_format == "verbose_json" and error.code in {400, 422}:
            return _post_audio_transcription(
                url,
                wav_path=wav_path,
                model=model,
                language=language,
                api_key=api_key,
                timeout=timeout,
                response_format="json",
            )
        detail = ""
        try:
            detail = error.read().decode("utf-8", errors="replace").strip()[:300]
        except OSError:
            pass
        raise RuntimeError(
            f"Qwen HTTP ASR request failed with HTTP {error.code}: {detail or error.reason}"
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Qwen HTTP ASR request failed: {error.reason}") from error
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise TypeError(f"Qwen HTTP ASR endpoint returned non-object JSON: {type(parsed).__name__}")
    return parsed


class QwenAsrBackend:
    """Qwen3-ASR adapter supporting isolated/in-process `qwen_asr` and OpenAI/vLLM HTTP endpoints."""

    def __init__(self, settings: AsrSettings, *, alignment_language: str = "") -> None:
        self._settings = settings
        self._alignment_only = bool(alignment_language)
        self._http_mode = bool(settings.qwen_base_url)
        self.capabilities = QWEN_HTTP_CAPABILITIES if self._http_mode else QWEN_LOCAL_CAPABILITIES
        self._model: Any = None
        self._client: SubprocessAsrClient | None = None
        self._runtime_version = "http" if self._http_mode else ""
        if not self._alignment_only and not self._http_mode:
            self._load_local()

    def _load_local(self) -> None:
        managed = load_managed_provider_runtime(self._settings.project_dir or None, "qwen_asr")
        if managed is not None:
            client = SubprocessAsrClient(managed.python_command)
            client.start()
            try:
                response = client.request(
                    {
                        "op": "load",
                        "provider": "qwen_asr",
                        "config": {
                            "model": self._settings.model,
                            "device": self._settings.device,
                            "aligner_model": self._settings.qwen_aligner_model,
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
            import torch
            from qwen_asr import Qwen3ASRModel
        except ImportError as exc:
            raise RuntimeError(
                "Qwen3-ASR local runtime is not installed. Run `subtitle-translation setup-asr qwen_asr` "
                "or set QWEN_ASR_BASE_URL to an external vLLM / OpenAI-compatible endpoint."
            ) from exc

        if self._settings.device.startswith("cuda") and torch.cuda.is_available():
            dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            device_map = self._settings.device if ":" in self._settings.device else "cuda:0"
        else:
            dtype = torch.float32
            device_map = "cpu"

        kwargs: dict[str, Any] = {
            "dtype": dtype,
            "device_map": device_map,
        }
        if self._settings.qwen_aligner_model:
            kwargs["forced_aligner"] = self._settings.qwen_aligner_model
            kwargs["forced_aligner_kwargs"] = {
                "dtype": dtype,
                "device_map": device_map,
            }
        self._model = Qwen3ASRModel.from_pretrained(self._settings.model, **kwargs)
        try:
            self._runtime_version = importlib.metadata.version("qwen-asr")
        except importlib.metadata.PackageNotFoundError:
            self._runtime_version = ""

    def _transcribe_local_window(self, window_wav: Path, qwen_language: str | None) -> Any:
        if self._client is not None:
            response = self._client.request(
                {
                    "op": "transcribe_window",
                    "audio_path": str(window_wav),
                    "qwen_language": qwen_language or "",
                }
            )
            return response["data"]
        if self._model is None:
            raise RuntimeError("Qwen3-ASR model is not loaded")
        results = self._model.transcribe(
            audio=str(window_wav),
            context="",
            language=qwen_language,
            return_time_stamps=bool(self._settings.qwen_aligner_model),
        )
        if not isinstance(results, list) or len(results) != 1:
            raise ValueError(
                f"expected 1 ASRTranscription from qwen_asr, got {type(results).__name__}"
            )
        return results[0]

    def transcribe(self, wav_path: str, source_language: str) -> dict[str, Any]:
        requested_lang = (source_language or self._settings.source_language or "").strip().lower()
        qwen_language = iso_to_qwen_language(requested_lang) if requested_lang else None
        windows = plan_audio_windows(
            wav_path,
            target_seconds=self._settings.window_target_seconds,
            max_seconds=self._settings.window_max_seconds,
        )
        results: list[SourceResult] = []
        endpoint_url = build_transcriptions_url(self._settings.qwen_base_url) if self._http_mode else ""

        if windows:
            with tempfile.TemporaryDirectory(prefix="qwen-asr-win-") as tmp_dir:
                tmp_root = Path(tmp_dir)
                for window in windows:
                    clip_path = crop_wav_window(
                        wav_path,
                        tmp_root / f"{window.input_id}.wav",
                        window.start_sample,
                        window.end_sample,
                    )
                    if self._http_mode:
                        payload = _post_audio_transcription(
                            endpoint_url,
                            wav_path=clip_path,
                            model=self._settings.model,
                            language=requested_lang,
                            api_key=self._settings.qwen_api_key,
                            timeout=self._settings.qwen_timeout,
                        )
                        results.append(
                            parse_qwen_http_window_payload(
                                payload,
                                window,
                                model=self._settings.model,
                                requested_language=requested_lang or "en",
                            )
                        )
                    else:
                        raw = self._transcribe_local_window(clip_path, qwen_language)
                        results.append(
                            parse_qwen_local_window_payload(
                                raw,
                                window,
                                model=self._settings.model,
                                requested_language=requested_lang or "en",
                                has_aligner=bool(self._settings.qwen_aligner_model),
                                runtime_version=self._runtime_version,
                            )
                        )

        detected_codes = [
            qwen_language_to_iso(item.native_language, fallback="")
            for item in results
            if item.status == "ok" and item.native_language.strip()
            and not any(sep in item.native_language for sep in (",", "/", ";", "+"))
        ]
        resolved_language = requested_lang or (detected_codes[0] if detected_codes else "en")
        return normalize_source_results_to_transcript(
            results,
            language=resolved_language,
            provider="qwen_asr",
            backend="qwen_asr_http" if self._http_mode else "qwen_asr_local",
            model=self._settings.model,
            runtime_version=self._runtime_version,
        )

    def align(self, wav_path: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
        """Pass-through alignment preserving optional Qwen ForcedAligner / HTTP word timestamps."""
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
            if self._settings.device.startswith("cuda"):
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except ImportError:
                    pass
