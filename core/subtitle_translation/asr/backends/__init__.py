"""Lazy ASR backend loaders and shared isolated subprocess client."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from ...mfa import isolated_python_environment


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
        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise RuntimeError("isolated ASR worker process is not running")
        self._process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._process.stdin.flush()
        line = self._process.stdout.readline()
        if not line:
            code = self._process.poll()
            raise RuntimeError(f"isolated ASR worker exited unexpectedly (exit code: {code})")
        response = json.loads(line)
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
                try:
                    proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            if proc.stdout is not None:
                proc.stdout.close()
