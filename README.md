# 🎬 Subtitle Translation

> 以标准词级 JSON（WhisperX 兼容格式，支持 **WhisperX / Parakeet / Qwen3-ASR**）为唯一主字幕源的全自动视频字幕下载、语义翻译、精准对轴（窗口化 MFA / ASR 词轴）与 ASS 硬压工具。
>
> **v3.x 核心演进 🚀**：
> - **AI Harness 端到端语义工作流**：全面支持 **Google Antigravity (`agy`)**、**OpenAI Codex (`codex`)** 与 **DeepSeek Harness (`dsh`)**，内置只读提示词沙盒（含 `proofread_prompt.md`）、子代理提示词透传、反翻译腔自然语序规则、**Phase 2.5 纯译文通读润色**与本地双确定性门禁，并支持跨厂商实时流式思考/进度可视化。
> - **多引擎 ASR 隔离接入**：除默认 **WhisperX** 外，原生支持 **Parakeet TDT (`onnx-asr`)** 与 **Qwen3-ASR**（本地隔离虚拟环境 / 外部 OpenAI & vLLM HTTP 端点），配合 `subtitle-translation setup-asr` 一键安装隔离运行时与 `transcribe` 统一听录入口。

---

## ✨ 核心特性

- 🧠 **双语义引擎可选（`SEMANTIC_BACKEND`）**：
  - **AI Harness 模式（`SEMANTIC_BACKEND=harness`）**：支持 `antigravity`（`agy`）、`codex`（OpenAI `codex`）与 `deepseek`（`@deepseek-ai/dsh`）三大厂商，复用各自 OAuth 订阅额度或 API 配置，具备原生联网搜证、长文全局一致性、强制子代理提示词透传、Phase 2.5 纯译文通读润色与自主调用本地门禁纠错能力。
  - **直连 API 模式（`SEMANTIC_BACKEND=api`，默认）**：保留完整的两阶段翻译（先整句翻译，再外置 `split_prompt.md` 断句）、Tavily 联网术语调研、可选 Chroma RAG、共享会话上下文压缩与 OpenRouter 公开目录窗口探测。
- 🎙️ **多 ASR 引擎兼容接入（`ASR_PROVIDER`）**：默认 **WhisperX**，可选 **Parakeet TDT（`onnx-asr` 跨平台轻量后端）** 与 **Qwen3-ASR（本地隔离 `uv` 环境 + 可选 `Qwen3-ForcedAligner-0.6B` / 外部 vLLM & OpenAI HTTP 端点）**；内置纯标准库停顿感知长音频切分（严格 ≤ 55s，满足 MFA 60s 上限），输出统一标准 JSON，无缝对接 MFA、直连 API、AI Harness 与 Batch 调度。
- 🎯 **精准声学对轴（`MFA_ENABLED=1`）**：翻译后按来源 ASR 粗时间自动合并窗口（上限 60s / 12 单元、零额外 padding），单项目一次 corpus MFA 对齐（`num_jobs=1`），含词长/空洞声学保护与粗时间重叠协调；非英文或兼容模式可设 `MFA_ENABLED=0` 使用 ASR 原生词轴投影（WhisperX / Parakeet / Qwen ForcedAligner）。
- 📡 **实时透明可观测**：统一 Loguru 彩色终端 + 纯文本项目日志；Harness 模式下实时流式展示 `[Plan]`、`[Search]`、`[Think]`（长思考单行摘要，完整版归档至沙盒 `trace_*.md`）、`[Write]`、`[Gate]`、`[Reply]` 与 `[Done]`。
- ⚡ **自动资源调度 Batch**：自动计算并发容量、NVENC 4 路池与 ASR 全局串行互斥、按引擎/模型/参数隔离的缓存指纹、断点恢复（`.prepare.json` / `.asr.json` / `.asr.lock` / generation 原子发布）与两次 `Ctrl+C` 优雅/强杀控制。
- 🛡️ **只读场景检测 & 独立纯译文校对**：场景检测仅生成 sidecar，绝不篡改字幕时间；支持独立 `subtitle-translation proofread` 只校对目标语言并原子发布。

---

## 🚀 快速开始

> ⚠️ Windows 主机请使用 **PowerShell 7**；Linux / WSL 使用 **bash**。

### 1. 一键安装环境、MFA 与可选 ASR 引擎

```powershell
# Windows (PowerShell 7)
.\scripts\setup.ps1 -InstallMfa
# 可选同时安装隔离的 Parakeet / Qwen3-ASR 运行时：
# .\scripts\setup.ps1 -InstallMfa -InstallParakeet -InstallQwenAsr
subtitle-translation help
```

```bash
# Linux / WSL
./scripts/setup.sh --mfa
# 可选同时安装隔离的 Parakeet / Qwen3-ASR 运行时：
# ./scripts/setup.sh --mfa --parakeet --qwen-asr
subtitle-translation help
```

`setup` 会用 `uv` 创建隔离的项目 `.venv`、安装 CLI 与默认 ASR/PyTorch 依赖、从包内模板补齐缺失配置并注册全局 `subtitle-translation` shim（无需手动改 PATH，不覆盖已有 `.env` 值）。

- 新建模板默认：`ASR_PROVIDER=whisperx`、`SEMANTIC_BACKEND=api`、`MFA_ENABLED=1`、`PROOFREAD=0`、`PIPELINE_SKIP_BURN=1`。
- MFA 当前仅支持**英文源文**；翻译其他源语言请在 `.env` 中设置 `MFA_ENABLED=0`。

### 2. （可选）切换 Parakeet / Qwen3-ASR 语音识别引擎

可随时通过 `setup-asr` 单独安装隔离引擎环境（写入配置根 `asr_runtime.json`，与主 `.venv` 及 MFA 互不冲突）：

```text
subtitle-translation setup-asr parakeet
subtitle-translation setup-asr qwen_asr
```

在 `.env` 中切换：

```ini
# 可选 whisperx (默认) | parakeet | qwen_asr
ASR_PROVIDER=parakeet

# 若使用 Qwen3-ASR 且希望输出原生词级时间戳（兼容 MFA_ENABLED=0 或非英语）：
# QWEN_ASR_ALIGNER_MODEL=Qwen/Qwen3-ForcedAligner-0.6B

# 若直连外部 OpenAI / vLLM 兼容 /audio/transcriptions 服务（无需本地安装 qwen-asr）：
# ASR_PROVIDER=qwen_asr
# QWEN_ASR_BASE_URL=http://127.0.0.1:8000/v1
# QWEN_ASR_API_KEY=
```

### 3. （可选）开启 AI Harness 模式（Antigravity / Codex / DeepSeek）

安装并登录对应的厂商 Harness CLI（`agy`、`codex` 或 `@deepseek-ai/dsh`），然后在 `.env` 中启用：

```ini
SEMANTIC_BACKEND=harness
# 可选 antigravity | codex | deepseek
HARNESS_PROVIDER=antigravity
HARNESS_MODEL=
# 可选推理强度：none | low | medium | high | xhigh | max
HARNESS_EFFORT=
# 高级可选（不在模板展开，详见 docs/cli-and-env.md）：HARNESS_TIMEOUT=1800 / HARNESS_MAX_CONCURRENCY=1
```

---

## 💻 常用命令

```text
subtitle-translation pipeline "URL"
subtitle-translation batch "URL1" "URL2" --report "batch-result.json"
subtitle-translation transcribe "video.mkv" --lang en
subtitle-translation translate "video.json" --video "video.mkv" --lang en --target-lang zh
subtitle-translation translate "video.json" --only-glossary
subtitle-translation translate "video.json" --video "video.mkv" --only-scenes
subtitle-translation proofread "video.beautified.json"
subtitle-translation proofread "video.beautified.json" --output-json "reviewed.beautified.json"
subtitle-translation merge-ass "video.zh.ass" "video.en.ass"
subtitle-translation burn "video.mkv" --sub-file "video.en-zh.ass"
subtitle-translation setup-mfa
subtitle-translation setup-asr parakeet
subtitle-translation setup-asr qwen_asr
```

- **极简 CLI 契约**：命令行只保留 URL、文件路径、语言、输出位置与 `--only-*`；开关与调优参数统一在 `.env` 配置（未知或已废弃开关会直接报错）。完整对照见 [CLI 与环境配置](docs/cli-and-env.md)。
- **`transcribe` 听录入口**：取代旧 `whisper` 命令（保留 `whisper` 与 `scripts/whisper.*` 为兼容别名），按 `ASR_PROVIDER` 自动分派引擎；显式运行会重新听录并原子覆盖已有 `.json`（失败不破坏旧文件），`pipeline` 内部续跑仍复用已有 `.json`。
- **目录规则**：子命令前加 `--project-dir` 仅指定配置根，不改变输出根；`cookies.txt` 始终只从当前命令执行目录读取。每次 `yt-dlp` 业务调用前自动先清理缓存。
- **硬压固化与别名**：旧 `ffmpeg-burn` / `mpv-burn` 均为 `burn` 转发别名，硬压固定使用 `ffmpeg + H.265 (hevc_nvenc/libx265) + Opus (libopus)`。

---

## 🔄 工作流一览

### 🌟 路径 A：AI Harness + 后置窗口 MFA（`SEMANTIC_BACKEND=harness`, `MFA_ENABLED=1`）

```text
download -> prepare-video -> ASR 识别 (WhisperX / Parakeet / Qwen3-ASR -> .json)
  -> AI Harness 隔离沙盒：
       Phase 1   联网查证 glossary + 源文局部审阅 -> commit-review + 本地 pySBD 分句
       Phase 2   自然语序整句翻译 + 字幕断句 + 简介/章节（强制子代理透传全部 prompt）
       Phase 2.5 依据 proofread_prompt.md 脱稿通读润色纯译文（冻结 source_parts，不改源文）
       Phase 3   verify-bundle 终审门禁
  -> 本地复验回流 -> 窗口 corpus MFA 重新对轴 -> 只读场景检测 -> ASS / SRT / .description -> 可选 burn
```

- **隔离沙盒与防篡改**：Harness 运行于 `.asr_work/harness_jobs/<id>/<uuid>/`，将 `glossary_prompt.md`、`translate_prompt.md`、`split_prompt.md` 与 `proofread_prompt.md` 只读打包至 `input/prompts/`，输入快照不含时间戳且全量受 SHA-256 防篡改校验，子进程自动剥离无关第三方 API Key。
- **质量与风格约束**：`TASK.md` 将 `input/prompts/*.md` 作为风格、语气与标点的唯一权威，强制所有分片子代理在写作前读取全部提示词与 `out/glossary.md`；要求先按目标语自然语序成句再断句（杜绝源语从句倒装导致的翻译腔），并在终审前完成 Phase 2.5 纯译文通读润色。
- **权限收敛与严格失败**：三大厂商均在沙盒权限收敛下运行（`antigravity` 使用临时 `--settings` 仅放行 `out/**` 与双门禁；`codex` / `deepseek` 默认 `workspace-write`，支持高级手写覆盖 `CODEX_SANDBOX_MODE` / `DSH_PERMISSION_MODE`）；门禁未通过时最多支持 2 轮会话续修；失败直接报错，绝不静默回退到直连 API。
- 设为 `MFA_ENABLED=0` 时，Harness 交付结果同样可直接走本地 ASR 词轴投影（WhisperX / Parakeet / Qwen ForcedAligner），兼容多语言源文。

### 🔌 路径 B：直连 API 模式（`SEMANTIC_BACKEND=api`，默认）

- **`MFA_ENABLED=1`（默认模板）**：
  `download -> prepare-video -> ASR 识别 (.json) -> glossary/source_review -> 整句翻译 -> 外置 split_prompt 断句 -> 窗口 corpus MFA -> 只读场景检测 -> 可选纯译文校对 -> ASS -> 可选 burn`
- **`MFA_ENABLED=0`（兼容 ASR 词轴）**：
  `download -> prepare-video -> ASR 识别 (.json) -> 只读场景检测 -> glossary -> 整句翻译 -> 外置 split_prompt 断句 -> ASR 词轴投影 -> 可选纯译文校对 -> ASS -> 可选 burn`

> 📌 **核心质量与数据契约**：
> - `glossary` 是唯一自动源文编辑阶段；英文 `source_review` 严控局部词改（`readability ≤ 2`、`context ≤ 4`、禁移词），绝不为流畅度重写句式。
> - `translate` 先整句翻译（内置每批 20 句、共享项目会话、温度 0.3、完整 glossary 常驻、约 80% 窗口自动压缩），再按外置 `split_prompt.md` 独立断句（温度 0.1，不要求目标严格拼接相等；源文不可定位时回退整句且不缓存失败分割身份）。
> - 模型上下文窗口优先读取 `providers.json` 的 `model_info`，缺失时匿名查 OpenRouter 公开目录（不请求 provider `/models`），成功后按实际请求 ID 回写本地配置，未命中按 `32768` tokens 规划。
> - SRT 仅为检查输出，翻译阶段永不覆写原始识别 `.json`；ASS/SRT 序列化按各自精度取整后再分解时/分/秒，杜绝小数进位错误。
> - 详细设计见 [两阶段翻译协议](docs/superpowers/specs/2026-12-08-two-stage-translation.md)、[上下文预算](docs/superpowers/specs/2026-11-19-translation-context.md) 与 [AI Harness 设计规格](docs/superpowers/specs/2026-12-09-ai-harness-semantic-workflow.md)。

---

## 🎙️ 多引擎 ASR 与 MFA 对齐

### ASR 引擎对照

| `ASR_PROVIDER` | 默认模型 | 词级时间戳 | 安装方式 | 适用场景与特性 |
|---|---|---|---|---|
| `whisperx`（默认） | `large-v3-turbo` | 内置 wav2vec2 对齐 | `setup.ps1` / `setup.sh` 默认安装 | 多语言成熟基线；支持 `WHISPER_ALIGN_MODEL` 覆盖 |
| `parakeet` | `nemo-parakeet-tdt-0.6b-v3` | 原生 TDT 词级时间戳聚合 | `subtitle-translation setup-asr parakeet` | 基于跨平台轻量 `onnx-asr`（CPU/CUDA ONNXRuntime），无需 NVIDIA NeMo；同时兼容 `MFA_ENABLED=0/1` |
| `qwen_asr`（本地） | `Qwen/Qwen3-ASR-1.7B` | 可选 `QWEN_ASR_ALIGNER_MODEL` | `subtitle-translation setup-asr qwen_asr` | 独立 `uv` 环境隔离 `transformers==4.57.6`，不与主环境冲突；可配 `Qwen/Qwen3-ForcedAligner-0.6B` 输出词轴 |
| `qwen_asr`（HTTP） | 服务端模型 | 取决于服务端返回 | 无需安装本地依赖 | 配置 `QWEN_ASR_BASE_URL`（+ 可选 `QWEN_ASR_API_KEY`）直连外部 OpenAI / vLLM `/audio/transcriptions` 端点 |

- **隔离与预检**：`setup-asr` 通过 `uv` 建立独立虚拟环境并原子注册至配置根 `asr_runtime.json` 的 `providers` 节（不覆盖 `mfa` 节）；未选引擎绝不 eager import，`pipeline` / `batch` 在媒体阶段前自动执行 preflight 校验。
- **长音频切分**：Parakeet 与 Qwen3-ASR 均使用纯标准库 16kHz PCM 停顿感知切分（默认目标 25s / 上限 45s，硬上限 ≤ 55s），确保每个片段满足 MFA 60s 窗口限制；输出写入 `_asr` 溯源摘要（`SourceResult v1`）。详见 [Parakeet / Qwen3-ASR 接入设计](docs/superpowers/specs/2026-12-12-parakeet-qwen-asr-integration.md)。

### MFA 安装与对齐边界

```text
subtitle-translation setup-mfa
subtitle-translation setup-mfa --distribution Debian
```

- 受管理 profile 锁定 **MFA 3.4.3**（与项目 `.venv` 隔离）：Windows x86_64 默认原生安装，仅显式 `--distribution` 时使用已有 WSL；Linux x86_64 本机安装。
- Windows 原生执行使用独立短路径目录避免 SQLite 路径上限，完整 SHA-256 缓存身份不变；工具进程设置 `PYTHONNOUSERSITE=1` 并清理继承的 `PYTHONPATH`/`PYTHONHOME`。
- 按来源 ASR 粗时间合并跨段/共享来源窗口（每块上限 60 秒 / 12 源单元、零 padding），整片所有有效窗口一次性 corpus 对齐（`num_jobs=1`）；词长 > 2s 或空洞 > 3s 触发保守降级为整句粗时间并自动协调粗时间重叠，不伪造词轴或重发翻译。详见 [MFA 安装配置](docs/mfa-installation-preferences.md)。

---

## ✍️ 独立纯译文校对

`subtitle-translation proofread <base>.beautified.json` 仅针对已翻译、已定时且含稳定事件 ID/源文范围的工作 JSON 重跑纯译文校对：
- 不受 `PROOFREAD=0` 或 `MFA_ENABLED` 影响，不重跑翻译、glossary、MFA、场景或元数据；
- 默认原位原子更新并重新导出 `.<source>.ass`（不再带 `.proofread` 后缀）、`.<target>.ass`、`.<source>-<target>.ass` 与检查 SRT，可用 `--output-json` 另存；
- 优先采用文件内保存的 `subtitle_languages`，冲突显式报错。详见 [独立校对契约](docs/superpowers/specs/2026-11-16-standalone-proofread.md)。

---

## 📦 产物与缓存说明

| 产物 / 目录 | 用途 |
|---|---|
| `.json` | 原始 ASR 识别结果（WhisperX 兼容 JSON，含 `_asr` 溯源摘要；翻译阶段只读，显式 `transcribe` 才原子覆盖） |
| `.beautified.json` | 派生工作 JSON（沿用兼容名，仅保存 `segments[].words[]`，移除旧根级 `word_segments`） |
| `glossary.md` / `.source_review.json` / `.web_evidence.json` | 术语库、不可变采用稿指针与网页证据 |
| `.asr_work/text_events/` / `.asr_work/harness_jobs/` | MFA 前 `pending` 文本检查点与 Harness 隔离沙盒（含只读 `input/prompts/` 与完整 `trace_*.md`） |
| `.scenes.json` / `.scenechange.txt` | 独立只读场景检测 sidecar |
| `.split.<lang>.srt` / `.<src>.ass` / `.<tgt>.ass` / `.<src>-<tgt>.ass` | 最终字幕产物 |
| `.<target>.description` | 目标语言标题、简介、标签与同名原片内嵌章节 |

> 💡 显式运行 `subtitle-translation translate` 每次重新执行语义翻译并覆盖输出（仍复用 ASR/场景/原生 MFA 声学缓存）；`pipeline` / `batch` 内部续跑按缓存身份复用。

---

## 📋 运行日志

应用日志统一由 **Loguru** 驱动，格式：`时间(+时区) | LEVEL | 项目 | 阶段 | 消息`。
- 控制台固定 ANSI 彩色输出；日志文件始终纯文本、每轮覆盖不轮转、绝不污染 `stdout` 路径 marker。
- 单项目固定写入视频目录 `subtitle-translation.log`（`--video` 优先，否则输入 JSON 目录）；`batch` 全部汇总至命令执行目录 `batch-result.log`（含 worker 故障诊断）。
- 统一由 `.env` 的 `LOG_LEVEL`（默认 `INFO`）控制终端与文件阈值。详见 [运行日志](docs/logging.md)。

---

## ⚙️ Batch 并发资源与恢复

- **自动容量（不接受手动 `-j`）**：CPU/IO 并发固定为 `max(1, (os.cpu_count() or 1) // 4)`；`prepare` 与 `burn` 共用 4 路 NVENC 池；NVENC 与 ASR 阶段严格互斥；ASR worker 全局串行复用模型；Harness 模式叠加 `HARNESS_MAX_CONCURRENCY` 信号量（默认 `1`）。
- **中断与容错**：第一次 `Ctrl+C` 停止接纳新阶段并等待活动任务收尾；第二次 `Ctrl+C` 强杀活动进程树与 worker 并返回 `130`。worker 意外退出触发 fail-fast，已完成对齐的任务仍可继续后处理与硬压。
- **恢复与指纹隔离**：`.prepare.json`、`.asr.json`、`.asr.lock`、generation candidate 与原子发布语义保持一致；`batch_cache` 自动按 ASR 引擎、模型与参数隔离指纹（API key 绝不进入指纹）；URL batch 会在启动前拦截 `PIPELINE_SKIP_DOWNLOAD` / `PIPELINE_SKIP_WHISPER`。

---

## 🧪 验证与文档导航

```powershell
# Windows (PowerShell 7)
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

```bash
# Linux / WSL
./.venv/bin/python -m unittest discover -s tests
```

自动测试全量 mock 网络、LLM、yt-dlp、ffmpeg、ASR（WhisperX / Parakeet / Qwen3-ASR）、MFA 与 Harness（真实媒体、安装矩阵与模型质量单独验收）。

- 🆕 [v3.2.1 发布说明](docs/releases/v3.2.1.md) · [v3.2.0](docs/releases/v3.2.0.md) · [v3.1.0](docs/releases/v3.1.0.md) · [v3.0.0](docs/releases/v3.0.0.md) · [Parakeet / Qwen3-ASR 接入设计](docs/superpowers/specs/2026-12-12-parakeet-qwen-asr-integration.md) · [AI Harness 语义子工作流设计](docs/superpowers/specs/2026-12-09-ai-harness-semantic-workflow.md)
- 📜 [迁移说明 (MIGRATION)](MIGRATION.md) · [v2.1.3](docs/releases/v2.1.3.md) · [v2.1.2](docs/releases/v2.1.2.md) · [v2.1.1](docs/releases/v2.1.1.md)
- 🧭 [CLI 与环境配置](docs/cli-and-env.md) · [MFA 安装配置](docs/mfa-installation-preferences.md) · [运行日志](docs/logging.md)
- 🏛️ [技术与协作约束 (AGENTS)](AGENTS.md) · [协作纪律 (DISCIPLINE)](DISCIPLINE.md) · [2.1 架构基线](docs/v2.1-architecture.md) · [Python CLI 设计不变量](docs/superpowers/specs/2026-08-21-python-cli-rewrite-design.md)
- 📄 [许可证 GPL-3.0](LICENSE)

> 🔒 **提交红线**：本地 `.env`、`providers.json`、`tavily_domains.json`、`cookies.txt`、本地 prompt、`template.ass`、媒体、字幕、术语、sidecar、模型/runtime、Chroma 与 batch 报告均禁止提交。外部维护的 `*_prompt.example.md` 文案不在本项目修改。
