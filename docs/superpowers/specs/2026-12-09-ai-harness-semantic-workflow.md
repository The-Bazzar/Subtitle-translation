# 基于 AI Harness 的端到端语义子工作流设计规格（首期：Google Antigravity `agy`）

状态：设计规格（待实现）。涉及 D2/D7 的远端语义执行通道扩展，实现 PR 需附 Design Change Report 并经评审。

## 1. 背景与目标

当前 `core/translate_srt.py` 面向无状态裸 LLM API，在本地实现了 Tavily 搜索编排、Chroma 本地 RAG、分批 `ChatSession` 压缩以及分阶段协议胶水。

本规格将远端语义处理域（联网术语调研、`source_review` 局部审阅、整句翻译、字幕断句、简介与章节翻译）抽象为**端到端语义编译任务**，委派给成熟 AI Harness（首期为 Google Antigravity CLI `agy`，后续统一适配 OpenAI Codex `codex` 与 DeepSeek Harness `dsh`），同时通过**隔离沙盒 + 两个本地确定性门禁工具**保证跨厂商与长视频一致性，回收产物后无损回流现有 `windowed_mfa.finish_timing()` 与下游导出/硬压流程。

## 2. 真机预研结论（Antigravity `agy 1.5.27`）

- **认证与选型**：`google-antigravity` Python SDK 不支持个人订阅套餐（仅支持 `GEMINI_API_KEY` / Vertex AI ADC）；`agy` CLI 支持 Google OAuth 复用个人套餐额度并在无头模式（`agy -p`）下调用缓存凭据。三家厂商统一采用 Headless CLI，架构对称且不向项目 `.venv` 引入外部 SDK 依赖。
- **二进制探测**：依次检查 `.env` 配置的 `AGY_PATH_WIN` / `AGY_PATH_LINUX`、`PATH`（`shutil.which("agy")`），Windows 额外探测 `%LOCALAPPDATA%\agy\bin\agy.exe`。
- **Preflight 探活**：`agy usage` 零额度消耗，可用于语义阶段前校验登录态；失败直接报错，不静默回退到直连 API。
- **原生联网**：无头 `agy -p` 原生支持 `search_web`，无需本地 Tavily。
- **细粒度临时权限**：`--mode auto` 在个人账号下不可用，默认 `request-review` 会在无头模式自动拒绝未放行的写文件与命令调用；通过 `--settings <temp.json>` 可仅对本次会话生效、不改写用户全局 `settings.json`，精准放行 `out/**` 写入与两个本地确定性校验命令，无需 `--dangerously-skip-permissions`。
- **流式协议、实时展示与防伪造**：`--output-format stream-json` 由托管进程逐行流式读取（同时原样归档至沙盒 `agy_stream_*.jsonl` 并生成完整回放 `trace_*.md`）。实时向统一 Loguru `harness` 阶段输出：`INFO` 级别展示会话启动 `[Start]`、步骤计划 `[Plan]`、单行摘要后的思考 `[Think]`（长思考折叠截断为单行摘要，完整原文保留在沙盒 `trace_*.md`）、模型阶段回复 `[Reply]`、联网搜索 `[Search]`、`out/` 文件写入 `[Write]`、双门禁结构化结果 `[Gate]`（失败自动升 `WARNING`）与结束汇总 `[Done]`；低层读取工具（`read_file`/`grep_search` 等）与单步 token 明细归入 `DEBUG`。退出码 `0` 不代表交付通过，必须检查 `denied_actions` 并由本地主进程无条件复验产物；支持 `--resume <conversation_id>` 定向续修。

## 3. 核心架构：过程放权 + 本地双确定性门禁

### 3.1 职责边界

- **Harness 自主负责**：通读完整听录稿、联网查证背景/专有名词/ASR 错词、撰写 `glossary.md`、产出 `source_review` 局部编辑建议、自主规划分片/子代理（必须透传 `input/prompts/*` 与 `out/glossary.md`）按目标语自然语序完成整句翻译与字幕断句、在终审前依据 `input/prompts/proofread_prompt.md` 执行 Phase 2.5 纯译文通读润色（冻结 `source_parts` 不改源文）、顺手翻译标题/简介/标签/章节、并根据校验报错自修至通过。
- **本地 Python 确定性负责**：原始 WhisperX JSON 与原片 `ffprobe` 章节读取、只读任务沙盒构建、`source_review` 局部词改校验（英文 `readability <= 2` / `context <= 4` / 禁移词）、`pySBD` 确定性分句与 `source_map` 溯源、冻结句段分片、`source_ranges` 原文连续覆盖校验、稳定 24 位事件 ID 生成、`pending` 检查点写入、以及下游 `windowed_mfa.finish_timing()` -> 只读场景检测 -> 可选纯译文校对 -> ASS/SRT 导出 -> burn。

### 3.2 隔离沙盒目录协议

位于 `<video_dir>/.asr_work/harness_jobs/<job_sha256>/<run_uuid>/`（音视频、原 WhisperX JSON、`.env`、`providers.json` 与其他项目目录均不挂载进沙盒）：

```text
<job_dir>/
├── TASK.md                        # 目标导向说明、交付 Schema 与两个校验命令用法
├── agy_settings.json              # 临时会话权限白名单（仅 --settings 传入）
├── input/                         # 只读快照（启动前记录 SHA-256，回收时复验）
│   ├── raw_asr.json               # [{"id": 1, "text": "..."}]（不含时间戳）
│   ├── metadata.json              # {title, url, description, tags, chapters: [{id, title}]}
│   └── prompts/                   # 原样只读拷贝外置 *_prompt.md（遵守 D11）
│       ├── glossary_prompt.md
│       ├── translate_prompt.md
│       ├── split_prompt.md
│       └── proofread_prompt.md
├── work/                          # 仅由本地 commit-review 写入
│   ├── review_state.json          # 规范化 source_review 载荷
│   └── sentences_part_001.json    # 本地 pySBD 确定性冻结待译分片
└── out/                           # 唯一放行给 Harness 写入的目录
    ├── glossary.md
    ├── source_review.json         # 支持稀疏 {"edits": [...]} 或全量 {"items": [...]}
    ├── subtitles_part_001.json    # 与 work/sentences_part_001.json 一一对应
    └── metadata.json              # {"title", "description", "tags", "chapters": [{"id","title"}]}
```

### 3.3 内部双门禁工具

通过 `python -m subtitle_translation _harness-tool <subcommand> --job-dir <job_dir>` 暴露：

1. **`commit-review`**：
   - 核验 `input/` SHA-256 未被篡改；
   - 校验 `out/glossary.md` 非空且不含 `GLOSSARY_FALLBACK_MARKER`；
   - 展开 `out/source_review.json`（支持稀疏 `edits` 缺省视为 `keep/candidate`）并逐项执行 `source_review.validate_review`；
   - 若失败返回非零退出码及精确 JSON `errors[]` 供 Harness 就地修正；
   - 通过后：在 `MFA_ENABLED=1` 路径下调用 `windowed_mfa.text_source()` 执行本地 `pySBD` 分句（`MFA_ENABLED=0` 直接冻结原 ASR 句段），按 `HARNESS_SENTENCE_PART_SIZE`（默认 `100`）切分写出 `work/sentences_part_*.json` 与 `work/review_state.json`。
2. **`verify-bundle`**：
   - 核验 `work/review_state.json` 与当前 `out/glossary.md`、`out/source_review.json` 仍一致；
   - 核验全部 `out/subtitles_part_*.json` 完整覆盖所有冻结句段 `id`（无缺失/重复/多余），目标译文清理前缀后非空；
   - `SPLIT_ENABLED=1` 时调用 `bilingual_translation.source_ranges()` 核验 `source_parts` 严丝合缝覆盖冻结源文且不劈词、`target_parts` 等长非空（`MFA_ENABLED=0` 额外检查切点落在 `source_word_boundaries`），并附轻量占位符/漏译哨兵；
   - 核验 `out/metadata.json`（存在元数据或章节时）字段类型与章节 ID 映射；
   - 通过返回 `{"ok": true, "sentences": N, "events": M}`，否则返回精确 `errors[]`。

### 3.4 退出后的主进程复验与 MFA 回流

Harness 退出后，本地主进程独立重跑 `input/` 哈希校验与完整终审：
1. 若存在未通过项且获取到了 `conversation_id`，允许通过 `--resume <conversation_id>` 发起最多 1–2 次有界续修（受 `admission_guard` 约束）；
2. 终审通过后：补齐本地元信息发布 `glossary.md`、发布不可变 `source_review` 快照、生成稳定 24 位事件 ID 与 segment-local `source_range` 写入 `.asr_work/text_events/<identity>/translated.json`（`timing_status="pending"`）；
3. 直接进入既有 `windowed_mfa.finish_timing()` -> 只读场景检测 -> 可选纯译文 `proofread` -> `.beautified.json` & `.timed.json` -> 先 ASS 后 SRT 导出 -> 写出目标 `.description`（带原片章节时间） -> 可选 burn。

## 4. 模块划分与配置契约

### 4.1 模块布局（`core/subtitle_translation/harness/`）

- `adapter.py`：`HarnessAdapter` Protocol、`HarnessRuntimeInfo`、`HarnessRunResult`、子进程环境凭据净化（移除其他厂商 API Key）。
- `bundle.py`：隔离工作区生成、`TASK.md` 渲染、`input/` 清单哈希与长句分片写出。
- `arbiter.py`：`commit-review` / `verify-bundle` 实现、最终不可信复验、快照与 `pending` 检查点导入、元数据写入。
- `runner.py`：顶层编排、有界续修、`admission_guard` 与 `project_logging` 集成。
- `antigravity.py`：`AntigravityAdapter`（`agy` 探测、`agy usage` preflight、临时 `--settings`、`stream-json` 解析、`--resume`）。
- `codex.py`：`CodexAdapter`（`codex` 探测、`codex login status` / `OPENAI_API_KEY` preflight、`codex exec --sandbox workspace-write --json` + `stdin` 传参、`codex exec resume` 续修与实时 JSONL 流映射）。
- `deepseek.py`：`DeepSeekHarnessAdapter`（`dsh` 探测、`DEEPSEEK_API_KEY` / `~/.dsh` preflight、`dsh --profile headless --help` 能力探测、`--permission-mode workspace-write` + 可选 `agent-default-model` `--patch`、首次运行省略 `--session-id` / 续修传入已持久化 `sessionId`、`--json` 与 `stderr` `dsh: reasoning:` 双流映射）。

### 4.2 `.env` 配置项（不新增 CLI 开关）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `SEMANTIC_BACKEND` | `api` | `api`（默认保持现有行为）或 `harness` |
| `HARNESS_PROVIDER` | `antigravity` | `antigravity`、`codex` 或 `deepseek` |
| `HARNESS_MODEL` | *(空)* | 传给 Harness 的模型 slug，留空用默认模型 |
| `HARNESS_EFFORT` | *(空)* | 推理强度（`low`/`medium`/`high`/`xhigh`） |
| `HARNESS_TIMEOUT` | `1800` | 单视频总超时（秒），超时按 `process.py` 强杀进程树返回 `124` |
| `HARNESS_SENTENCE_PART_SIZE` | `100` | `commit-review` 待译分片句数上限 |
| `HARNESS_MAX_CONCURRENCY` | `1` | Batch 中 Harness 最大并发数，避免触发账号限流 |
| `AGY_PATH_*` / `CODEX_PATH_*` / `DSH_PATH_*` | *(空)* | 显式覆盖 `agy`、`codex`、`dsh` 可执行路径（`_WIN` / `_LINUX`） |

### 4.3 缓存、Batch 与 D1–D12 合规

- **缓存隔离**：Harness 产物使用独立身份版本（`harness-whole-v1` / `harness-split-v1`），绑定 `adapter.identity()`（厂商/模型/effort/协议版本，不含凭据）与外置 prompt 内容，不与 `api` 缓存混用；声学 MFA 缓存与场景 sidecar 正常复用。
- **Batch 与取消**：所有 Harness 子进程经 `process.run_command` 托管（独立进程组 + `_active_processes`），无缝兼容两次 Ctrl+C 强杀与 `admission_guard`；嵌套在现有 postprocess CPU/IO 份额内并叠加 `HARNESS_MAX_CONCURRENCY` 信号量，不触碰 NVENC 4 路池或 WhisperX 互斥锁。
- **Design Change 范围**：扩展 D2/D7 的远端语义执行通道；保留 D1/D3/D4/D5/D6/D8/D9/D10/D11/D12（不修改任何 `*_prompt.example.md`，严格不静默回退）。

## 5. 实施与验证计划

1. **Step 1**：实现 `harness/{adapter,bundle,arbiter}.py` 与 `cli.py` 内部 `_harness-tool`（`commit-review` / `verify-bundle`）+ 单元测试。
2. **Step 2**：实现 `harness/{antigravity,runner}.py`（`stream-json`、`--settings`、`--resume`、凭据隔离与进程树回收）+ mock 测试。
3. **Step 3**：接入 `translate_srt.py`、`pipeline.py`、`batch_runtime.py`、`batch_scheduler.py`、`.env.example`、`scripts/setup.{ps1,sh}` 与文档同步，全量运行 `unittest discover -s tests`。
4. **Step 4**：在真实英文视频上用 `SEMANTIC_BACKEND=harness` + `HARNESS_PROVIDER=antigravity` 跑通完整 `agy -> windowed_mfa -> ASS/SRT` 端到端验证。
