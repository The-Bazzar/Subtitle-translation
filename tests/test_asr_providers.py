"""Unit tests for Parakeet (onnx-asr) and Qwen3-ASR (local / ForcedAligner / HTTP) integration."""

from __future__ import annotations

import array
import io
import json
import math
import sys
import tempfile
import types
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest import mock

import batch_runtime
import translate_srt as t
import whisper_worker
from subtitle_translation import cli, pipeline, stages
from subtitle_translation.asr import (
    AsrSettings,
    AudioWindow,
    aggregate_subword_tokens_to_words,
    crop_wav_window,
    iso_to_qwen_language,
    load_managed_provider_runtime,
    normalize_asr_provider,
    normalize_parakeet_model,
    normalize_source_results_to_transcript,
    plan_audio_windows,
    preflight_asr,
    qwen_language_to_iso,
    sanitize_endpoint_for_identity,
)
from subtitle_translation.asr import runtime as asr_runtime
from subtitle_translation.asr import subprocess_worker
from subtitle_translation.asr.backends import parakeet as parakeet_mod
from subtitle_translation.asr.backends import qwen_asr as qwen_mod
from subtitle_translation.config import ProjectConfig
from subtitle_translation.process import CommandResult


def _write_pcm16_wav(
    path: Path,
    *,
    duration_seconds: float,
    sample_rate: int = 16000,
    silence_ranges: tuple[tuple[float, float], ...] = (),
) -> Path:
    num_frames = int(round(duration_seconds * sample_rate))
    samples = array.array("h", [0] * num_frames)
    for idx in range(num_frames):
        sec = idx / sample_rate
        if any(lo <= sec < hi for lo, hi in silence_ranges):
            samples[idx] = 0
        else:
            samples[idx] = int(12000 * math.sin(2 * math.pi * 440 * sec))
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(samples.tobytes())
    return path


class AsrSettingsAndTypesTests(unittest.TestCase):
    def test_provider_normalization_and_validation(self):
        self.assertEqual(normalize_asr_provider(""), "whisperx")
        self.assertEqual(normalize_asr_provider("whisperx"), "whisperx")
        self.assertEqual(normalize_asr_provider("parakeet"), "parakeet")
        self.assertEqual(normalize_asr_provider("onnx-asr"), "parakeet")
        self.assertEqual(normalize_asr_provider("qwen_asr"), "qwen_asr")
        self.assertEqual(normalize_asr_provider("qwen-asr"), "qwen_asr")
        with self.assertRaises(ValueError):
            normalize_asr_provider("unknown-engine")

    def test_model_resolution_and_parakeet_aliases(self):
        self.assertEqual(
            normalize_parakeet_model("nvidia/parakeet-tdt-0.6b-v3"),
            "nemo-parakeet-tdt-0.6b-v3",
        )
        parakeet = AsrSettings.from_environment(
            {"ASR_PROVIDER": "parakeet", "PARAKEET_MODEL": "nvidia/parakeet-tdt-0.6b-v3", "ASR_DEVICE": "cpu"}
        )
        self.assertEqual(parakeet.model, "nemo-parakeet-tdt-0.6b-v3")
        self.assertEqual(parakeet.backend_name, "onnx_asr")

        override = AsrSettings.from_environment(
            {
                "ASR_PROVIDER": "qwen_asr",
                "ASR_MODEL": "Qwen/Qwen3-ASR-0.6B",
                "QWEN_ASR_MODEL": "Qwen/Qwen3-ASR-1.7B",
                "ASR_DEVICE": "cpu",
            }
        )
        self.assertEqual(override.model, "Qwen/Qwen3-ASR-0.6B")
        self.assertEqual(override.backend_name, "qwen_asr_local")

    def test_qwen_language_mapping_does_not_coerce_mixed_languages(self):
        self.assertEqual(iso_to_qwen_language("en"), "English")
        self.assertEqual(iso_to_qwen_language("zh-Hans"), "Chinese")
        self.assertEqual(iso_to_qwen_language("ja"), "Japanese")
        self.assertEqual(qwen_language_to_iso("English"), "en")
        self.assertEqual(qwen_language_to_iso("Chinese"), "zh")
        # Mixed languages must fall back instead of silently being misparsed as a single tag.
        self.assertEqual(qwen_language_to_iso("English, Chinese", fallback="fr"), "fr")
        self.assertEqual(qwen_language_to_iso("", fallback="ja"), "ja")

    def test_cache_options_never_leak_secrets(self):
        settings = AsrSettings.from_environment(
            {
                "ASR_PROVIDER": "qwen_asr",
                "QWEN_ASR_BASE_URL": "https://user:topsecret@asr.example.com:8443/v1?token=abc",
                "QWEN_ASR_API_KEY": "sk-super-secret-key",
                "HF_TOKEN": "hf_secret_token",
                "ASR_DEVICE": "cpu",
            }
        )
        options_json = json.dumps(settings.cache_options(), sort_keys=True)
        self.assertNotIn("sk-super-secret-key", options_json)
        self.assertNotIn("hf_secret_token", options_json)
        self.assertNotIn("topsecret", options_json)
        self.assertNotIn("token=abc", options_json)
        self.assertEqual(
            sanitize_endpoint_for_identity(settings.qwen_base_url),
            "https://asr.example.com:8443/v1",
        )
        self.assertNotIn("sk-super-secret-key", repr(settings))
        self.assertNotIn("hf_secret_token", repr(settings))

    def test_window_bounds_validation(self):
        with self.assertRaises(ValueError):
            AsrSettings.from_environment({"ASR_WINDOW_MAX_SECONDS": "65"})
        with self.assertRaises(ValueError):
            AsrSettings.from_environment({"ASR_WINDOW_TARGET_SECONDS": "40", "ASR_WINDOW_MAX_SECONDS": "30"})
        with self.assertRaises(ValueError):
            AsrSettings.from_environment({"QWEN_ASR_TIMEOUT": "0"})


class AudioWindowingTests(unittest.TestCase):
    def test_short_and_empty_audio_windowing(self):
        with tempfile.TemporaryDirectory() as directory:
            empty_wav = _write_pcm16_wav(Path(directory) / "empty.wav", duration_seconds=0.0)
            self.assertEqual(plan_audio_windows(empty_wav), [])

            short_wav = _write_pcm16_wav(Path(directory) / "short.wav", duration_seconds=12.5)
            windows = plan_audio_windows(short_wav, target_seconds=25.0, max_seconds=45.0)
            self.assertEqual(len(windows), 1)
            self.assertEqual(windows[0].start_sample, 0)
            self.assertEqual(windows[0].end_sample, int(12.5 * 16000))

    def test_long_audio_splits_at_pauses_within_mfa_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(
                Path(directory) / "long.wav",
                duration_seconds=95.0,
                silence_ranges=((26.0, 27.0), (53.0, 54.0), (79.0, 80.0)),
            )
            windows = plan_audio_windows(wav_path, target_seconds=25.0, max_seconds=45.0)
            self.assertGreaterEqual(len(windows), 3)
            self.assertEqual(windows[0].start_sample, 0)
            self.assertEqual(windows[-1].end_sample, 95 * 16000)
            for left, right in zip(windows, windows[1:]):
                self.assertEqual(left.end_sample, right.start_sample)
            for window in windows:
                self.assertGreater(window.duration, 0.0)
                self.assertLessEqual(window.duration, 45.0)
            # First split should land inside the 26..27s silence pause.
            self.assertTrue(25.8 <= windows[0].end <= 27.2, f"unexpected first split: {windows[0].end}")

            cropped = crop_wav_window(wav_path, Path(directory) / "clip.wav", windows[1].start_sample, windows[1].end_sample)
            with wave.open(str(cropped), "rb") as handle:
                self.assertEqual(handle.getnframes(), windows[1].end_sample - windows[1].start_sample)


class ParakeetOnnxAsrTests(unittest.TestCase):
    def test_subword_token_aggregation_sentencepiece_and_leading_space(self):
        words_sp = aggregate_subword_tokens_to_words(
            ["\u2581Hello,", "\u2581sub", "title", "\u2581world!"],
            [0.2, 0.7, 0.9, 1.2],
            window_start=10.0,
            window_end=12.0,
        )
        self.assertEqual([w.word for w in words_sp], ["Hello,", "subtitle", "world!"])
        self.assertAlmostEqual(words_sp[0].start, 10.2, places=3)
        self.assertAlmostEqual(words_sp[1].start, 10.7, places=3)
        self.assertAlmostEqual(words_sp[1].end, 11.2, places=3)
        self.assertAlmostEqual(words_sp[2].start, 11.2, places=3)

        words_space = aggregate_subword_tokens_to_words(
            [" Hello", " world", "."],
            [0.1, 0.5, 0.9],
            window_start=0.0,
            window_end=1.5,
        )
        self.assertEqual([w.word for w in words_space], ["Hello", "world."])

        # True TDT end_timestamps preserve real inter-word silence pauses.
        words_tdt = aggregate_subword_tokens_to_words(
            ["\u2581Hello.", "\u2581World."],
            [0.2, 2.0],
            end_timestamps=[0.6, 2.5],
            window_start=10.0,
            window_end=15.0,
        )
        self.assertAlmostEqual(words_tdt[0].start, 10.2, places=3)
        self.assertAlmostEqual(words_tdt[0].end, 10.6, places=3)
        self.assertAlmostEqual(words_tdt[1].start, 12.0, places=3)
        self.assertAlmostEqual(words_tdt[1].end, 12.5, places=3)

    def test_sentence_and_long_pause_segment_splitting(self):
        from subtitle_translation.asr.normalize import split_window_into_sentence_segments

        # Multi-sentence English window splits into individual WhisperX-style segments.
        text = "First sentence here. Second sentence too! And a third?"
        words = [
            {"word": "First", "start": 0.1, "end": 0.4},
            {"word": "sentence", "start": 0.5, "end": 0.9},
            {"word": "here.", "start": 1.0, "end": 1.3},
            {"word": "Second", "start": 2.0, "end": 2.3},
            {"word": "sentence", "start": 2.4, "end": 2.8},
            {"word": "too!", "start": 2.9, "end": 3.2},
            {"word": "And", "start": 4.0, "end": 4.2},
            {"word": "a", "start": 4.3, "end": 4.4},
            {"word": "third?", "start": 4.5, "end": 4.9},
        ]
        segs = split_window_into_sentence_segments(text, words, "en")
        self.assertEqual([s["text"] for s in segs], [
            "First sentence here.",
            "Second sentence too!",
            "And a third?",
        ])
        self.assertAlmostEqual(segs[0]["start"], 0.1, places=3)
        self.assertAlmostEqual(segs[0]["end"], 1.3, places=3)
        self.assertAlmostEqual(segs[1]["start"], 2.0, places=3)
        self.assertAlmostEqual(segs[2]["end"], 4.9, places=3)
        for idx, s in enumerate(segs, 1):
            t.source_word_boundaries(t.TranscriptSegment.from_json(idx, s))

        # Unpunctuated >15s run splits cleanly at a real >=0.6s inter-word silence pause.
        left_tokens = [f"left{i}" for i in range(6)]
        right_tokens = [f"right{i}" for i in range(6)]
        pause_words = [
            {"word": tok, "start": i * 1.5, "end": i * 1.5 + 1.2}
            for i, tok in enumerate(left_tokens)
        ] + [
            {"word": tok, "start": 11.0 + i * 1.5, "end": 11.0 + i * 1.5 + 1.2}
            for i, tok in enumerate(right_tokens)
        ]
        pause_text = " ".join(left_tokens + right_tokens)
        pause_segs = split_window_into_sentence_segments(pause_text, pause_words, "en")
        self.assertEqual(len(pause_segs), 2)
        self.assertEqual(pause_segs[0]["text"], " ".join(left_tokens))
        self.assertEqual(pause_segs[1]["text"], " ".join(right_tokens))

        # Unsupported pySBD language code (e.g. Korean) falls back safely.
        ko_segs = split_window_into_sentence_segments(text, words, "ko")
        self.assertEqual(len(ko_segs), 3)

        # Punctuation-stripped aligner words (like Qwen3-ForcedAligner) still split cleanly at sentences.
        qwen_text = "Epix Imaging Systems, released in 1996 for $2,000. Some details were lost!"
        qwen_words = [
            {"word": "Epix", "start": 0.0, "end": 0.4},
            {"word": "Imaging", "start": 0.4, "end": 0.8},
            {"word": "Systems", "start": 0.8, "end": 1.3},
            {"word": "released", "start": 1.4, "end": 1.8},
            {"word": "in", "start": 1.8, "end": 1.9},
            {"word": "1996", "start": 1.9, "end": 2.4},
            {"word": "for", "start": 2.4, "end": 2.6},
            {"word": "2000", "start": 2.6, "end": 3.1},
            {"word": "Some", "start": 3.5, "end": 3.8},
            {"word": "details", "start": 3.8, "end": 4.2},
            {"word": "were", "start": 4.2, "end": 4.4},
            {"word": "lost", "start": 4.4, "end": 4.8},
        ]
        qwen_segs = split_window_into_sentence_segments(qwen_text, qwen_words, "en")
        self.assertEqual([s["text"] for s in qwen_segs], [
            "Epix Imaging Systems, released in 1996 for $2,000.",
            "Some details were lost!",
        ])
        self.assertAlmostEqual(qwen_segs[0]["end"], 3.1, places=3)
        self.assertAlmostEqual(qwen_segs[1]["start"], 3.5, places=3)
        for idx, s in enumerate(qwen_segs, 1):
            t.source_word_boundaries(t.TranscriptSegment.from_json(idx, s))

    def test_parakeet_rejects_malformed_outputs(self):
        window = AudioWindow("win_0001", 0, 16000 * 5, 16000)
        with self.assertRaises(TypeError):
            parakeet_mod.parse_onnx_asr_window_payload(12345, window, model="m", requested_language="en")
        with self.assertRaises(ValueError):
            parakeet_mod.parse_onnx_asr_window_payload(
                {"text": "Hello", "tokens": ["\u2581Hello", "\u2581world"], "timestamps": [0.1]},
                window,
                model="m",
                requested_language="en",
            )
        with self.assertRaises(ValueError):
            parakeet_mod.parse_onnx_asr_window_payload(
                {"text": "Hello", "tokens": ["\u2581Hello"], "timestamps": [float("nan")]},
                window,
                model="m",
                requested_language="en",
            )

    def test_parakeet_backend_end_to_end_with_mocked_onnx_asr(self):
        class FakeResult:
            def __init__(self, text: str, tokens: list[str], timestamps: list[float]) -> None:
                self.text = text
                self.tokens = tokens
                self.timestamps = timestamps

        class FakeModel:
            def __init__(self) -> None:
                self.calls = 0

            def with_timestamps(self):
                return self

            def recognize(self, audio_path: str):
                self.calls += 1
                if self.calls == 1:
                    return FakeResult("Hello world.", ["\u2581Hello", "\u2581world."], [0.2, 0.8])
                return FakeResult("Second window.", ["\u2581Second", "\u2581window."], [0.1, 0.7])

        fake_model = FakeModel()
        fake_onnx_asr = types.ModuleType("onnx_asr")
        loaded_args: list[tuple[tuple, dict]] = []

        def fake_load_model(*args, **kwargs):
            loaded_args.append((args, kwargs))
            return fake_model

        fake_onnx_asr.load_model = fake_load_model

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(
                Path(directory) / "talk.wav",
                duration_seconds=55.0,
                silence_ranges=((26.0, 27.0),),
            )
            settings = AsrSettings.from_environment(
                {
                    "ASR_PROVIDER": "parakeet",
                    "ASR_DEVICE": "cpu",
                    "PARAKEET_QUANTIZATION": "int8",
                    "ASR_WINDOW_TARGET_SECONDS": "25",
                    "ASR_WINDOW_MAX_SECONDS": "45",
                }
            )
            with mock.patch.dict(sys.modules, {"onnx_asr": fake_onnx_asr}), \
                 mock.patch.object(parakeet_mod, "load_managed_provider_runtime", return_value=None):
                backend = parakeet_mod.ParakeetBackend(settings)
                transcript = backend.transcribe(str(wav_path), "en")
                aligned = backend.align(str(wav_path), transcript["segments"])
                backend.unload()

        self.assertEqual(loaded_args[0][0], ("nemo-parakeet-tdt-0.6b-v3",))
        self.assertEqual(loaded_args[0][1]["quantization"], "int8")
        self.assertEqual(transcript["language"], "en")
        self.assertEqual(len(transcript["segments"]), 2)
        self.assertEqual(transcript["segments"][0]["text"], "Hello world.")
        self.assertEqual(len(transcript["segments"][0]["words"]), 2)
        self.assertGreater(transcript["segments"][1]["words"][0]["start"], 25.0)
        self.assertEqual(transcript["_asr"]["provider"], "parakeet")
        self.assertEqual(transcript["_asr"]["timing_basis"], "native_words")
        # Must satisfy whisper_worker aligned schema and translate_srt word boundary projection!
        validated = whisper_worker._validate_aligned_result({**aligned, "language": transcript["language"]})
        self.assertEqual(len(validated["segments"]), 2)
        seg = t.TranscriptSegment.from_json(1, transcript["segments"][0])
        boundaries = t.source_word_boundaries(seg)
        self.assertEqual(len(boundaries), 3)


class QwenAsrTests(unittest.TestCase):
    def test_qwen_local_without_aligner_outputs_coarse_window_segments(self):
        class FakeTranscription:
            def __init__(self, text: str, language: str = "English") -> None:
                self.text = text
                self.language = language
                self.time_stamps = None

        init_calls: list[tuple[tuple, dict]] = []
        transcribe_calls: list[dict] = []

        class FakeQwen3ASRModel:
            @classmethod
            def from_pretrained(cls, *args, **kwargs):
                init_calls.append((args, kwargs))
                return cls()

            def transcribe(self, **kwargs):
                transcribe_calls.append(kwargs)
                return [FakeTranscription("Hello from Qwen.", "English")]

        fake_qwen_asr = types.ModuleType("qwen_asr")
        fake_qwen_asr.Qwen3ASRModel = FakeQwen3ASRModel
        fake_torch = types.ModuleType("torch")
        fake_torch.float32 = "float32"
        fake_torch.float16 = "float16"
        fake_torch.bfloat16 = "bfloat16"
        fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "clip.wav", duration_seconds=6.0)
            settings = AsrSettings.from_environment({"ASR_PROVIDER": "qwen_asr", "ASR_DEVICE": "cpu"})
            with mock.patch.dict(sys.modules, {"qwen_asr": fake_qwen_asr, "torch": fake_torch}), \
                 mock.patch.object(qwen_mod, "load_managed_provider_runtime", return_value=None):
                backend = qwen_mod.QwenAsrBackend(settings)
                transcript = backend.transcribe(str(wav_path), "en")
                backend.unload()

        self.assertNotIn("forced_aligner", init_calls[0][1])
        self.assertEqual(transcribe_calls[0]["language"], "English")
        self.assertEqual(transcribe_calls[0]["context"], "")
        self.assertFalse(transcribe_calls[0]["return_time_stamps"])
        self.assertEqual(transcript["language"], "en")
        self.assertEqual(len(transcript["segments"]), 1)
        self.assertEqual(transcript["segments"][0]["text"], "Hello from Qwen.")
        self.assertEqual(transcript["segments"][0]["words"], [])
        self.assertEqual(transcript["_asr"]["timing_basis"], "input_window")
        whisper_worker._validate_aligned_result(transcript)

    def test_qwen_local_with_forced_aligner_outputs_word_timestamps(self):
        class FakeStampItem:
            def __init__(self, text: str, start_time: float, end_time: float) -> None:
                self.text = text
                self.start_time = start_time
                self.end_time = end_time

        class FakeStampList:
            def __init__(self, items):
                self.items = items

        class FakeTranscription:
            def __init__(self) -> None:
                self.text = "Hello world."
                self.language = "English"
                self.time_stamps = FakeStampList(
                    [FakeStampItem("Hello", 0.3, 0.8), FakeStampItem("world.", 0.9, 1.4)]
                )

        init_calls: list[dict] = []
        transcribe_calls: list[dict] = []

        class FakeQwen3ASRModel:
            @classmethod
            def from_pretrained(cls, *args, **kwargs):
                init_calls.append(kwargs)
                return cls()

            def transcribe(self, **kwargs):
                transcribe_calls.append(kwargs)
                return [FakeTranscription()]

        fake_qwen_asr = types.ModuleType("qwen_asr")
        fake_qwen_asr.Qwen3ASRModel = FakeQwen3ASRModel
        fake_torch = types.ModuleType("torch")
        fake_torch.float32 = "float32"
        fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "clip.wav", duration_seconds=5.0)
            settings = AsrSettings.from_environment(
                {
                    "ASR_PROVIDER": "qwen_asr",
                    "ASR_DEVICE": "cpu",
                    "QWEN_ASR_ALIGNER_MODEL": "Qwen/Qwen3-ForcedAligner-0.6B",
                }
            )
            with mock.patch.dict(sys.modules, {"qwen_asr": fake_qwen_asr, "torch": fake_torch}), \
                 mock.patch.object(qwen_mod, "load_managed_provider_runtime", return_value=None):
                backend = qwen_mod.QwenAsrBackend(settings)
                transcript = backend.transcribe(str(wav_path), "en")
                backend.unload()

        self.assertEqual(init_calls[0]["forced_aligner"], "Qwen/Qwen3-ForcedAligner-0.6B")
        self.assertTrue(transcribe_calls[0]["return_time_stamps"])
        self.assertEqual(transcript["_asr"]["timing_basis"], "forced_aligner")
        self.assertEqual(len(transcript["segments"][0]["words"]), 2)
        seg = t.TranscriptSegment.from_json(1, transcript["segments"][0])
        self.assertEqual(len(t.source_word_boundaries(seg)), 3)

    def test_qwen_http_vllm_endpoint_and_422_fallback(self):
        calls: list[tuple[str, str, bytes]] = []

        class FakeResponse:
            def __init__(self, body: dict) -> None:
                self._raw = json.dumps(body).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return self._raw

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, req.get_header("Authorization"), req.data))
            if b"verbose_json" in req.data:
                raise urllib.error.HTTPError(
                    req.full_url, 422, "Unprocessable", {}, io.BytesIO(b'{"detail":"no verbose_json"}')
                )
            return FakeResponse(
                {
                    "text": "Remote vLLM transcript.",
                    "language": "English",
                    "words": [
                        {"word": "Remote", "start": 0.1, "end": 0.4},
                        {"word": "vLLM", "start": 0.5, "end": 0.9},
                        {"word": "transcript.", "start": 1.0, "end": 1.5},
                    ],
                }
            )

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "clip.wav", duration_seconds=4.0)
            settings = AsrSettings.from_environment(
                {
                    "ASR_PROVIDER": "qwen_asr",
                    "QWEN_ASR_BASE_URL": "http://127.0.0.1:8000/v1",
                    "QWEN_ASR_API_KEY": "secret-vllm-key",
                    "QWEN_ASR_MODEL": "Qwen/Qwen3-ASR-0.6B",
                }
            )
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                backend = qwen_mod.QwenAsrBackend(settings)
                transcript = backend.transcribe(str(wav_path), "en")
                backend.unload()

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "http://127.0.0.1:8000/v1/audio/transcriptions")
        self.assertEqual(calls[0][1], "Bearer secret-vllm-key")
        self.assertEqual(transcript["segments"][0]["text"], "Remote vLLM transcript.")
        self.assertEqual(len(transcript["segments"][0]["words"]), 3)
        self.assertEqual(transcript["_asr"]["backend"], "qwen_asr_http")
        self.assertNotIn("secret-vllm-key", json.dumps(transcript))


class IsolatedRuntimeAndSubprocessWorkerTests(unittest.TestCase):
    def test_setup_asr_preserves_existing_mfa_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path = root / "asr_runtime.json"
            manifest_path.write_text(
                json.dumps({"schema_version": 1, "mfa": {"profile": "mfa-3.4-textgrid-v1"}}),
                encoding="utf-8",
            )
            fake_runtime_root = root / "managed_runtimes"

            def fake_run(cmd, **kwargs):
                if "venv" in cmd:
                    venv_dir = Path(cmd[2])
                    py = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
                    py.parent.mkdir(parents=True, exist_ok=True)
                    py.write_text("", encoding="utf-8")
                return CommandResult(tuple(cmd), 0)

            with mock.patch.object(asr_runtime.shutil, "which", return_value="uv"), \
                 mock.patch.object(asr_runtime, "default_runtime_root", return_value=fake_runtime_root), \
                 mock.patch.object(asr_runtime, "run_command", side_effect=fake_run), \
                 mock.patch.object(asr_runtime, "_probe_package_version", return_value="0.0.6"):
                result_path = asr_runtime.install_provider_runtime(root, "qwen_asr", device="cpu")

            self.assertEqual(result_path, manifest_path)
            saved = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["mfa"]["profile"], "mfa-3.4-textgrid-v1")
            self.assertEqual(saved["providers"]["qwen_asr"]["package_version"], "0.0.6")
            loaded = load_managed_provider_runtime(root, "qwen_asr")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.provider, "qwen_asr")

    def test_subprocess_worker_stdio_protocol_isolates_stdout_noise(self):
        def fake_load(cfg):
            print("noisy library banner on stdout")
            return {"provider": "parakeet", "model": object(), "device": "cpu", "runtime_version": "0.10.0"}

        def fake_transcribe(state, req):
            print("progress bar noise")
            return {"text": "Clean result", "tokens": [], "timestamps": [], "native_language": "", "runtime_version": "0.10.0"}

        commands = [
            json.dumps({"op": "load", "provider": "parakeet", "config": {"model": "m"}}),
            json.dumps({"op": "transcribe_window", "audio_path": "a.wav"}),
            json.dumps({"op": "unload"}),
            json.dumps({"op": "shutdown"}),
        ]
        fake_in = io.StringIO("\n".join(commands) + "\n")
        fake_out = io.StringIO()
        fake_err = io.StringIO()
        with mock.patch.object(subprocess_worker, "_load_parakeet", side_effect=fake_load), \
             mock.patch.object(subprocess_worker, "_transcribe_parakeet", side_effect=fake_transcribe), \
             mock.patch.object(sys, "stdin", fake_in), \
             mock.patch.object(sys, "stdout", fake_out), \
             mock.patch.object(sys, "stderr", fake_err):
            code = subprocess_worker.main()

        self.assertEqual(code, 0)
        lines = [json.loads(line) for line in fake_out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(item["ok"] for item in lines))
        self.assertEqual(lines[1]["data"]["text"], "Clean result")
        self.assertIn("noisy library banner on stdout", fake_err.getvalue())


class PipelineStagesAndBatchIntegrationTests(unittest.TestCase):
    def test_transcribe_video_dispatches_to_parakeet_and_writes_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "sample.mkv"
            video.write_bytes(b"fake-mkv")
            wav = root / "sample.wav"

            def fake_run_command(cmd, **kwargs):
                _write_pcm16_wav(wav, duration_seconds=2.0)
                return CommandResult(tuple(cmd), 0)

            fake_transcript = {
                "language": "en",
                "segments": [{"start": 0.1, "end": 1.8, "text": "Parakeet works.", "words": []}],
                "_asr": {"schema_version": 1, "provider": "parakeet", "backend": "onnx_asr"},
            }
            config = ProjectConfig(root, {"ASR_PROVIDER": "parakeet", "ASR_DEVICE": "cpu"})
            with mock.patch.object(ProjectConfig, "resolve_tool", return_value="ffmpeg"), \
                 mock.patch.object(stages, "preflight_asr", return_value=None), \
                 mock.patch.object(stages, "run_command", side_effect=fake_run_command), \
                 mock.patch.object(stages, "transcribe_wav_with_provider", return_value=fake_transcript):
                result = stages.transcribe_video(video, config)

            self.assertTrue(result.success, result.diagnostics)
            json_path = Path(result.outputs["json"])
            self.assertTrue(json_path.is_file())
            self.assertFalse(wav.exists())
            saved = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["segments"][0]["text"], "Parakeet works.")
            self.assertEqual(saved["_asr"]["provider"], "parakeet")

    def test_explicit_transcribe_overwrites_existing_json_for_whisperx_and_other_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "sample.mkv"
            video.write_bytes(b"fake-mkv")
            json_path = root / "sample.json"
            json_path.write_text('{"language":"en","segments":[{"start":0,"end":1,"text":"Old"}]}', encoding="utf-8")
            wav = root / "sample.wav"

            # 1. Explicit transcribe with Parakeet overwrites existing .json atomically.
            def fake_ffmpeg_only(cmd, **kwargs):
                _write_pcm16_wav(wav, duration_seconds=2.0)
                return CommandResult(tuple(cmd), 0)

            fresh_parakeet = {
                "language": "en",
                "segments": [{"start": 0.0, "end": 2.0, "text": "Fresh Parakeet", "words": []}],
                "_asr": {"schema_version": 1, "provider": "parakeet", "backend": "onnx_asr"},
            }
            parakeet_config = ProjectConfig(root, {"ASR_PROVIDER": "parakeet", "ASR_DEVICE": "cpu"})
            with mock.patch.object(stages, "_config_from_args", return_value=parakeet_config), \
                 mock.patch.object(ProjectConfig, "resolve_tool", return_value="ffmpeg"), \
                 mock.patch.object(stages, "preflight_asr", return_value=None), \
                 mock.patch.object(stages, "run_command", side_effect=fake_ffmpeg_only), \
                 mock.patch.object(stages, "transcribe_wav_with_provider", return_value=fresh_parakeet):
                code = stages.main_transcribe([str(video)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["segments"][0]["text"], "Fresh Parakeet")

            # 2. Explicit transcribe with WhisperX stages into a temp dir and overwrites existing .json.
            def fake_ffmpeg_and_whisperx(cmd, **kwargs):
                if kwargs.get("label") == "ffmpeg audio":
                    _write_pcm16_wav(wav, duration_seconds=2.0)
                    return CommandResult(tuple(cmd), 0)
                out_dir = Path(cmd[cmd.index("--output_dir") + 1])
                self.assertNotEqual(out_dir.resolve(), root.resolve())
                (out_dir / "sample.json").write_text(
                    '{"language":"en","segments":[{"start":0,"end":2,"text":"Fresh WhisperX","words":[]}]}',
                    encoding="utf-8",
                )
                return CommandResult(tuple(cmd), 0)

            whisper_config = ProjectConfig(root, {"ASR_PROVIDER": "whisperx", "ASR_DEVICE": "cpu"})
            with mock.patch.object(stages, "_config_from_args", return_value=whisper_config), \
                 mock.patch.object(stages, "_whisperx_path", return_value="whisperx"), \
                 mock.patch.object(ProjectConfig, "resolve_tool", return_value="ffmpeg"), \
                 mock.patch.object(stages, "run_command", side_effect=fake_ffmpeg_and_whisperx):
                code = stages.main_transcribe([str(video)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["segments"][0]["text"], "Fresh WhisperX")
            # Staging dir must be cleaned up.
            self.assertEqual([p.name for p in root.glob(".whisperx.*")], [])

            # 3. Default pipeline call (overwrite=False) still reuses existing .json without re-running ASR.
            with mock.patch.object(stages, "run_command") as run_cmd:
                reused = stages.transcribe_video(video, parakeet_config)
            self.assertTrue(reused.success)
            run_cmd.assert_not_called()

    def test_pipeline_and_batch_stage_plans_and_preflight_failures(self):
        args = pipeline.build_parser().parse_args(["https://example.com/v"])
        args.asr_provider = "parakeet"
        self.assertIn("asr(parakeet)", pipeline.pipeline_stage_plan(args))
        args.asr_provider = "whisperx"
        self.assertIn("whisper", pipeline.pipeline_stage_plan(args))

        self.assertIn("asr(qwen_asr)", batch_runtime.batch_stage_plan(False, {"ASR_PROVIDER": "qwen_asr"}))
        self.assertIn("asr", batch_runtime.batch_stage_plan(False, {}))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("ASR_PROVIDER=parakeet\nMFA_ENABLED=0\n", encoding="utf-8")
            with mock.patch("subtitle_translation.asr.runtime.in_process_package_available", return_value=False), \
                 mock.patch.object(pipeline, "download_video") as download:
                code = pipeline.main(["--project-dir", str(root), "https://example.com/v"])
            self.assertEqual(code, 2)
            download.assert_not_called()

            with mock.patch("subtitle_translation.asr.runtime.in_process_package_available", return_value=False), \
                 mock.patch.dict("os.environ", {"SUBTITLE_TRANSLATION_PROJECT_DIR": str(root)}, clear=False), \
                 mock.patch.object(batch_runtime.Path, "cwd", return_value=root), \
                 mock.patch.object(batch_runtime, "run_acquisition") as acquire:
                batch_code = batch_runtime.main(["https://example.com/v"])
            self.assertEqual(batch_code, 2)
            acquire.assert_not_called()

    def test_worker_align_preserves_asr_provenance_and_supports_windowed_mfa(self):
        import batch_cache
        from subtitle_translation import artifacts, source_review, windowed_mfa

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            render_video = root / "talk.original.mkv"
            render_video.write_bytes(b"fake-original")
            edit_video = root / "talk.mkv"
            edit_video.write_bytes(b"fake-video")
            prepared = batch_cache.write_prepare_state(render_video, edit_video)
            wav_path = _write_pcm16_wav(root / "talk.wav", duration_seconds=6.0)
            wav_snapshot = batch_cache.capture_file_snapshot(wav_path)
            artifact = batch_cache.WavArtifact(
                media_generation=prepared.generation,
                edit_snapshot=prepared.edit_snapshot,
                wav_snapshot=wav_snapshot,
            )
            config = whisper_worker.asr_worker_config_from_environment(
                {
                    "ASR_PROVIDER": "qwen_asr",
                    "QWEN_ASR_BASE_URL": "http://127.0.0.1:8000/v1",
                    "ASR_DEVICE": "cpu",
                },
                project_dir=root,
            )
            transcription = {
                "language": "en",
                "segments": [{"start": 0.0, "end": 6.0, "text": "Hello from Qwen.", "words": []}],
                "_asr": {
                    "schema_version": 1,
                    "provider": "qwen_asr",
                    "backend": "qwen_asr_http",
                    "model": config.model,
                    "timing_basis": "input_window",
                    "sources": [],
                },
            }
            fingerprint = batch_cache.build_asr_fingerprint_from_snapshot(
                prepared.edit_snapshot,
                model=config.model,
                compute_type=config.compute_type,
                source_language="en",
                asr_options=config.options_dict(),
            )
            sidecar_path = batch_cache.write_asr_cache_for_artifact(artifact, fingerprint, transcription)
            entry = batch_cache.read_valid_asr_cache_for_artifact(artifact, fingerprint)
            self.assertIsNotNone(entry)

            align_backend = whisper_worker._create_asr_backend(config, alignment_language="en")
            aligned = align_backend.align(str(wav_path), entry.result["segments"])
            align_backend.unload()

            final_payload = dict(aligned)
            final_payload["language"] = "en"
            final_payload["_asr"] = entry.result["_asr"]
            candidate = whisper_worker.alignment_candidate_path(sidecar_path, entry.generation)
            whisper_worker.write_aligned_candidate_json(
                sidecar_path,
                entry.generation,
                candidate,
                final_payload,
                media_generation=artifact.media_generation,
            )
            final_json = root / "talk.json"
            whisper_worker.promote_aligned_candidate(candidate, final_json)

            loaded = whisper_worker.read_aligned_json(
                final_json,
                expected_media_generation=artifact.media_generation,
                expected_alignment_generation=entry.generation,
            )
            self.assertEqual(loaded["_asr"]["provider"], "qwen_asr")
            transcript = t.load_transcript(str(final_json))
            unit = source_review.SourceUnit(1, transcript.segments[0].text, 0.0, 6.0, "qwen_asr:win_0001")
            item = source_review.fallback_review(unit, "test")
            text, ranges = source_review.compose_adopted_text([item], "en")
            review = {
                "language": "en",
                "text": text,
                "text_sha256": artifacts.text_sha256(text),
                "items": [item],
                "source_map": ranges,
            }
            planned_transcript = windowed_mfa.text_source(review, transcript)
            windows = windowed_mfa.plan_windows(review, planned_transcript.segments, duration=6.0)
            self.assertEqual(len(windows), 1)
            self.assertTrue(windows[0]["eligible"])

    def test_asr_worker_config_distinct_fingerprints_and_no_secrets(self):
        whisper_cfg = whisper_worker.asr_worker_config_from_environment({"ASR_DEVICE": "cpu"})
        parakeet_cfg = whisper_worker.asr_worker_config_from_environment(
            {"ASR_PROVIDER": "parakeet", "ASR_DEVICE": "cpu"}
        )
        qwen_cfg = whisper_worker.asr_worker_config_from_environment(
            {
                "ASR_PROVIDER": "qwen_asr",
                "QWEN_ASR_BASE_URL": "http://127.0.0.1:8000/v1",
                "QWEN_ASR_API_KEY": "secret-token",
                "ASR_DEVICE": "cpu",
            }
        )
        self.assertEqual(whisper_cfg.provider, "whisperx")
        self.assertEqual(whisper_cfg.options_dict(), {"batch_size": 8})
        self.assertEqual(parakeet_cfg.provider, "parakeet")
        self.assertEqual(parakeet_cfg.model, "nemo-parakeet-tdt-0.6b-v3")
        self.assertEqual(qwen_cfg.provider, "qwen_asr")
        self.assertNotEqual(whisper_cfg.options_dict(), parakeet_cfg.options_dict())
        self.assertNotEqual(parakeet_cfg.options_dict(), qwen_cfg.options_dict())
        self.assertNotIn("secret-token", json.dumps(qwen_cfg.options_dict()))

    def test_cli_setup_asr_dispatch_and_help(self):
        with mock.patch("subtitle_translation.asr.runtime.main", return_value=0) as setup_main:
            self.assertEqual(cli.main(["setup-asr", "parakeet"]), 0)
        setup_main.assert_called_once_with(["parakeet"])

    def test_sanitize_endpoint_preserves_ipv6_brackets(self):
        self.assertEqual(
            sanitize_endpoint_for_identity("http://[::1]:8000/v1/?api_key=secret"),
            "http://[::1]:8000/v1",
        )
        self.assertEqual(
            sanitize_endpoint_for_identity("https://[2001:db8::1]/audio/transcriptions/"),
            "https://[2001:db8::1]/audio/transcriptions",
        )

    def test_crop_wav_window_rejects_partially_truncated_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "sample.wav", duration_seconds=2.0)
            raw = wav_path.read_bytes()
            # Keep RIFF header claiming 2s (64000 bytes of PCM) but truncate the PCM payload.
            wav_path.write_bytes(raw[: 44 + 1000])
            with self.assertRaisesRegex(ValueError, "truncated WAV"):
                crop_wav_window(wav_path, Path(directory) / "clip.wav", 0, 16000)

    def test_sanitize_words_handles_consecutive_and_trailing_zero_duration_words(self):
        from subtitle_translation.asr import WordTiming
        from subtitle_translation.asr.normalize import _sanitize_words

        words = [
            WordTiming("a", 1.0, 1.0),
            WordTiming("b", 1.0, 1.0),
            WordTiming("c", 1.5, 1.5),
        ]
        sanitized = _sanitize_words(words, seg_start=1.0, seg_end=1.5)
        self.assertEqual(len(sanitized), 3)
        for prev, curr in zip(sanitized, sanitized[1:]):
            self.assertLessEqual(prev["start"], prev["end"])
            self.assertLessEqual(prev["end"], curr["start"])
        self.assertLessEqual(sanitized[-1]["start"], sanitized[-1]["end"])
        self.assertLessEqual(sanitized[-1]["end"], 1.5)
        # Last word at seg_end nudged start backward by 1ms since room existed.
        self.assertLess(sanitized[-1]["start"], sanitized[-1]["end"])

    def test_parakeet_parser_rejects_mismatched_tokens_without_timestamps_and_bad_end_timestamps(self):
        from subtitle_translation.asr import DEFAULT_PARAKEET_MODEL
        from subtitle_translation.asr.backends.parakeet import parse_onnx_asr_window_payload

        win = AudioWindow("win_0001", 0, 16000, 16000)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            parse_onnx_asr_window_payload(
                {"text": "hello", "tokens": ["▁hello"], "timestamps": []},
                win,
                model=DEFAULT_PARAKEET_MODEL,
                requested_language="en",
            )
        with self.assertRaisesRegex(TypeError, "end_timestamps"):
            parse_onnx_asr_window_payload(
                {"text": "hello", "tokens": ["▁hello"], "timestamps": [0.1], "end_timestamps": 0},
                win,
                model=DEFAULT_PARAKEET_MODEL,
                requested_language="en",
            )

    def test_qwen_transcribe_ignores_unrecognized_native_language_before_valid_window(self):
        from subtitle_translation.asr import DEFAULT_QWEN_ASR_MODEL
        from subtitle_translation.asr.backends.qwen_asr import QwenAsrBackend

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "multi.wav", duration_seconds=4.0)
            settings = AsrSettings(
                provider="qwen_asr",
                model=DEFAULT_QWEN_ASR_MODEL,
                device="cpu",
                qwen_base_url="http://127.0.0.1:8000/v1",
            )
            backend = QwenAsrBackend(settings)
            windows = [
                AudioWindow("win_0001", 0, 32000, 16000),
                AudioWindow("win_0002", 32000, 64000, 16000),
            ]
            payloads = iter(
                [
                    {"text": "first part", "language": "English, Japanese"},
                    {"text": "second part", "language": "Japanese"},
                ]
            )
            with mock.patch("subtitle_translation.asr.backends.plan_audio_windows", return_value=windows), \
                 mock.patch(
                     "subtitle_translation.asr.backends.qwen_asr._post_audio_transcription",
                     side_effect=lambda *args, **kwargs: next(payloads),
                 ):
                transcript = backend.transcribe(str(wav_path), "")
            self.assertEqual(transcript["language"], "ja")

    def test_qwen_http_post_wraps_invalid_json_in_runtime_error(self):
        from subtitle_translation.asr import DEFAULT_QWEN_ASR_MODEL
        from subtitle_translation.asr.backends.qwen_asr import _post_audio_transcription

        class _FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b"<html>502 Bad Gateway</html>"

        with tempfile.TemporaryDirectory() as directory:
            wav_path = _write_pcm16_wav(Path(directory) / "clip.wav", duration_seconds=0.5)
            with mock.patch("urllib.request.urlopen", return_value=_FakeResponse()):
                with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
                    _post_audio_transcription(
                        "http://127.0.0.1:8000/v1/audio/transcriptions",
                        wav_path=wav_path,
                        model=DEFAULT_QWEN_ASR_MODEL,
                        language="en",
                        api_key="",
                        timeout=10.0,
                    )

    def test_subprocess_asr_client_wraps_broken_pipe_and_invalid_json(self):
        import io
        from subtitle_translation.asr.backends import SubprocessAsrClient

        class _BrokenPipeStream:
            def write(self, _data):
                raise BrokenPipeError("broken pipe")

            def flush(self):
                pass

        class _FakeProc:
            def __init__(self, stdin, stdout, code=1):
                self.stdin = stdin
                self.stdout = stdout
                self._code = code

            def poll(self):
                return self._code

        client = SubprocessAsrClient(("python",))
        client._process = _FakeProc(_BrokenPipeStream(), io.StringIO(""))
        with self.assertRaisesRegex(RuntimeError, "communication failed"):
            client.request({"op": "load"})

        client._process = _FakeProc(io.StringIO(), io.StringIO("not-json\n"), code=2)
        with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
            client.request({"op": "load"})

    def test_transcribe_video_handles_null_info_language_and_preserves_wav_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav_input = _write_pcm16_wav(root / "voice.wav", duration_seconds=1.0)
            original_bytes = wav_input.read_bytes()
            (root / "voice.info.json").write_text(json.dumps({"language": None}), encoding="utf-8")
            config = ProjectConfig(root, {"ASR_PROVIDER": "parakeet", "ASR_DEVICE": "cpu"})
            captured: dict[str, object] = {}

            def fake_ffmpeg(args, **_kwargs):
                # Output WAV must NOT overwrite the user's input .wav
                out_wav = Path(args[args.index("-ac") + 2])
                self.assertNotEqual(out_wav.resolve(), wav_input.resolve())
                self.assertEqual(out_wav.stem, wav_input.stem)
                out_wav.write_bytes(original_bytes)
                return stages.CommandResult(tuple(args), 0)

            def fake_transcribe(wav_path_arg, _settings, *, source_language=""):
                captured["language"] = source_language
                captured["wav_path"] = Path(wav_path_arg)
                return {"language": source_language, "segments": []}

            with mock.patch.object(ProjectConfig, "resolve_tool", return_value="ffmpeg"), \
                 mock.patch("subtitle_translation.stages.preflight_asr"), \
                 mock.patch("subtitle_translation.stages.run_command", side_effect=fake_ffmpeg), \
                 mock.patch("subtitle_translation.stages.transcribe_wav_with_provider", side_effect=fake_transcribe):
                result = stages.transcribe_video(wav_input, config, overwrite=True)

            self.assertTrue(result.success, result.diagnostics)
            self.assertEqual(captured["language"], "en")
            self.assertTrue(wav_input.is_file())
            self.assertEqual(wav_input.read_bytes(), original_bytes)
            self.assertFalse(captured["wav_path"].parent.exists())


if __name__ == "__main__":
    unittest.main()
