"""High-level orchestration for AI Harness semantic execution and recovery."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..bilingual_translation import SPLIT_PROMPT_FALLBACK
from ..chapters import Chapter, read_original_chapters
from ..config import ProjectConfig, resolve_harness_provider, resolve_positive_int
from ..project_logging import log, logged_stage
from ..source_review import SourceUnit
from .adapter import HarnessAdapter, HarnessRuntimeInfo
from .antigravity import AntigravityAdapter
from .codex import CodexAdapter
from .deepseek import DeepSeekHarnessAdapter
from .arbiter import (
    ImportedHarnessBundle,
    import_verified_bundle,
    prepare_skipped_knowledge_sentences,
    run_verify_bundle,
)
from .bundle import DEFAULT_SENTENCE_PART_SIZE, prepare_job_bundle


DEFAULT_HARNESS_TIMEOUT = 1800
MAX_REPAIR_ROUNDS = 2


@dataclass(frozen=True)
class HarnessWorkflowOutcome:
    imported: ImportedHarnessBundle
    chapters: list[Chapter]
    job_dir: Path
    runtime: HarnessRuntimeInfo


def resolve_harness_adapter(config: ProjectConfig) -> HarnessAdapter:
    provider = resolve_harness_provider(config.values)
    if provider == "antigravity":
        return AntigravityAdapter()
    if provider in {"codex", "openai"}:
        return CodexAdapter()
    if provider in {"deepseek", "dsh"}:
        return DeepSeekHarnessAdapter()
    raise ValueError(
        f"Unsupported HARNESS_PROVIDER: {provider!r} (supported: antigravity, codex, deepseek)"
    )


def preflight_harness(config: ProjectConfig) -> HarnessRuntimeInfo:
    adapter = resolve_harness_adapter(config)
    return adapter.preflight(config)


def _initial_prompt(
    job_dir: Path,
    *,
    split_enabled: bool = True,
    has_proofread_prompt: bool = True,
) -> str:
    prompt_names = ["translate_prompt.md"]
    if split_enabled:
        prompt_names.append("split_prompt.md")
    if has_proofread_prompt:
        prompt_names.append("proofread_prompt.md")
    if len(prompt_names) == 1:
        prompt_files = prompt_names[0]
    elif len(prompt_names) == 2:
        prompt_files = f"{prompt_names[0]} and {prompt_names[1]}"
    else:
        prompt_files = ", ".join(prompt_names[:-1]) + f", and {prompt_names[-1]}"
    return (
        f"Read TASK.md in the current workspace ({job_dir.name}) and complete the entire subtitle translation "
        f"semantic workflow autonomously. Strictly follow every style and anti-translationese rule in TASK.md "
        f"and input/prompts/ (including {prompt_files}, and forward them to any subagents). "
        "Before running verify-bundle, complete the Phase 2.5 target-language read-through polish pass so "
        "subtitles sound genuinely idiomatic with natural target-language word order (never stiff source-language "
        "clause-order inversion). Run the required local verification gates until verify-bundle returns ok:true, "
        "then reply with a brief summary."
    )


def _repair_prompt(report: dict[str, Any]) -> str:
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    return (
        "Local verification failed for the deliverables in out/. "
        "Fix all reported issues inside out/ (re-running commit-review first if glossary or source_review changed), "
        "re-run verify-bundle until it returns ok:true, and then finish.\n\n"
        f"Verification report:\n{payload}"
    )


@logged_stage("harness")
def run_harness_semantic_workflow(
    source: Any,
    ctx: Any,
    config: ProjectConfig,
    *,
    mfa_enabled: bool,
    split_enabled: bool,
    skip_knowledge: bool,
    reuse_glossary: bool = False,
    ffmpeg_path: str | None = None,
    admission_guard: Callable[[], None] | None = None,
) -> HarnessWorkflowOutcome:
    """Delegate the remote semantic workflow to the configured AI Harness and verify deliverables."""
    import translate_srt as t

    if admission_guard:
        admission_guard()
    adapter = resolve_harness_adapter(config)
    runtime = adapter.preflight(config)
    adapter_identity = adapter.identity(config, runtime)

    timeout_seconds = float(resolve_positive_int(config.values, "HARNESS_TIMEOUT", DEFAULT_HARNESS_TIMEOUT))
    part_size = resolve_positive_int(config.values, "HARNESS_SENTENCE_PART_SIZE", DEFAULT_SENTENCE_PART_SIZE)

    title, webpage_url, tags = t.read_metadata(ctx)
    desc_text = t._read_text_file(ctx.desc) if os.path.isfile(ctx.desc) else ""
    try:
        chapters = read_original_chapters(ctx.dir, ctx.base, ffmpeg_path)
    except (OSError, ValueError) as error:
        log("WARNING", f"Warning: original chapter extraction failed: {error}")
        chapters = []

    units = [
        SourceUnit(
            id=seg.index,
            text=seg.text,
            start=float(seg.start),
            end=float(seg.end),
            source_id=f"whisperx:{seg.index}",
        )
        for seg in source.segments
    ]

    glossary_prompt = t.render_prompt_template(
        t.load_prompt("glossary_prompt", t._GLOSSARY_PROMPT_FALLBACK), ctx
    )
    translate_prompt = t.render_prompt_template(
        t.load_prompt("translate_prompt", t._TRANSLATE_PROMPT_FALLBACK), ctx
    )
    split_prompt = t.render_prompt_template(
        t.load_prompt("split_prompt", SPLIT_PROMPT_FALLBACK), ctx
    )
    proofread_prompt = t.render_prompt_template(
        t.load_prompt("proofread_prompt", t._PROOFREAD_PROMPT_FALLBACK), ctx
    )

    job_dir = prepare_job_bundle(
        project_dir=Path(ctx.dir),
        source_json_path=Path(source.path),
        source_units=units,
        source_lang_code=ctx.source_lang_code,
        target_lang_code=ctx.target_lang_code,
        source_lang_name=ctx.source_lang,
        target_lang_name=ctx.target_lang,
        mfa_enabled=mfa_enabled,
        split_enabled=split_enabled,
        skip_knowledge=skip_knowledge,
        glossary_prompt=glossary_prompt,
        translate_prompt=translate_prompt,
        split_prompt=split_prompt,
        proofread_prompt=proofread_prompt,
        metadata={
            "title": title,
            "url": webpage_url,
            "description": desc_text,
            "tags": tags,
        },
        chapters=chapters,
        has_metadata=(os.path.isfile(ctx.desc) or bool(chapters)),
        sentence_part_size=part_size,
        existing_glossary_path=Path(ctx.glossary) if os.path.isfile(ctx.glossary) else None,
        reuse_glossary=reuse_glossary,
    )
    if skip_knowledge:
        prepare_skipped_knowledge_sentences(job_dir)

    log(
        "INFO",
        f"Launching harness provider={runtime.provider} version={runtime.version} "
        f"model={runtime.model or 'default'} units={len(units)} job={job_dir.name}",
    )

    deadline = time.monotonic() + timeout_seconds
    conversation_id: str | None = None
    prompt = _initial_prompt(
        job_dir,
        split_enabled=split_enabled,
        has_proofread_prompt=bool(proofread_prompt.strip()),
    )
    last_report: dict[str, Any] = {}

    for attempt in range(1 + MAX_REPAIR_ROUNDS):
        if admission_guard:
            admission_guard()
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            raise TimeoutError("harness semantic workflow exceeded HARNESS_TIMEOUT")

        run_result = adapter.run_job(
            job_dir,
            prompt,
            config,
            resume_conversation_id=conversation_id if attempt > 0 else None,
            timeout_seconds=remaining,
            admission_guard=admission_guard,
        )
        if run_result.conversation_id:
            conversation_id = run_result.conversation_id
        if run_result.timed_out:
            raise TimeoutError("harness process timed out")

        last_report = run_verify_bundle(job_dir)
        if last_report.get("ok"):
            break

        summary = "; ".join(err.get("message", str(err)) for err in last_report.get("errors", [])[:5])
        log(
            "WARNING",
            f"Harness verification attempt {attempt + 1}/{1 + MAX_REPAIR_ROUNDS} failed: "
            f"exit={run_result.exit_code} errors={last_report.get('error_count', 0)} ({summary})",
        )
        if attempt >= MAX_REPAIR_ROUNDS or not conversation_id:
            detail = run_result.stderr_tail or summary
            raise ValueError(f"harness semantic workflow failed verification: {detail}")
        prompt = _repair_prompt(last_report)

    imported = import_verified_bundle(
        job_dir,
        source,
        ctx,
        adapter_identity,
        admission_guard=admission_guard,
    )
    return HarnessWorkflowOutcome(
        imported=imported,
        chapters=chapters,
        job_dir=job_dir,
        runtime=runtime,
    )
