"""Small, dependency-free helpers for immutable stage artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from pathlib import Path


def json_sha256(value) -> str:
    """Fingerprint canonical artifact content, not authentication credentials."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def text_sha256(text: str) -> str:
    """Identify adopted text versions; this is not a password verifier."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_write_text(path: str | Path, text: str) -> None:
    destination = Path(path).absolute()
    try:
        mode = stat.S_IMODE(destination.stat().st_mode)
    except OSError:
        mode = None
    temporary_path = destination.with_name(
        f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp"
    )
    try:
        descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if mode is not None:
            os.chmod(temporary_path, mode)
        os.replace(temporary_path, destination)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def atomic_write_json(path: str | Path, value) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_json_object(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, dict):
        raise ValueError("artifact must be a JSON object")
    return value
