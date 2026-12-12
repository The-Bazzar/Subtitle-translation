# Parakeet (`onnx-asr`) 与 Qwen3-ASR 兼容接入设计

状态：已实现（单引擎切换 + 隔离运行时 + 外部 HTTP/vLLM + 单元测试覆盖；真实权重推理与长音频精度仍需按目标硬件验收）。
日期：2026-12-12。

## 1. 目标与边界

在不破坏既有 WhisperX 默认行为、Batch generation/锁/原子 publish 协议、窗口化 MFA（60s 上限）以及 AI Harness / 直连 API 语义链路的前提下，新增统一 ASR 适配层，提供单引擎可切换接入：

- `ASR_PROVIDER=whisperx`（默认，完全沿用既有行为与缓存指纹）
- `ASR_PROVIDER=parakeet`（基于轻量跨平台 `onnx-asr`，不依赖 NVIDIA NeMo）
- `ASR_PROVIDER=qwen_asr`（支持本地隔离 `qwen_asr` + 可选 `Qwen3-ForcedAligner-0.6B` + 外部 OpenAI/vLLM `/audio/transcriptions` HTTP 端点）

同时在输出 `_asr.sources` 中保留 `SourceResult v1` 摘要结构，为后续多源并发优选预留数据契约。

## 2. 模块结构

```text
core/subtitle_translation/asr/
  __init__.py          # 公开入口、懒加载工厂 create_asr_backend / transcribe_wav_with_provider
  schema.py            # AsrSettings、AsrCapabilities、AudioWindow、SourceResult v1、语言与端点规范化
  audio.py             # 纯标准库 16kHz PCM WAV 检查、停顿感知长音频窗口切分（≤55s）、原子裁剪
  normalize.py         # SentencePiece/BPE token→词聚合、SourceResult v1 → 标准字幕 JSON 转换
  runtime.py           # setup-asr 命令与 asr_runtime.json providers 节管理、preflight_asr
  subprocess_worker.py # 零主环境依赖的 JSON-lines stdio worker（运行于隔离引擎 venv）
  backends/
    __init__.py        # SubprocessAsrClient
    parakeet.py        # Parakeet onnx-asr 适配（CPU/CUDA ONNXRuntime + 原生词级时间戳）
    qwen_asr.py        # Qwen3-ASR 适配（本地隔离/进程内 + 可选 ForcedAligner + HTTP/vLLM 端点）
```

## 3. 核心设计决策

1. **Parakeet 仅使用 `onnx-asr`**：避免 NVIDIA NeMo 在 Windows / Python 3.13 下的重型依赖与安装障碍。通过 `.with_timestamps()` 获取 subword tokens 与相对时间戳，经 `aggregate_subword_tokens_to_words` 聚合成单调非重叠词轴并加回窗口 sample 偏移，兼容 `MFA_ENABLED=1` 与 `MFA_ENABLED=0`。
2. **Qwen3-ASR 依赖隔离与双模式**：
   - 本地模式：因官方 `qwen-asr` 依赖 `transformers==4.57.6`，与主 `.venv`（`whisperx` + `transformers 5.x`）冲突，新增 `subtitle-translation setup-asr qwen_asr` 使用 `uv` 创建独立 venv 并原子注册到 `asr_runtime.json` 的 `providers` 字段（与 `mfa` 字段并存互不覆盖）。运行时经 `subprocess_worker.py`（`PYTHONNOUSERSITE=1` 且清理 `PYTHONPATH`/`PYTHONHOME`）执行持久化模型加载与逐窗口推理。
   - 外部 HTTP/vLLM 模式：设置 `QWEN_ASR_BASE_URL` 后直接向 `<base_url>/audio/transcriptions` 发起 multipart POST（支持可选 `QWEN_ASR_API_KEY` Bearer 鉴权，遇到 400/422 时由 `verbose_json` 自动降级至 `json`），不要求本地安装 `qwen-asr`。
   - 可选强制对齐：默认关闭 `return_time_stamps=False` 且不加载 ForcedAligner；显式配置 `QWEN_ASR_ALIGNER_MODEL`（如 `Qwen/Qwen3-ForcedAligner-0.6B`）时同步加载并解析 `time_stamps` 输出词级时间戳。
3. **统一长音频窗口切分**：`plan_audio_windows` 仅使用标准库 `wave` + RMS 能量轮廓，在停顿处切分目标 `25s`、上限 `45s`（硬上限 `55s`）的整数 sample 窗口，确保每条输出 segment 均满足 `windowed_mfa.py` 的 60s 窗口约束且不丢语音。
4. **Batch / 缓存 / 凭据隔离**：
   - `AsrWorkerConfig` 新增 `provider` 及相关配置，`whisper_worker:_create_asr_backend` 按 provider 懒加载；Parakeet 与 Qwen-ASR 的 `align()` 采用轻量透传并保留 `.asr.json` 中的 `words` 与 `_asr` 溯源，既有 `.prepare.json` / `.asr.json` / `.asr.lock` / generation / 原子 publish 语义完全不变。
   - `cache_options()` 按引擎与参数隔离缓存指纹，且严禁包含 `HF_TOKEN`、`QWEN_ASR_API_KEY` 或 URL 内嵌凭据。
   - `pipeline`、`batch` 与 `transcribe`（兼容别名 `whisper`）子命令在媒体下载/提取前执行 `preflight_asr`，未安装运行时直接返回退出码 2，不静默回退至 WhisperX。
