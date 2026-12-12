# 命令行与环境配置

## 查看帮助

```powershell
subtitle-translation help
subtitle-translation translate --help
```

help 打印全部子命令的真实参数帮助，不运行模型、下载、安装或初始化配置。--help / --version 属于元信息操作，仍保留。

## 命令行只描述本次项目

| 命令 | 保留的项目参数 |
|---|---|
| pipeline | URL、--video、--json、--existing-ass、--output、--source-lang/--lang、--target-lang、--project-dir |
| batch | URLs、--report、--source-lang/--lang、--target-lang |
| translate | JSON、--video、--template、--output、--glossary、--source-lang/--lang、--target-lang、--only-scenes、--only-glossary、--only-output-path |
| proofread | 已完成的翻译工作 JSON、--output-json、--output、--template、--glossary、--source-lang/--lang、--target-lang |
| download | URL、--project-dir |
| prepare-video | 原片路径、--project-dir |
| transcribe | 视频路径、--lang/--source-lang、--project-dir（自动分派至 `ASR_PROVIDER` 配置的引擎；每次显式运行均重新识别并覆盖已有 `.json`；原 `whisper` 保留为兼容别名） |
| burn | 视频/字幕路径、--sub-file、--output、--project-dir |
| merge-ass | 两份 ASS 路径、--output |
| init | --directory |
| setup-mfa | Windows 默认原生；--distribution 显式选择已有 WSL 发行版 |
| setup-asr | `parakeet` / `qwen_asr`、--device（auto/cuda/cuda128/cpu）、--python、--project-dir（创建隔离 `uv` 引擎环境并写入 `asr_runtime.json`） |

全局 --project-dir 仍用于选择配置根，不改变输出根。语言等项目参数可覆盖配置对应默认值。only 模式保留：显式选择 only-scenes/only-glossary 时执行所选阶段，不因 pipeline 对应 skip 配置而变成空操作。内部候选工作 JSON 路径仍供 batch 协调器使用。

普通 subtitle-translation translate 每次重新翻译及联合断句，PROOFREAD=1 时重新校对，覆盖旧输出；不以 .beautified.json 或文本/定时检查点命中跳过这些请求。
原始 ASR 不改写，glossary/采用稿、场景、检索库和原生 MFA 声学缓存可复用；--only-* 仍只执行所选操作。pipeline/batch 的内部续跑策略不变。

proofread <base>.beautified.json 明确校对已有目标文本，每次重跑校对，不受 PROOFREAD=0 影响，也不启动翻译/对轴。默认更新输入工作 JSON；--output-json 另存 JSON，--output 单独控制双语 ASS。规范源文 ASS 为 .<source>.ass，不再带 proofread 后缀。
新工作 JSON 的 subtitle_languages 优先于环境默认语言；与已保存语言冲突的显式参数报错。旧文件无该字段时使用 CLI/.env/ASR 默认值并警告。只接受完整已定时的新结构，不从原始 ASR、ASS/SRT 或文本检查点恢复缺失字段。详见 [输入输出契约](superpowers/specs/2026-11-16-standalone-proofread.md)。

## 开关和调优全部从环境配置读取

以下参数不再解析：--mfa/--no-mfa、--proofread/--no-proofread、--no-split、所有 --skip-*、--quiet、--force、--dry-run、--batch-size、分段/场景调优参数、provider/model/device/编码器调优和任意额外 burn argv。旧参数直接报错，不提供静默兼容。

`.env.example` 仅保留日常最常用的 **31 个常见参数**；其余有效的高级调优、工具路径与细粒度阶段控制参数**不在模板中展示**，但代码完整支持读取，按需手写进 `.env` 或进程环境即可生效。

### 常见参数（包含在 `.env.example` 中）

| 配置 | 默认值 | 作用 |
|---|---|---|
| `ASR_PROVIDER` | `whisperx` | 语音识别引擎：`whisperx`（默认）、`parakeet`（`onnx-asr`）或 `qwen_asr`（本地 `qwen_asr` 或外部 HTTP/vLLM 端点） |
| `WHISPER_MODEL` / `WHISPER_DEVICE` | `large-v3-turbo` / 留空 | WhisperX 默认模型与推理设备（留空自动探测 NVIDIA GPU） |
| `HF_TOKEN` | 留空 | Hugging Face token，提升模型下载速率 |
| `MFA_ENABLED` | 模板 `1` | 默认常开翻译后窗口化 MFA（仅英文源文，需先 `setup-mfa`）；`0` 为 ASR 词轴兼容模式 |
| `SOURCE_LANG` / `TARGET_LANG` | 留空 / `zh` | 源/目标语言（ISO 代码或语言名），输出后缀规范为 ISO 639 |
| `SEMANTIC_BACKEND` | `api` | `api` 直连 LLM API，`harness` 将术语/审阅/翻译/断句/简介委派给外部 AI Harness |
| `HARNESS_PROVIDER` | `antigravity` | AI Harness 厂商：`antigravity`（`agy`）、`codex`（OpenAI `codex`）或 `deepseek`（`dsh`） |
| `HARNESS_MODEL` / `HARNESS_EFFORT` | 留空 | 传给 Harness 的模型 slug 与推理强度 |
| `TRANSLATE_PROVIDER` / `TRANSLATE_MODEL` | `deepseek` / `deepseek-v4-pro` | 直连 API 翻译模型 |
| `SPLIT_ENABLED` | `1` | 整句翻译后独立 split 请求语义分段，`0` 保留整句 |
| `GLOSSARY_PROVIDER` / `GLOSSARY_MODEL` | 留空 | 术语库模型（留空复用翻译配置） |
| `PROOFREAD` | 模板 `0` | 翻译流程中的纯译文校对开关；不控制独立 `proofread` 子命令；既有配置不覆盖 |
| `PROOFREAD_PROVIDER` / `PROOFREAD_MODEL` | 留空 | 校对模型（留空复用翻译配置） |
| `EMBEDDING_ENABLED` / `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | `0` / `openai` / `text-embedding-3-small` | 本地 Chroma 向量检索开关与模型 |
| `PIPELINE_SKIP_BURN` | `1` | `1` 跳过硬压，`0` 自动硬压（`pipeline` 和 `batch` 共用） |
| `BURN_OVCOPTS` / `BURN_RES` | `source-bitrate` / 留空 | ffmpeg 硬压码率/质量与分辨率（固定 `ffmpeg` + H.265 优先 `hevc_nvenc`/回退 `libx265` + `libopus`） |
| `LOG_LEVEL` | `INFO` | 控制台和日志文件统一阈值（`TRACE`/`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`） |
| `*_API_KEY` | 占位符 | `OPENROUTER_API_KEY`、`OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`GEMINI_API_KEY`、`TAVILY_API_KEY` |

### 高级可选参数（不在 `.env.example` 中展示，按需手动添加到 `.env`）

| 配置 | 内置默认值 | 作用 |
|---|---|---|
| `FFMPEG_PATH` / `YTDLP_PATH` / `AGY_PATH` / `CODEX_PATH` / `DSH_PATH` | 系统 `PATH` | 显式覆盖可执行文件路径（跨平台单名，不再拆 `_WIN`/`_LINUX`） |
| `DSH_PERMISSION_MODE` | `workspace-write` | DeepSeek Harness 权限预设：`workspace-write`（默认；Windows 下自动为隔离 `job_dir` 补齐当前用户完全控制 ACE）或 `danger-full-access`（仅非 NTFS / 无法启用 ACL 沙箱时显式开启） |
| `CODEX_SANDBOX_MODE` | `workspace-write` | OpenAI Codex 沙箱预设：`workspace-write`（默认；保留用户 `~/.codex/config.toml` 的 `[windows] sandbox` 与默认模型设置，并在工作区写模式下开启联网）或 `danger-full-access`（仅当工作目录位于 Windows 个人配置目录受限路径、非 NTFS 卷或受限容器时显式开启） |
| `WHISPER_ALIGN_MODEL` | 留空（按语言自动） | 自定义 WhisperX 对齐模型（如 `facebook/mms-1b-fl102`） |
| `ASR_MODEL` / `ASR_DEVICE` | 留空 | 跨引擎统一模型与设备覆盖（`ASR_MODEL` 优先于各引擎专用模型；`ASR_DEVICE` 优先于 `WHISPER_DEVICE`） |
| `PARAKEET_MODEL` / `PARAKEET_QUANTIZATION` | `nemo-parakeet-tdt-0.6b-v3` / 留空 | Parakeet `onnx-asr` 模型（自动映射 `nvidia/parakeet-tdt-0.6b-v3`）与可选量化（如 `int8`） |
| `QWEN_ASR_MODEL` | `Qwen/Qwen3-ASR-1.7B` | Qwen3-ASR 模型 ID（如 `Qwen/Qwen3-ASR-0.6B` / `Qwen/Qwen3-ASR-1.7B`） |
| `QWEN_ASR_ALIGNER_MODEL` | 留空（不加载） | 可选本地 Qwen3 强制对齐模型（如 `Qwen/Qwen3-ForcedAligner-0.6B`），用于输出词级时间戳（兼容 `MFA_ENABLED=0` 或非英语） |
| `QWEN_ASR_BASE_URL` / `QWEN_ASR_API_KEY` / `QWEN_ASR_TIMEOUT` | 留空 / 留空 / `300` | 外部兼容 OpenAI/vLLM 的 `/audio/transcriptions` 端点地址、可选 Bearer 密钥与单窗口超时秒数（配置 `QWEN_ASR_BASE_URL` 时走 HTTP 推理，无需本地安装 `qwen-asr`） |
| `ASR_WINDOW_TARGET_SECONDS` / `ASR_WINDOW_MAX_SECONDS` | `25` / `45` | Parakeet / Qwen-ASR 长音频停顿切分目标与上限秒数（上限 ≤ 55s，确保满足 MFA 60s 窗口约束） |
| `TORCH_BACKEND` | `auto` | `setup` 安装及设备回退后端（`auto` / `cuda128` / `cpu`） |
| `TRANSLATE_BATCH_SIZE` | `20` | 每次整句翻译请求的句段数（须为正整数） |
| `PROOFREAD_BATCH_SIZE` | `TRANSLATE_BATCH_SIZE // 2`（默认 `10`） | 按 event 数量预算组织校对完整句（须为正整数） |
| `PROOFREAD_RETRIEVAL_TOP_K` | `1` | 校对阶段每条字幕的 RAG 检索片段数 |
| `HARNESS_TIMEOUT` | `1800` | 单视频 Harness 会话总超时秒数（须为正整数） |
| `HARNESS_SENTENCE_PART_SIZE` | `100` | 本地 `pySBD` 冻结待译句段的分片大小（须为正整数） |
| `HARNESS_MAX_CONCURRENCY` | `1` | `batch` 并发运行 Harness 上限（须为正整数） |
| `SCENE_THRESHOLD` / `SCENE_MIN_INTERVAL_FRAMES` | `0.15` / `2` | 只读场景检测阈值（`0..1` 有限数）与最小间隔帧数（非负整数） |
| `EMBEDDING_CHROMA_DIR` | `<项目目录>/chroma_db` | 自定义本地 Chroma 持久化目录 |
| `EMBEDDING_TOP_K` / `EMBEDDING_CHUNK_CHARS` | `6` / `800` | Embedding 检索条数与文本切分块长度 |
| `TAVILY_MAX_RESULTS` / `TAVILY_MAX_QUERIES` | `20` / `15` | 直连 API glossary 联网搜索结果上限与查询预算（`0` 禁用 Tavily） |
| `PIPELINE_SKIP_DOWNLOAD` / `PIPELINE_SKIP_WHISPER` / `PIPELINE_SKIP_SCENE_DETECTION` / `PIPELINE_SKIP_KNOWLEDGE` / `PIPELINE_SKIP_TRANSLATE` | `0` | 流水线细粒度阶段跳过（`batch` 不允许跳过 `DOWNLOAD`/`WHISPER`） |
| `DRY_RUN` | `0` | 设 `1` 时 `pipeline`/`batch`/`burn` 仅打印计划/命令而不实际执行 |

`TRANSLATE_BATCH_SIZE`、`PROOFREAD_BATCH_SIZE`、`HARNESS_TIMEOUT`、`HARNESS_SENTENCE_PART_SIZE`、`HARNESS_MAX_CONCURRENCY` 须为正整数；`SCENE_MIN_INTERVAL_FRAMES` 不得为负；`SCENE_THRESHOLD` 必须是 `0..1` 之间的有限数。无效数值在执行媒体或模型阶段前报错，不静默截断或接受 NaN。

### 已彻底移除的无效/过时参数

以下参数在当前版本中已无有效场景，已从代码、脚本与模板中彻底删除：
- `PYTHON_PATH_WIN` / `PYTHON_PATH_LINUX`、`WHISPERX_PATH_WIN` / `WHISPERX_PATH_LINUX`（统一由项目 `.venv` 或 `PATH` 解析）
- 双系统后缀 `FFMPEG_PATH_WIN/LINUX`、`YTDLP_PATH_WIN/LINUX`、`AGY_PATH_WIN/LINUX`、`CODEX_PATH_WIN/LINUX`、`DSH_PATH_WIN/LINUX`（统一为单名 `FFMPEG_PATH` / `YTDLP_PATH` / `AGY_PATH` / `CODEX_PATH` / `DSH_PATH`）
- `BURN_BACKEND`、`MPV_PATH_WIN/LINUX`、`BURN_OVC`、`BURN_OAC`、`BURN_EXTRA_ARGS_JSON`（硬压已固化为 `ffmpeg + H.265 [hevc_nvenc/libx265] + Opus [libopus]`）
- `EMBEDDING_STORE`（仅支持 `chroma`）、`OLLAMA_API_KEY`（本地 `llama` 默认内置 `"ollama"`）
- `FORCE_REBUILD`（显式 `translate` / `--only-glossary` 已默认重建）、`GLOSSARY_REUSE`（改为 `batch` 内部参数传递）

`.env` 是常规配置入口，进程环境仍按原有优先级覆盖。已有本地值不被 setup/init 覆盖，缺失键由 setup 补齐；包内 examples/.env.example 是唯一示例源。修改配置不要删除字幕或 ASR 缓存；模型/prompt 或输入身份变化才失效相应产物，日志设置不参与语义身份。

## 内部阶段调用

模型元数据不是 .env 配置。在 providers.json 的对应 provider 下可选填写：

```json
{
  "model_info": [
    {"id": "my-deployed-model", "context_length": 65536},
    {"id": "another-model", "context_length": null}
  ]
}
```

列表缺省/为空或 context_length 缺省/null 时自动查询；正整数用于覆盖当前部署窗口，按实际请求模型 ID 精确匹配，重复 ID/非法窗口报错。各 provider 相互独立，model_info 不是模型白名单，也不改变 default_model 或模型选择优先级。
正常使用无需填写列表。程序先读 model_info，缺失时仅匿名查询 [OpenRouter 公开目录](https://openrouter.ai/api/v1/models?output_modalities=all)，不调用 provider /models；可直接在该目录查看 id/context_length。仅公开目录查窗口时忽略 vendor 前缀；版本和变体仍精确匹配，候选窗口不一致则回退。实际发送的模型 ID 不改写，不会自动开通模型或提供 API key。用户仍需 BYOK，不新增 models 命令。只为已成功调用的模型缓存窗口和来源，按实际请求 ID 写入配置根 providers.json 对应的 provider/model_info。填写 .env 或 default_model 不会触发扫描；只查窗口或命中阶段缓存不写回。已有有效项不被覆盖。自动条目换端点失效，可删除该项或其 context_length 后重启刷新。完整格式见包内 providers.example.json。

pipeline/batch 不再拼接已删除的开关 argv，而将任务配置快照通过私有 stage_overrides 映射传给 translate。batch 仍按原 admission/取消/原子 publish 规则调度；阶段内 skip/reuse 只是协调器决定，不对用户暴露另一个开关通道，不通过全局临时改环境反复切换任务状态。
显式 translate 的重新翻译策略由 CLI 分派内部传递，不会附带强制重建 glossary/采用稿或清除声学缓存。

本变更涉及 D2/D3/D6/D7 的入口、阶段协议、配置和缓存边界，需实现 PR 评审。only 模式、配置根、输出根、generation 与模型安装策略不变；不修改外部维护的 prompt example 文案。
