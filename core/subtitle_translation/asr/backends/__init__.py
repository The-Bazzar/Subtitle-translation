"""Shared isolated subprocess client and base helpers for ASR backends."""

from __future__ import annotations

import contextlib
import gc
import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...mfa import isolated_python_environment
from ..audio import crop_wav_window, plan_audio_windows
from ..schema import AsrSettings, AudioWindow, SourceResult


class SubprocessAsrClient:
    """Persistent JSON-lines client for running an ASR backend in an isolated venv."""

    def __init__(self, python_command: tuple[str, ...]) -> None:
        self._python_command = python_command
        self._process: subprocess.Popen[str] | None = None

    def start(self) -> None:
        if self._process is not None:
            return
        script = Path(__file__).resolve().parent.parent / "subprocess_worker.py"
        env = isolated_python_environment(dict(os.environ))
        env["PYTHONIOENCODING"] = "utf-8"
        self._process = subprocess.Popen(
            [*self._python_command, "-I", "-X", "utf8", "-u", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("isolated ASR worker process is not running")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
        except OSError as exc:
            code = proc.poll()
            raise RuntimeError(
                f"isolated ASR worker communication failed (exit code: {code}): {exc}"
            ) from exc
        if not line:
            code = proc.poll()
            raise RuntimeError(f"isolated ASR worker exited unexpectedly (exit code: {code})")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            code = proc.poll()
            raise RuntimeError(
                f"isolated ASR worker returned invalid JSON (exit code: {code}): {line.strip()[:200]}"
            ) from exc
        if not isinstance(response, dict):
            raise RuntimeError("isolated ASR worker returned a non-object response")
        if not response.get("ok"):
            error_type = response.get("error_type") or "RuntimeError"
            error = response.get("error") or "unknown error"
            raise RuntimeError(f"{error_type}: {error}")
        return response

    def close(self) -> None:
        proc = self._process
        self._process = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                    proc.stdin.flush()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                            proc.wait(timeout=5)
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()


class ManagedAsrBackend:
    """Shared lifecycle, windowing, pass-through align, and cleanup for ASR backends."""

    def __init__(
        self,
        settings: AsrSettings,
        *,
        alignment_language: str = "",
        runtime_version: str = "",
    ) -> None:
        self._settings = settings
        self._alignment_only = bool(alignment_language)
        self._model: Any = None
        self._client: SubprocessAsrClient | None = None
        self._runtime_version = runtime_version

    def _start_managed_worker(
        self,
        python_command: tuple[str, ...],
        *,
        provider: str,
        config: dict[str, Any],
        fallback_version: str = "",
    ) -> None:
        client = SubprocessAsrClient(python_command)
        client.start()
        try:
            response = client.request({"op": "load", "provider": provider, "config": config})
        except BaseException:
            client.close()
            raise
        self._client = client
        self._runtime_version = str(response.get("runtime_version") or fallback_version)

    def _run_windowed(
        self,
        wav_path: str,
        *,
        temp_prefix: str,
        transcribe_window: Callable[[Path, AudioWindow], SourceResult],
    ) -> list[SourceResult]:
        windows = plan_audio_windows(
            wav_path,
            target_seconds=self._settings.window_target_seconds,
            max_seconds=self._settings.window_max_seconds,
        )
        if not windows:
            return []
        results: list[SourceResult] = []
        with tempfile.TemporaryDirectory(prefix=temp_prefix) as tmp_dir:
            tmp_root = Path(tmp_dir)
            for window in windows:
                clip_path = crop_wav_window(
                    wav_path,
                    tmp_root / f"{window.input_id}.wav",
                    window.start_sample,
                    window.end_sample,
                )
                results.append(transcribe_window(clip_path, window))
        return results

    def align(self, wav_path: str, segments: list[dict[str, Any]]) -> dict[str, Any]:
        """Pass-through alignment preserving native/aligner word timestamps."""
        del wav_path
        normalized: list[dict[str, Any]] = []
        for seg in segments:
            item = dict(seg)
            if not isinstance(item.get("words"), list):
                item["words"] = []
            normalized.append(item)
        return {"segments": normalized}

    def _unload_common(self, *, release_cuda: bool = False) -> None:
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.request({"op": "unload"})
            self._client.close()
            self._client = None
        if self._model is not None:
            self._model = None
            gc.collect()
            if release_cuda and self._settings.device.startswith("cuda"):
                with contextlib.suppress(ImportError):
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()

    def unload(self) -> None:
        self._unload_common(release_cuda=False)
