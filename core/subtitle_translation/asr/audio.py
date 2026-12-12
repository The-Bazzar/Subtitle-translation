"""Stdlib-only 16kHz PCM audio inspection, pause-aware window planning, and cropping."""

from __future__ import annotations

import array
import math
import sys
import uuid
import wave
from pathlib import Path

from .schema import AudioWindow, DEFAULT_WINDOW_MAX_SECONDS, DEFAULT_WINDOW_TARGET_SECONDS, HARD_WINDOW_MAX_SECONDS


CANONICAL_SAMPLE_RATE = 16000
FRAME_MS = 20


def read_wav_metadata(wav_path: str | Path) -> tuple[int, int, int, int]:
    """Return (sample_rate, channels, sample_width, num_frames) for a PCM WAV file."""
    path = Path(wav_path)
    if not path.is_file():
        raise ValueError(f"WAV file not found: {path}")
    with wave.open(str(path), "rb") as handle:
        sample_rate = handle.getframerate()
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        num_frames = handle.getnframes()
    if sample_rate <= 0 or channels <= 0 or sample_width <= 0:
        raise ValueError(f"invalid WAV parameters: {path}")
    return sample_rate, channels, sample_width, num_frames


def _frame_rms_profile(wav_path: Path, frame_samples: int) -> list[float]:
    profile: list[float] = []
    with wave.open(str(wav_path), "rb") as handle:
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        if sample_width != 2:
            raise ValueError(f"expected 16-bit PCM WAV, got {sample_width * 8}-bit: {wav_path}")
        chunk_frames = frame_samples * 50  # 1 second chunks
        leftover = array.array("h")
        while True:
            raw = handle.readframes(chunk_frames)
            if not raw:
                break
            samples = array.array("h")
            samples.frombytes(raw)
            if sys.byteorder != "little":
                samples.byteswap()
            if channels > 1:
                mono = array.array("h", samples[::channels])
            else:
                mono = samples
            if leftover:
                leftover.extend(mono)
                mono = leftover
                leftover = array.array("h")
            offset = 0
            limit = len(mono)
            while offset + frame_samples <= limit:
                segment = mono[offset : offset + frame_samples]
                mean_sq = sum(sample * sample for sample in segment) / frame_samples
                profile.append(math.sqrt(mean_sq))
                offset += frame_samples
            if offset < limit:
                leftover = mono[offset:]
        if leftover:
            mean_sq = sum(sample * sample for sample in leftover) / len(leftover)
            profile.append(math.sqrt(mean_sq))
    return profile


def _best_pause_split_sample(
    rms_values: list[float],
    *,
    search_start: int,
    search_end: int,
    target_sample: int,
    frame_samples: int,
) -> int:
    """Choose the lowest-energy 5-frame pause inside [search_start, search_end]."""
    if not rms_values:
        return min(search_end, target_sample)
    last_frame = len(rms_values) - 1
    f_start = min(last_frame, search_start // frame_samples)
    f_end = min(last_frame, max(f_start, search_end // frame_samples))
    target_frame = min(f_end, max(f_start, target_sample // frame_samples))
    best_score = float("inf")
    best_frame = target_frame
    span = max(1, f_end - f_start)
    for idx in range(f_start, f_end + 1):
        lo = max(0, idx - 2)
        hi = min(len(rms_values), idx + 3)
        local_rms = sum(rms_values[lo:hi]) / (hi - lo)
        score = local_rms * (1.0 + 0.15 * abs(idx - target_frame) / span)
        if score < best_score:
            best_score = score
            best_frame = idx
    return min(search_end, max(search_start, (best_frame + 1) * frame_samples))


def plan_audio_windows(
    wav_path: str | Path,
    *,
    target_seconds: float = DEFAULT_WINDOW_TARGET_SECONDS,
    max_seconds: float = DEFAULT_WINDOW_MAX_SECONDS,
    min_seconds: float = 5.0,
) -> list[AudioWindow]:
    """Partition audio into bounded, pause-aligned windows strictly within max_seconds.

    Guarantees:
    - Exact integer sample boundaries (`0 <= start_sample < end_sample <= num_frames`).
    - Every window duration <= min(max_seconds, HARD_WINDOW_MAX_SECONDS) so downstream
      windowed MFA (60s cap) always receives eligible coarse ranges.
    - Full coverage of audio without dropping quiet speech.
    """
    path = Path(wav_path)
    sample_rate, _channels, sample_width, num_frames = read_wav_metadata(path)
    if num_frames <= 0:
        return []
    effective_max = min(float(max_seconds), HARD_WINDOW_MAX_SECONDS)
    effective_target = min(float(target_seconds), effective_max)
    effective_min = min(float(min_seconds), effective_target * 0.5)
    if num_frames / sample_rate <= effective_max:
        return [AudioWindow("win_0001", 0, num_frames, sample_rate)]

    frame_samples = max(1, int(round(sample_rate * FRAME_MS / 1000.0)))
    rms_values = _frame_rms_profile(path, frame_samples) if sample_width == 2 else []

    windows: list[AudioWindow] = []
    start_sample = 0
    max_samples = int(round(effective_max * sample_rate))
    target_samples = int(round(effective_target * sample_rate))
    min_samples = max(frame_samples, int(round(effective_min * sample_rate)))
    trailing_guard = int(2.0 * sample_rate)

    while start_sample < num_frames:
        if num_frames - start_sample <= max_samples:
            windows.append(AudioWindow(f"win_{len(windows) + 1:04d}", start_sample, num_frames, sample_rate))
            break

        search_start = start_sample + max(min_samples, int(target_samples * 0.6))
        search_end = min(num_frames, start_sample + max_samples)
        if num_frames - search_end < trailing_guard and search_end - search_start > trailing_guard * 2:
            search_end = max(search_start + frame_samples, num_frames - trailing_guard)

        split_sample = _best_pause_split_sample(
            rms_values,
            search_start=search_start,
            search_end=search_end,
            target_sample=start_sample + target_samples,
            frame_samples=frame_samples,
        )
        if split_sample <= start_sample:
            split_sample = min(num_frames, start_sample + max_samples)
        windows.append(AudioWindow(f"win_{len(windows) + 1:04d}", start_sample, split_sample, sample_rate))
        start_sample = split_sample

    return windows


def crop_wav_window(wav_path: str | Path, destination: str | Path, start_sample: int, end_sample: int) -> Path:
    """Atomically extract [start_sample, end_sample) from a WAV file."""
    source_path = Path(wav_path)
    dest_path = Path(destination)
    if start_sample < 0 or end_sample <= start_sample:
        raise ValueError(f"invalid sample range: [{start_sample}, {end_sample})")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest_path.with_name(f".{dest_path.stem}.{uuid.uuid4().hex}.wav")
    try:
        with wave.open(str(source_path), "rb") as src, wave.open(str(temporary), "wb") as dst:
            params = src.getparams()
            if end_sample > params.nframes:
                raise ValueError(
                    f"sample range [{start_sample}, {end_sample}) exceeds WAV length {params.nframes}"
                )
            dst.setnchannels(params.nchannels)
            dst.setsampwidth(params.sampwidth)
            dst.setframerate(params.framerate)
            src.setpos(start_sample)
            remaining = end_sample - start_sample
            chunk_frames = max(1, params.framerate * 30)
            frame_size = params.nchannels * params.sampwidth
            while remaining > 0:
                count = min(remaining, chunk_frames)
                data = src.readframes(count)
                if len(data) != count * frame_size:
                    raise ValueError(f"truncated WAV while cropping {source_path}")
                dst.writeframes(data)
                remaining -= count
        temporary.replace(dest_path)
    finally:
        temporary.unlink(missing_ok=True)
    return dest_path
