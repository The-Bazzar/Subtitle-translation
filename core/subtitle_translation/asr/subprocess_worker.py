"""Standalone JSON-lines stdio worker for isolated ASR provider environments.

This script is intentionally self-contained (stdlib + target ASR package only) so it
can execute inside an isolated managed venv with PYTHONNOUSERSITE=1 and scrubbed
PYTHONPATH without importing the main CLI's `transformers` or `whisperx` packages.
"""

from __future__ import annotations

import gc
import importlib.metadata
import json
import os
import sys
import traceback
from typing import Any


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _default_parakeet_model_dir(model_name: str, quantization: str | None) -> str:
    import platform
    import re
    from pathlib import Path

    if platform.system() == "Windows":
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "subtitle-translation"
    else:
        root = Path.home() / ".local" / "share" / "subtitle-translation"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{model_name}__{quantization or 'default'}").strip("._") or "parakeet"
    return str(root / "models" / "parakeet" / safe)


def _load_parakeet(config: dict[str, Any]) -> dict[str, Any]:
    import inspect
    import shutil
    from pathlib import Path

    import onnx_asr

    model_name = str(config["model"])
    quantization = str(config.get("quantization") or "").strip() or None
    device = str(config.get("device") or "cpu").strip().lower()
    providers: list[str] | None = None
    try:
        import onnxruntime as ort

        if device.startswith("cuda") and hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()
            except Exception:
                pass
        available = list(ort.get_available_providers())
        if device.startswith("cuda") and "CUDAExecutionProvider" in available:
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        elif device == "cpu":
            providers = ["CPUExecutionProvider"]
    except ImportError:
        providers = ["CPUExecutionProvider"] if device == "cpu" else None

    kwargs: dict[str, Any] = {}
    if quantization:
        kwargs["quantization"] = quantization
    if providers:
        kwargs["providers"] = providers

    accepts_path = "path" in inspect.signature(onnx_asr.load_model).parameters
    is_local_path = model_name.startswith("./") or Path(model_name).is_dir()
    if accepts_path and is_local_path and not model_name.startswith("./"):
        model = onnx_asr.load_model(None, path=model_name, **kwargs).with_timestamps()
    elif accepts_path and not is_local_path:
        # Materialize HF files into a real local directory so ONNX Runtime >=1.24 does not
        # reject Hugging Face Hub symlinked external .onnx.data weight files.
        local_dir = Path(_default_parakeet_model_dir(model_name, quantization))
        local_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            model = onnx_asr.load_model(model_name, path=local_dir, **kwargs).with_timestamps()
        except FileNotFoundError:
            if local_dir.exists():
                shutil.rmtree(local_dir, ignore_errors=True)
                model = onnx_asr.load_model(model_name, path=local_dir, **kwargs).with_timestamps()
            else:
                raise
    else:
        model = onnx_asr.load_model(model_name, **kwargs).with_timestamps()
    version = ""
    try:
        version = importlib.metadata.version("onnx-asr")
    except importlib.metadata.PackageNotFoundError:
        pass
    return {"provider": "parakeet", "model": model, "device": device, "runtime_version": version}


def _transcribe_parakeet(state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    raw = state["model"].recognize(request["audio_path"])
    if isinstance(raw, str):
        return {
            "text": raw,
            "tokens": [],
            "timestamps": [],
            "end_timestamps": [],
            "native_language": "",
            "runtime_version": state["runtime_version"],
        }
    if hasattr(raw, "text"):
        text = getattr(raw, "text")
        if not isinstance(text, str):
            raise TypeError(f"onnx-asr returned non-string text: {type(text).__name__}")
        tokens = list(getattr(raw, "tokens", None) or [])
        timestamps = [float(t) for t in (getattr(raw, "timestamps", None) or [])]
        raw_ends = getattr(raw, "end_timestamps", None)
        end_timestamps = [float(t) for t in raw_ends] if raw_ends is not None else []
        return {
            "text": text,
            "tokens": tokens,
            "timestamps": timestamps,
            "end_timestamps": end_timestamps,
            "native_language": "",
            "runtime_version": state["runtime_version"],
        }
    if isinstance(raw, dict) and isinstance(raw.get("text"), str):
        raw_ends = raw.get("end_timestamps")
        return {
            "text": raw["text"],
            "tokens": list(raw.get("tokens") or []),
            "timestamps": [float(t) for t in (raw.get("timestamps") or [])],
            "end_timestamps": [float(t) for t in raw_ends] if raw_ends is not None else [],
            "native_language": "",
            "runtime_version": state["runtime_version"],
        }
    raise TypeError(f"unsupported onnx-asr recognize() return type: {type(raw).__name__}")


def _load_qwen(config: dict[str, Any]) -> dict[str, Any]:
    import torch
    from qwen_asr import Qwen3ASRModel

    model_name = str(config["model"])
    device = str(config.get("device") or "cpu").strip().lower()
    aligner_model = str(config.get("aligner_model") or "").strip()

    if device.startswith("cuda") and torch.cuda.is_available():
        dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        device_map = device if ":" in device else "cuda:0"
    else:
        dtype = torch.float32
        device_map = "cpu"

    kwargs: dict[str, Any] = {
        "dtype": dtype,
        "device_map": device_map,
    }
    if aligner_model:
        kwargs["forced_aligner"] = aligner_model
        kwargs["forced_aligner_kwargs"] = {
            "dtype": dtype,
            "device_map": device_map,
        }
    model = Qwen3ASRModel.from_pretrained(model_name, **kwargs)
    version = ""
    try:
        version = importlib.metadata.version("qwen-asr")
    except importlib.metadata.PackageNotFoundError:
        pass
    return {
        "provider": "qwen_asr",
        "model": model,
        "device": device_map,
        "has_aligner": bool(aligner_model),
        "runtime_version": version,
    }


def _extract_qwen_timestamps(raw_stamps: Any) -> list[dict[str, Any]]:
    if raw_stamps is None:
        return []
    items = getattr(raw_stamps, "items", raw_stamps)
    if callable(items):
        items = raw_stamps
    words: list[dict[str, Any]] = []
    for entry in items:
        if isinstance(entry, dict):
            word = entry.get("text", entry.get("word"))
            start = entry.get("start_time", entry.get("start"))
            end = entry.get("end_time", entry.get("end"))
        else:
            word = getattr(entry, "text", None)
            start = getattr(entry, "start_time", None)
            end = getattr(entry, "end_time", None)
        if not isinstance(word, str) or start is None or end is None:
            raise TypeError(f"invalid Qwen ForcedAligner timestamp item: {type(entry).__name__}")
        words.append({"word": word, "start": float(start), "end": float(end)})
    return words


def _transcribe_qwen(state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    qwen_language = request.get("qwen_language") or None
    return_time_stamps = bool(state.get("has_aligner", False))
    results = state["model"].transcribe(
        audio=request["audio_path"],
        context="",
        language=qwen_language,
        return_time_stamps=return_time_stamps,
    )
    if not isinstance(results, list) or len(results) != 1:
        raise ValueError(
            f"expected 1 ASRTranscription from qwen_asr, got {type(results).__name__} "
            f"(len={len(results) if isinstance(results, list) else 'n/a'})"
        )
    item = results[0]
    if not hasattr(item, "text") or not isinstance(item.text, str):
        raise TypeError(f"invalid ASRTranscription object: {type(item).__name__}")
    native_language = getattr(item, "language", "") or ""
    if not isinstance(native_language, str):
        raise TypeError(f"invalid ASRTranscription.language: {type(native_language).__name__}")
    words = _extract_qwen_timestamps(getattr(item, "time_stamps", None)) if return_time_stamps else []
    return {
        "text": item.text,
        "native_language": native_language,
        "words": words,
        "runtime_version": state["runtime_version"],
    }


def _unload(state: dict[str, Any] | None) -> None:
    if not state:
        return
    device = str(state.get("device") or "")
    state["model"] = None
    gc.collect()
    if device.startswith("cuda"):
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass


def main() -> int:
    state: dict[str, Any] | None = None
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # Redirect stray print/progress output from ML libraries to stderr so stdout stays JSON-lines only.
    real_stdout = sys.stdout
    sys.stdout = sys.stderr

    def emit(payload: dict[str, Any]) -> None:
        real_stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        real_stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("worker request must be a JSON object")
            op = request.get("op")
            if op == "load":
                if state is not None:
                    raise RuntimeError("ASR model is already loaded in worker")
                provider = request.get("provider")
                config = request.get("config") or {}
                hf_token = str(config.get("hf_token") or "").strip()
                if hf_token:
                    os.environ["HF_TOKEN"] = hf_token
                    os.environ["HUGGING_FACE_HUB_TOKEN"] = hf_token
                if provider == "parakeet":
                    state = _load_parakeet(config)
                elif provider == "qwen_asr":
                    state = _load_qwen(config)
                else:
                    raise ValueError(f"unsupported worker provider: {provider!r}")
                emit({"ok": True, "runtime_version": state["runtime_version"]})
            elif op == "transcribe_window":
                if state is None:
                    raise RuntimeError("ASR model is not loaded")
                if state["provider"] == "parakeet":
                    data = _transcribe_parakeet(state, request)
                else:
                    data = _transcribe_qwen(state, request)
                emit({"ok": True, "data": data})
            elif op == "unload":
                _unload(state)
                state = None
                emit({"ok": True})
            elif op == "shutdown":
                _unload(state)
                state = None
                emit({"ok": True})
                return 0
            else:
                raise ValueError(f"unknown worker op: {op!r}")
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            emit({"ok": False, "error_type": type(exc).__name__, "error": str(exc)})
    _unload(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
