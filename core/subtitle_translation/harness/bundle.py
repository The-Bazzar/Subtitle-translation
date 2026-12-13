"""Isolated sandbox bundle creation and read-only input integrity checks."""

from __future__ import annotations

import shutil
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..artifacts import atomic_write_json, atomic_write_text, file_sha256, json_sha256, read_json_object, text_sha256
from ..chapters import Chapter
from ..source_review import SourceUnit, validate_units


BUNDLE_SCHEMA = 1
JOB_MANIFEST_NAME = "job_manifest.json"
DEFAULT_SENTENCE_PART_SIZE = 100


def _normalized_relpath(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def collect_input_digests(job_dir: Path) -> dict[str, str]:
    input_root = job_dir / "input"
    if not input_root.is_dir():
        raise ValueError("harness job input directory is missing")
    digests: dict[str, str] = {}
    for file_path in sorted(p for p in input_root.rglob("*") if p.is_file()):
        digests[_normalized_relpath(input_root, file_path)] = file_sha256(file_path)
    return digests


def verify_input_integrity(job_dir: Path) -> dict[str, Any]:
    manifest = read_json_object(job_dir / JOB_MANIFEST_NAME)
    if manifest.get("schema_version") != BUNDLE_SCHEMA:
        raise ValueError("unsupported harness job manifest schema")
    expected = manifest.get("input_digests")
    if not isinstance(expected, dict) or not expected:
        raise ValueError("harness job manifest missing input digests")
    actual = collect_input_digests(job_dir)
    if actual != expected:
        raise ValueError("harness job read-only input files were modified")
    return manifest


def render_task_markdown(
    *,
    job_dir: Path,
    python_executable: str,
    source_lang_code: str,
    target_lang_code: str,
    source_lang_name: str,
    target_lang_name: str,
    mfa_enabled: bool,
    split_enabled: bool,
    skip_knowledge: bool,
    has_metadata: bool,
    unit_count: int,
    has_proofread_prompt: bool = False,
) -> str:
    py_call = f'& "{python_executable}"' if sys.platform.startswith("win") else f'"{python_executable}"'
    commit_cmd = f'{py_call} -m subtitle_translation _harness-tool commit-review --job-dir "{job_dir}"'
    verify_cmd = f'{py_call} -m subtitle_translation _harness-tool verify-bundle --job-dir "{job_dir}"'
    if skip_knowledge:
        phase_one = (
            "## Phase 1: Frozen Sentences Already Prepared\n"
            "- Knowledge/source review is skipped for this run. `work/sentences_part_*.json` is already generated.\n"
            "- Proceed directly to Phase 2.\n"
        )
    else:
        review_note = (
            "For English source text, local edits are strictly validated: `readability` allows at most 2 word-level edits, "
            "`context` allows at most 4 word-level edits, and moving existing words is forbidden. Keep speaker sentence "
            "structure and clause order verbatim; when unsure, leave the unit unchanged."
            if source_lang_code == "en"
            else "Make only minimal, high-confidence ASR corrections while preserving sentence structure and clause order."
        )
        phase_one = f"""## Phase 1: Research, Glossary, and Source Review
1. Read `input/raw_asr.json` ({unit_count} ASR units), `input/metadata.json`, and `input/prompts/glossary_prompt.md`.
2. Use your web search tools as needed to verify real names, titles, domain terminology, quotes, and likely ASR homophone errors.
3. Write `out/glossary.md` in {target_lang_name} following `input/prompts/glossary_prompt.md`.
4. Write `out/source_review.json` using the sparse edit format (any unit ID omitted is kept verbatim as `keep`/`candidate`):
   ```json
   {{
     "edits": [
       {{
         "id": 12,
         "{source_lang_code}": "corrected full text of unit 12",
         "basis": "context",
         "reason": "short concrete rationale"
       }}
     ]
   }}
   ```
   - `basis` must be `"context"` or `"readability"`.
   - {review_note}
   - If no ASR unit needs editing, write `{{"edits": []}}`.
5. Run the deterministic review gate command:
   ```
   {commit_cmd}
   ```
   - If it returns `"ok": false`, fix the reported entries in `out/glossary.md` or `out/source_review.json` and re-run until `"ok": true`.
   - Once `"ok": true`, the tool writes frozen sentence chunks into `work/sentences_part_001.json`, `work/sentences_part_002.json`, etc.
"""

    if split_enabled:
        subtitle_item_schema = f"""```json
{{
  "items": [
    {{
      "id": 1,
      "{target_lang_code}": "natural complete {target_lang_name} translation of the whole sentence",
      "source_parts": ["exact contiguous span 1", "exact contiguous span 2"],
      "target_parts": ["matching {target_lang_name} subtitle 1", "matching {target_lang_name} subtitle 2"]
    }}
  ]
}}
```
- `source_parts` MUST copy exact contiguous spans from each frozen sentence's `"source"` in order, covering every word with no edits, omissions, or word-internal splits.
- `target_parts` MUST have the same length as `source_parts`, contain non-empty natural subtitles, and follow `input/prompts/split_prompt.md`.
- **Natural Target-Language Flow (Anti-Translationese)**: Draft the whole-sentence `{target_lang_code}` translation in natural, idiomatic {target_lang_name} syntax first before aligning `target_parts`. NEVER force stiff {source_lang_name} clause-order inversion or literal word-for-word mirroring into `target_parts` just to align mechanically with `source_parts`. Express each split cue in natural, flowing {target_lang_name} speech matching the speaker's information progression; if splitting a short or tightly inverted clause would break natural {target_lang_name} word order, keep that clause unified as a single element in `source_parts` and `target_parts`.
- Short complete sentences may stay a single element in `source_parts` and `target_parts`."""
    else:
        subtitle_item_schema = f"""```json
{{
  "items": [
    {{
      "id": 1,
      "{target_lang_code}": "natural complete {target_lang_name} translation of the whole sentence"
    }}
  ]
}}
```
- Write natural, idiomatic {target_lang_name} following `input/prompts/translate_prompt.md` rather than stiff literal translationese."""

    metadata_section = (
        f"""4. Translate `input/metadata.json` into `out/metadata.json` using the same glossary and tone:
   ```json
   {{
     "title": "translated title",
     "description": "translated description preserving URLs, handles, and paragraph structure",
     "tags": ["translated tag 1"],
     "chapters": [{{"id": 1, "title": "translated chapter title"}}]
   }}
   ```
   - Preserve every chapter `id` from `input/metadata.json` exactly once; never invent or alter timestamps.
   - If `input/metadata.json` has no chapters, set `"chapters": []`."""
        if has_metadata
        else "4. No metadata translation is required for this run (do not create `out/metadata.json`)."
    )

    alignment_note = (
        "Downstream local windowed MFA will align word and subtitle timing after you finish — never generate timestamps."
        if mfa_enabled
        else "Downstream local ASR word timing projection will assign timestamps after you finish — never generate timestamps."
    )

    subagent_prompts = ["`input/prompts/translate_prompt.md`"]
    if split_enabled:
        subagent_prompts.append("`input/prompts/split_prompt.md`")
    if has_proofread_prompt:
        subagent_prompts.append("`input/prompts/proofread_prompt.md`")
    if len(subagent_prompts) == 1:
        subagent_prompt_list = subagent_prompts[0]
    elif len(subagent_prompts) == 2:
        subagent_prompt_list = f"{subagent_prompts[0]} and {subagent_prompts[1]}"
    else:
        subagent_prompt_list = ", ".join(subagent_prompts[:-1]) + f", and {subagent_prompts[-1]}"
    glossary_clause = (
        " (and `out/glossary.md` if present)"
        if skip_knowledge
        else " together with `out/glossary.md`"
    )

    phase_two_prompts = (
        "`input/prompts/translate_prompt.md` and `input/prompts/split_prompt.md`"
        if split_enabled
        else "`input/prompts/translate_prompt.md`"
    )

    target_read_fields = (
        f"`target_parts` (and `{target_lang_code}`)"
        if split_enabled
        else f"`{target_lang_code}`"
    )
    target_only_rule = (
        f"Never modify `source_parts`, never add, remove, or reorder items, keep `len(target_parts) == len(source_parts)`, "
        f"and keep `{target_lang_code}` consistent with the polished `target_parts`."
        if split_enabled
        else "Never add, remove, or reorder items."
    )
    if has_proofread_prompt:
        polish_prompts = (
            "`input/prompts/translate_prompt.md`, `input/prompts/split_prompt.md`, `input/prompts/proofread_prompt.md`"
            if split_enabled
            else "`input/prompts/translate_prompt.md`, `input/prompts/proofread_prompt.md`"
        )
        phase_polish = f"""## Phase 2.5: Standalone Target-Language Read-Through & Polish (Required)
Before running `verify-bundle`, read `input/prompts/proofread_prompt.md` and perform a dedicated **target-language-only read-through** of every `out/subtitles_part_*.json`:
1. Read {target_read_fields} sequentially as a native {target_lang_name} viewer without relying on {source_lang_name} syntax.
2. Rewrite any line that sounds stiff, inverted, overly literal, or inconsistent in tone, pacing, or punctuation with {polish_prompts}, and `out/glossary.md` (if present), while preserving exact factual meaning, glossary terms, and reveal timing.
3. **Target-Language-Only Stage Contract**: Source text was already frozen in Phase 1 — ignore any legacy source-text editing instructions in `input/prompts/proofread_prompt.md`. {target_only_rule}
"""
    else:
        phase_polish = f"""## Phase 2.5: Standalone Target-Language Read-Through & Polish (Required)
Before running `verify-bundle`, read {target_read_fields} in every `out/subtitles_part_*.json` sequentially in pure {target_lang_name} without relying on {source_lang_name} syntax, and rewrite any stiff, inverted, or overly literal lines while preserving factual accuracy and glossary consistency. {target_only_rule}
"""

    return f"""# Subtitle Translation Semantic Job ({source_lang_name} [{source_lang_code}] -> {target_lang_name} [{target_lang_code}])

You are responsible for the complete semantic translation workflow inside this isolated job workspace.
{alignment_note}

## Workspace Rules (Strictly Enforced)
- `input/` is read-only. Never modify anything in `input/` or `work/`.
- Write your deliverables ONLY inside `out/`.
- Perform natural language translation and subtitle splitting semantically yourself (you may organize work across files or subagents as you see fit, but NEVER write mechanical regex/script translators or naive comma-splitting scripts to substitute for semantic translation/splitting).
- **Subagent Prompt Forwarding Rule**: If you delegate any `work/sentences_part_*.json` to subagents, EVERY subagent MUST read {subagent_prompt_list}{glossary_clause} before writing a single line — never delegate translation, splitting, or polishing without forwarding the full prompt rules.
- Preserve full terminology consistency with `out/glossary.md` across every part and metadata.

{phase_one}
## Phase 2: Translation, Subtitle Splitting, and Metadata
1. Read {phase_two_prompts} (and `out/glossary.md` if present). Treat the prompt files under `input/prompts/` as the single source of truth for style, tone, register, and punctuation.
2. Read every frozen sentence file `work/sentences_part_001.json`, `work/sentences_part_002.json`, ...
3. For each `work/sentences_part_NNN.json`, write the matching `out/subtitles_part_NNN.json`:
{subtitle_item_schema}
{metadata_section}

{phase_polish}
## Phase 3: Final Verification Gate
Run the final verification gate command:
   ```
   {verify_cmd}
   ```
   - If it returns `"ok": false`, fix every reported issue and re-run until `"ok": true`.
   - Do not finish until `verify-bundle` returns `"ok": true`.
"""


def prepare_job_bundle(
    *,
    project_dir: Path,
    source_json_path: Path,
    source_units: list[SourceUnit],
    source_lang_code: str,
    target_lang_code: str,
    source_lang_name: str,
    target_lang_name: str,
    mfa_enabled: bool,
    split_enabled: bool,
    skip_knowledge: bool,
    glossary_prompt: str,
    translate_prompt: str,
    split_prompt: str,
    metadata: dict[str, Any],
    chapters: list[Chapter],
    has_metadata: bool | None = None,
    sentence_part_size: int = DEFAULT_SENTENCE_PART_SIZE,
    existing_glossary_path: Path | None = None,
    reuse_glossary: bool = False,
    python_executable: str | None = None,
    proofread_prompt: str = "",
) -> Path:
    """Create an isolated harness job workspace under .asr_work/harness_jobs/."""
    validate_units(source_units)
    if sentence_part_size <= 0:
        raise ValueError("sentence_part_size must be positive")
    source_sha256 = file_sha256(source_json_path)
    py_exe = str(Path(python_executable or sys.executable).resolve())

    if has_metadata is None:
        has_metadata = bool(str(metadata.get("description", "")).strip() or chapters)

    has_proofread_prompt = bool(proofread_prompt.strip())
    identity_payload: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "source_json_sha256": source_sha256,
        "languages": [source_lang_code, target_lang_code],
        "mfa_enabled": mfa_enabled,
        "split_enabled": split_enabled,
        "skip_knowledge": skip_knowledge,
        "glossary_prompt_sha256": text_sha256(glossary_prompt),
        "translate_prompt_sha256": text_sha256(translate_prompt),
        "split_prompt_sha256": text_sha256(split_prompt),
    }
    if has_proofread_prompt:
        identity_payload["proofread_prompt_sha256"] = text_sha256(proofread_prompt)
    identity = json_sha256(identity_payload)
    job_dir = (project_dir / ".asr_work" / "harness_jobs" / identity / uuid.uuid4().hex).resolve()
    input_dir = job_dir / "input"
    prompts_dir = input_dir / "prompts"
    work_dir = job_dir / "work"
    out_dir = job_dir / "out"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    atomic_write_json(
        input_dir / "raw_asr.json",
        {
            "language": source_lang_code,
            "units": [{"id": unit.id, "text": unit.text} for unit in source_units],
        },
    )
    atomic_write_json(
        input_dir / "metadata.json",
        {
            "title": str(metadata.get("title", "")),
            "url": str(metadata.get("url", "")),
            "description": str(metadata.get("description", "")),
            "tags": [str(tag) for tag in metadata.get("tags", [])],
            "chapters": [{"id": chapter.id, "title": chapter.title} for chapter in chapters],
        },
    )
    atomic_write_text(prompts_dir / "glossary_prompt.md", glossary_prompt)
    atomic_write_text(prompts_dir / "translate_prompt.md", translate_prompt)
    atomic_write_text(prompts_dir / "split_prompt.md", split_prompt)
    if has_proofread_prompt:
        atomic_write_text(prompts_dir / "proofread_prompt.md", proofread_prompt)

    if reuse_glossary and existing_glossary_path and existing_glossary_path.is_file():
        shutil.copyfile(existing_glossary_path, out_dir / "glossary.md")

    input_digests = collect_input_digests(job_dir)
    manifest = {
        "schema_version": BUNDLE_SCHEMA,
        "job_identity": identity,
        "project_dir": str(project_dir.resolve()),
        "source_json_path": str(source_json_path.resolve()),
        "source_json_sha256": source_sha256,
        "source_lang_code": source_lang_code,
        "target_lang_code": target_lang_code,
        "source_lang_name": source_lang_name,
        "target_lang_name": target_lang_name,
        "mfa_enabled": bool(mfa_enabled),
        "split_enabled": bool(split_enabled),
        "skip_knowledge": bool(skip_knowledge),
        "has_metadata": has_metadata,
        "sentence_part_size": int(sentence_part_size),
        "python_executable": py_exe,
        "input_digests": input_digests,
        "source_units": [asdict(unit) for unit in source_units],
        "chapters": [
            {"id": chapter.id, "start_time": chapter.start_time, "title": chapter.title}
            for chapter in chapters
        ],
        "prompt_digests": {
            "glossary": text_sha256(glossary_prompt),
            "translate": text_sha256(translate_prompt),
            "split": text_sha256(split_prompt),
            **({"proofread": text_sha256(proofread_prompt)} if has_proofread_prompt else {}),
        },
    }
    atomic_write_json(job_dir / JOB_MANIFEST_NAME, manifest)

    task_md = render_task_markdown(
        job_dir=job_dir,
        python_executable=py_exe,
        source_lang_code=source_lang_code,
        target_lang_code=target_lang_code,
        source_lang_name=source_lang_name,
        target_lang_name=target_lang_name,
        mfa_enabled=mfa_enabled,
        split_enabled=split_enabled,
        skip_knowledge=skip_knowledge,
        has_metadata=has_metadata,
        unit_count=len(source_units),
        has_proofread_prompt=has_proofread_prompt,
    )
    atomic_write_text(job_dir / "TASK.md", task_md)
    return job_dir
