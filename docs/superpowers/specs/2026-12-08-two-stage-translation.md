# 翻译与断句两阶段设计

状态：当前实现。涉及 D2/D3/D6/D7 的 LLM 阶段、缓存身份和失败回退，需 PR 评审。

## 问题

v2.1 把整句翻译和字幕断句放进同一次请求，带来两个直接问题：

- 模型同时承担翻译、语义分段和双语片段生成；片段质量没有本地校验，整句译文却只能作为回退来源。
- 单次 prompt 同时包含风格、完整 glossary、简介、RAG、JSON 规则和联合断句协议；response 还要返回整句和全部片段，输入输出都变大，长批更容易截断或漏项。

断句风格其实已有外置 `split_prompt.md`，但代码把它闲置，改在 `bilingual_translation.py` 里硬编码联合协议。

## 决策

translate 改为两个有界阶段：

```text
source sentence
  -> translation request: id + source + retrieved_context
  -> whole target translation
  -> split request: id + source + whole translation
  -> source_parts / target_parts
  -> local source range + word boundary projection
```

### 翻译阶段

- 使用原共享 ChatSession、温度 0.3、最多三次尝试和 3/6 秒退避。
- system 仍包含风格、简介、完整 glossary、RAG 规则、JSON 规则；user 项仍为 id、源文、retrieved_context。
- 只接受 `{"items":[{"id":<id>,"<target>":<整句译文>}]}`；不要求 split_events。
- 翻译身份 `translation-whole-sentences-v3` 只绑定源文、RAG、prompt、模型、语言和 generation；切换 `SPLIT_ENABLED` 不重译。
- 翻译成功后才清空旧 split 事件和旧分割身份，失败/取消不修改句段。

### 断句阶段

- 风格 prompt 来自 `load_prompt("split_prompt", SPLIT_PROMPT_FALLBACK)`；本地 `split_prompt.md`、包内 example 和 fallback 保持一致。
- 只接收 id、源文、整句译文；不加载 glossary、简介或 RAG，避免重复大 prompt。
- 代码级协议只定义 schema 和硬约束：`source_parts` 必须是源文的连续原文，`target_parts` 一一对应且非空；短句可保持一段。
- 本地用现有 `source_ranges` 生成字符范围；非 MFA 路径再映射词边界，MFA 路径保持 pending，由后置 MFA 定时。
- 分割身份 `subtitle-split-v3` 绑定源文、整句译文、prompt、模型、语言、generation；翻译不变时可只重分割。
- 失败/无法定位时生成一个整句 `fallback` 事件，保留整句译文；清除 `event_plan_key`，下次继续重试，不把失败当成功缓存。
- `SPLIT_ENABLED=0` 不调用 split，直接生成整句 `unsplit` 事件。

## 提示词与 fallback

- `SPLIT_PROMPT_FALLBACK` 与 `core/subtitle_translation/examples/split_prompt.example.md` 文本一致；测试逐字比较。
- 本地 `split_prompt.md` 可编辑；缺失时依次使用包内 example 和 fallback。
- 翻译协议只要求整句译文，不再重复断句风格；split 协议只要求片段数组，不重复 glossary/翻译规则。

## 缓存与发布

- 旧 `semantic-bilingual-events-*` 身份不再命中，首次运行重译并重新分割。
- 翻译检查点可以只有整句译文、没有事件；`windowed_mfa.load_text_checkpoint` 接受该中间态，split 稍后补齐。
- split 回退不写 `event_plan_key`；正常 split 才写，保证下次只重试失败项。
- 显式 `subtitle-translation translate` 仍清空旧译文/事件并重建两阶段；pipeline/batch 内部续跑按上述身份复用。
- MFA、batch generation、锁、原子发布和 proofread 协议不变；proofread 仍在 timing 完成后只改目标文本。

## 验证

- 全量 `python -m unittest discover -s tests`：547 项运行，542 通过、5 项平台跳过（Windows 不含 POSIX 文件模式用例）。
- 覆盖翻译/分割两次请求、翻译缓存、分割缓存、空目标缓存失效（文本缓存与 MFA 定时缓存）、glossary fallback 不缓存、场景检测 ffmpeg 非零退出/失败不写空缓存、场景 fps/工具路径变化使缓存失效、非法 fps/failed ffprobe 回退 24、场景/章节使用配置的 ffmpeg 与同目录 ffprobe、env API key 不重新读 .env、同/跨 provider 的 proofread/glossary key、模型身份不含 API key、导出前空文本/非法时间拒绝、坏模板不留下新 SRT、标准导出只校验一次、直接写 ASS 仍校验、场景 sidecar 缓存一致性、原子写入保留已有文件模式、分割回退不缓存、无 split 模式、RAG 只进翻译、共享会话、MFA pending 事件、外置 split prompt 和 fallback 与 example 一致。
- 真实 LLM 翻译质量仍不由 mock 测试保证；见[前置数据流评审](2026-12-08-upstream-data-flow-review.md)。
