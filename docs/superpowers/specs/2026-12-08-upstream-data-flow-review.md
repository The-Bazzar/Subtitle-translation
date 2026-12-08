# 前置数据流结构评审

状态：评审记录，未改上游代码。范围是 `_run_translate_command` 到两阶段 translate 之前的输入链。

## 当前结构

```text
WhisperX JSON (raw segments + words)
  -> [MFA only] glossary -> source_review -> adopted text -> pySBD sentences
  -> [MFA only] windowed MFA text checkpoint
  -> translate (whole sentence) -> split -> [MFA] timing / [non-MFA] ASR word projection
  -> optional target proofread -> ASS
```

非 MFA 路径直接翻译原始 WhisperX 分段；MFA 路径先把原始文本交给 glossary/source_review 改写成采用稿，再由 pySBD 重新切成完整句。两条路径的翻译单元和文本来源不同。

## 结论

整体方向（先文本、后时间）是对的，但当前结构还不合理：**时间源的选择改变了文本管线和翻译单元**，而时间本应只是最后的投影。

## 具体问题

1. **MFA 开/关改变翻译输入**
   MFA 路径用 `source_review` 的采用稿和 pySBD 句子；非 MFA 用原始 ASR 分段。同一视频仅切换 `MFA_ENABLED` 就会改变文本、断句和翻译上下文，无法做干净的 A/B，也无法判断差异来自翻译还是时间。

2. **翻译单元被时间模式决定**
   MFA 的 pySBD 句子通常比 WhisperX 分段更完整；非 MFA 直接翻译可能截在半句的分段。理想结构应先按源文/词轴建立与时间无关的句子计划，再让 MFA 或 ASR 词轴投影到同一事件计划，而不是让 MFA 额外负责切句。

3. **source_review 在翻译前静默改写原文**
   `text_source` 用采用稿建待翻译句段，翻译请求不再包含原始 ASR 文本。`_validate_local_edit` 只限制改动词数（readability 2、context 4）和不搬词，不能判断改得是否符合音频；一个同音词错改也能通过，随后被翻译并缓存。MFA 还会把这段已改文字拿去对齐，错改可能同时影响文本和词轴。

4. **场景检测在非 MFA 翻译前执行**
   `load_or_create_beautified` 在翻译前调用 `detect_project_scenes`，但场景 sidecar 目前不参与导出。它让昂贵的 ffmpeg 扫描挡在付费 LLM 阶段之前，且失败/跳过只影响 sidecar；应移到翻译后或只在 `--only-scenes` 执行。

5. **RAG 索引包含模型生成的译文**
   `build_translation_memory_chunks` 把 `SOURCE/TARGET` 事件写入 Chroma，后续翻译会检索到旧目标译文并用于“一致性”。一次早期误译可能被后续批次或下次运行放大；检索源应优先术语、源文和证据，目标译文只能作为显式翻译记忆。

6. **上游失败仍会被缓存**
   glossary 生成失败会写一个只有元信息的 `glossary.md`，之后被 `build_glossary` 当成有效缓存；source_review 的 fallback 项也会发布成正式 review。一次网络/JSON 失败会长期降低后续翻译质量。split 阶段已在本次改动中改为失败不缓存分割身份，上游还没改。

7. **重建开关语义不一致**
   `FORCE_REBUILD` 在 MFA 路径会强制 source_review，但 glossary 仍只在 `--only-glossary` 时重建；普通 pipeline 也不会重建。用户以为打开 `FORCE_REBUILD` 能恢复坏术语库，实际不能。

## 建议目标结构

```text
WhisperX JSON (immutable)
  -> sentence plan (timing-independent; stable IDs/ranges)
  -> glossary / source_review (annotations/hints, not a silent replacement)
  -> translate whole sentences
  -> split subtitle events
  -> timing projection: ASR words or windowed MFA
  -> optional target proofread
  -> ASS
```

原则：

- 文本计划先于时间；`MFA_ENABLED` 只决定投影器，不改变句子和文本。
- 原始 ASR 文本始终是主文本；采用稿作为并列的 reviewed 文本/hint 传给翻译，至少让模型能同时看到两者。
- glossary/source_review 的 fallback 不写正式缓存；坏结果可重试。
- RAG 默认只索引源文、术语和证据；目标译文记忆需显式开关并绑定校对状态。
- 场景检测移出翻译关键路径，按需执行。
- 用一个明确的 rebuild 入口一致地重建 glossary + source_review，或继续只保留 `--only-glossary` 但停止 `FORCE_REBUILD` 的误导。

## 不在本次改动内

两阶段 translate 已完成；上游结构（句子计划、source_review 输入、场景顺序、RAG 源）需要单独变更。建议先用同一 5–10 分钟片段做三组对照：`MFA_ENABLED=1`、`MFA_ENABLED=0`、`MFA_ENABLED=0` 但使用同一采用稿/句子计划，确认差异来自文本还是时间，再决定改哪一层。
